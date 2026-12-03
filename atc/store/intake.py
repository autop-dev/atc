"""GitHub intake rows: accounts, App installations, repositories, deliveries.

Platform scope (decision D20): these rows describe GitHub, not a tenant, and
exist before any tenant links the organisation. Tenant-facing code never reads
them directly; it goes through `WorkspaceStore`, which joins them through
`workspace_orgs` so a workspace sees only organisations it was verified to own.

Every function takes the caller's open connection: the webhook route writes the
delivery-dedup row and the state change it caused in *one* transaction (FR-004),
so the transaction boundary belongs to the caller, not to this module.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any

from psycopg.types.json import Jsonb

from atc.store.records import Installation

PERSONAL_ACCOUNT_REASON = (
    "Autop works with GitHub organisations you own; installations on personal "
    "accounts are not supported. Install the App on an organisation instead."
)


def delivery_seen(conn: Any, app: str, delivery_id: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM webhook_deliveries WHERE app = %s AND delivery_id = %s",
        (app, delivery_id),
    ).fetchone()
    return row is not None


def record_delivery(
    conn: Any, app: str, delivery_id: str, event: str, action: str | None, outcome: str
) -> bool:
    """Claim a delivery id; False when another transaction already handled it.

    Must be the first write of the handling transaction: a concurrent duplicate
    blocks on the primary key until the winner commits, then sees the conflict.
    """
    row = conn.execute(
        """
        INSERT INTO webhook_deliveries (app, delivery_id, event, action, outcome)
        VALUES (%s, %s, %s, %s, %s)
        ON CONFLICT (app, delivery_id) DO NOTHING
        RETURNING delivery_id
        """,
        (app, delivery_id, event, action, outcome),
    ).fetchone()
    return row is not None


def set_delivery_outcome(conn: Any, app: str, delivery_id: str, outcome: str) -> None:
    conn.execute(
        "UPDATE webhook_deliveries SET outcome = %s WHERE app = %s AND delivery_id = %s",
        (outcome, app, delivery_id),
    )


def upsert_account(conn: Any, account: Mapping[str, Any]) -> None:
    conn.execute(
        """
        INSERT INTO github_accounts (id, login, type) VALUES (%s, %s, %s)
        ON CONFLICT (id) DO UPDATE
        SET login = EXCLUDED.login, type = EXCLUDED.type,
            updated_at = CURRENT_TIMESTAMP
        """,
        (int(account["id"]), account["login"], account["type"]),
    )


def upsert_installation(
    conn: Any,
    *,
    installation_id: int,
    app: str,
    account: Mapping[str, Any],
    repository_selection: str,
    permissions: Mapping[str, Any],
    events: Iterable[str],
    status: str,
) -> Installation:
    """Record an installation; a personal-account one is stored as rejected."""
    upsert_account(conn, account)
    reason = None
    if account["type"] != "Organization":
        status, reason = "rejected", PERSONAL_ACCOUNT_REASON
    # A reinstall on the same account gets a new id; retire the old live row
    # first so the one-live-installation-per-(app, account) index holds.
    conn.execute(
        "UPDATE app_installations SET status = 'deleted', updated_at = CURRENT_TIMESTAMP "
        "WHERE app = %s AND account_id = %s AND installation_id <> %s "
        "AND status <> 'deleted'",
        (app, int(account["id"]), installation_id),
    )
    conn.execute(
        """
        INSERT INTO app_installations (
            installation_id, app, account_id, repository_selection, status,
            status_reason, permissions, events
        ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
        ON CONFLICT (installation_id) DO UPDATE
        SET repository_selection = EXCLUDED.repository_selection,
            status = EXCLUDED.status, status_reason = EXCLUDED.status_reason,
            permissions = EXCLUDED.permissions, events = EXCLUDED.events,
            updated_at = CURRENT_TIMESTAMP
        """,
        (
            installation_id,
            app,
            int(account["id"]),
            repository_selection,
            status,
            reason,
            Jsonb(dict(permissions)),
            Jsonb(list(events)),
        ),
    )
    return installation(conn, installation_id)  # type: ignore[return-value]


def set_installation_status(
    conn: Any, installation_id: int, status: str, reason: str | None = None
) -> None:
    # A rejected (personal-account) installation stays rejected whatever
    # happens to it later, except deletion.
    conn.execute(
        """
        UPDATE app_installations SET status = %s, status_reason = %s,
            updated_at = CURRENT_TIMESTAMP
        WHERE installation_id = %s AND (status <> 'rejected' OR %s = 'deleted')
        """,
        (status, reason, installation_id, status),
    )


def installation(conn: Any, installation_id: int) -> Installation | None:
    row = conn.execute(
        """
        SELECT i.*, a.login AS account_login, a.type AS account_type
        FROM app_installations i JOIN github_accounts a ON a.id = i.account_id
        WHERE i.installation_id = %s
        """,
        (installation_id,),
    ).fetchone()
    return _installation(row) if row else None


def live_installation(conn: Any, app: str, account_id: int) -> Installation | None:
    row = conn.execute(
        """
        SELECT i.*, a.login AS account_login, a.type AS account_type
        FROM app_installations i JOIN github_accounts a ON a.id = i.account_id
        WHERE i.app = %s AND i.account_id = %s AND i.status <> 'deleted'
        """,
        (app, account_id),
    ).fetchone()
    return _installation(row) if row else None


def _installation(row: Mapping[str, Any]) -> Installation:
    return Installation(
        installation_id=int(row["installation_id"]),
        app=row["app"],
        account_id=int(row["account_id"]),
        account_login=row["account_login"],
        account_type=row["account_type"],
        repository_selection=row["repository_selection"],
        status=row["status"],
        status_reason=row["status_reason"],
        permissions=dict(row["permissions"] or {}),
    )


def upsert_repo(
    conn: Any, account_id: int, repo: Mapping[str, Any], fence: Any = None
) -> None:
    """Record a repository's facts. With `fence` (the instant a GitHub read
    began), a row written at or after it (a delivery handled meanwhile, e.g.
    a transfer to another organisation) is newer than the read and kept.

    Repository facts are stamped with `clock_timestamp()`, the instant of the
    write, never `CURRENT_TIMESTAMP` (its transaction's start): a delivery
    begun before the fence may write facts it learned after it, and they must
    not look older than the read."""
    conn.execute(
        """
        INSERT INTO github_repos (
            id, account_id, full_name, node_id, private, archived, default_branch,
            updated_at
        ) VALUES (%s, %s, %s, %s, %s, %s, %s, clock_timestamp())
        ON CONFLICT (id) DO UPDATE
        SET account_id = EXCLUDED.account_id, full_name = EXCLUDED.full_name,
            node_id = COALESCE(EXCLUDED.node_id, github_repos.node_id),
            private = EXCLUDED.private, archived = EXCLUDED.archived,
            default_branch = COALESCE(EXCLUDED.default_branch,
                                      github_repos.default_branch),
            absent_since = NULL, updated_at = clock_timestamp()
        WHERE %s::timestamptz IS NULL OR github_repos.updated_at < %s
        """,
        (
            int(repo["id"]),
            account_id,
            repo["full_name"],
            repo.get("node_id"),
            bool(repo.get("private", True)),
            bool(repo.get("archived", False)),
            repo.get("default_branch"),
            fence,
            fence,
        ),
    )


def add_installation_repos(
    conn: Any,
    installation_id: int,
    account_id: int,
    repos: Iterable[Mapping],
    fence: Any = None,
) -> None:
    """Link `repos` to the installation; a repository whose kept newer row
    (`upsert_repo` fence) is on another account is not linked."""
    for repo in repos:
        upsert_repo(conn, account_id, repo, fence)
        conn.execute(
            "INSERT INTO installation_repos (installation_id, repo_id) "
            "SELECT %s, id FROM github_repos WHERE id = %s AND account_id = %s "
            "ON CONFLICT DO NOTHING",
            (installation_id, int(repo["id"]), account_id),
        )


def remove_installation_repos(
    conn: Any, installation_id: int, repo_ids: Iterable[int]
) -> None:
    conn.execute(
        "DELETE FROM installation_repos WHERE installation_id = %s "
        "AND repo_id = ANY(%s)",
        (installation_id, [int(r) for r in repo_ids]),
    )


def replace_installation_repos(
    conn: Any,
    installation_id: int,
    account_id: int,
    repos: list[Mapping],
    fence: Any = None,
) -> None:
    """Make the installation's repo set exactly `repos` (a full API sync)."""
    conn.execute(
        "DELETE FROM installation_repos WHERE installation_id = %s", (installation_id,)
    )
    add_installation_repos(conn, installation_id, account_id, repos, fence)


def mark_absent(conn: Any, account_id: int, listed: Iterable[int], fence: Any) -> None:
    """An all-repositories listing read from GitHub after `fence` names every
    repository of the organisation: one bound to it that the listings omit
    was deleted or transferred (its delivery lost) and is recorded absent. A
    row written at or after `fence` may postdate the listings and is kept."""
    conn.execute(
        "UPDATE github_repos SET absent_since = clock_timestamp(), "
        "updated_at = clock_timestamp() WHERE account_id = %s "
        "AND absent_since IS NULL AND updated_at < %s AND NOT (id = ANY(%s))",
        (account_id, fence, [int(r) for r in listed]),
    )


def mark_removed_absent(conn: Any, account_id: int, repo_ids: Iterable[int]) -> None:
    """An all-repositories installation names every repository of its
    organisation: one it lost left the organisation and is recorded absent
    (covered by nothing, FR-008), as a fresh listing omitting it would."""
    conn.execute(
        "UPDATE github_repos SET absent_since = COALESCE(absent_since, "
        "clock_timestamp()), updated_at = clock_timestamp() "
        "WHERE account_id = %s AND id = ANY(%s)",
        (account_id, [int(r) for r in repo_ids]),
    )


def set_installation_selection(
    conn: Any, installation_id: int, repository_selection: str
) -> None:
    conn.execute(
        "UPDATE app_installations SET repository_selection = %s, "
        "updated_at = CURRENT_TIMESTAMP WHERE installation_id = %s",
        (repository_selection, installation_id),
    )


def covering_installation(conn: Any, app: str, repo_id: int) -> int | None:
    """The live, active installation of `app` on the repo's own account that
    covers the repo (all-repositories selection, or listed). None otherwise —
    including personal accounts, whose installations are `rejected`."""
    row = conn.execute(
        """
        SELECT i.installation_id FROM github_repos r
        JOIN app_installations i ON i.account_id = r.account_id
        WHERE r.id = %s AND i.app = %s AND i.status = 'active'
          AND (i.repository_selection = 'all' OR EXISTS (
                SELECT 1 FROM installation_repos ir
                WHERE ir.installation_id = i.installation_id AND ir.repo_id = r.id))
        """,
        (repo_id, app),
    ).fetchone()
    return int(row["installation_id"]) if row else None
