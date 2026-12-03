"""Organisation ownership: who may link an organisation, and when (D-B, FR-005).

A workspace links an organisation only after GitHub itself says the tenant is
an *owner* of it (`GET /orgs/{org}/memberships/{login}` → `role: admin`, read
with the ATC App's installation on that org). The flow has three stages:

1. **Sign-in** — the user token lists active, owner-role organisation
   memberships (`GET /user/memberships/orgs`); their public account ids are
   kept on the session for the console's explicit choice before any App install.
2. **Explicit link** — the selected account must be among those session ids;
   all three Apps must be active, and a live owner check precedes the link.
3. **Reverification** — project creation and the `verify` route re-check a
   linked organisation; a lost ownership pauses its projects until restored.

Network reads happen *outside* any transaction; the resulting grants are
synced under the coverage lock before linking. Personal accounts are never
linked: their installations are recorded as `rejected` at intake.
"""

from __future__ import annotations

from collections.abc import Mapping

from atc.db import Conflict, Rejected
from atc.flows import prepare
from atc.github import queries
from atc.services import Services
from atc.store import WorkspaceStore, coverage, intake
from atc.store.records import APPS


def _atc_installation(svc: Services, account_id: int) -> int:
    with svc.database().transaction() as conn:
        inst = intake.live_installation(conn, "atc", account_id)
    if inst is None or inst.status != "active":
        raise Rejected("install the Autop ATC App on this organisation first")
    return inst.installation_id


def verified_role(
    svc: Services, account_id: int, org_login: str, user_login: str
) -> str:
    """The tenant's live role in the organisation, read from GitHub now."""
    installation_id = _atc_installation(svc, account_id)
    return queries.org_role(
        svc.apps, svc.github, installation_id, org_login, user_login
    )


def refresh_linked_org(
    svc: Services, ws: WorkspaceStore, account_id: int, login: str
) -> str:
    """Re-verify a linked org; record the role (pausing projects if lost)."""
    org = ws.org(account_id)
    role = verified_role(svc, account_id, org.login, login)
    record_role(svc, ws, account_id, role)
    return role


def record_role(svc: Services, ws: WorkspaceStore, account_id: int, role: str) -> None:
    """Record a verified role on a linked org. A restored ownership can also
    resume projects that waited for coverage (spec 032 US2); their repos are
    prepared once the role's transaction committed."""
    prepare.plan_resumed(svc, ws.set_org_role(account_id, role))


def live_org_installations(
    svc: Services, account_id: int, login: str
) -> dict[str, Mapping | None]:
    """Read each App by its own JWT, including when no webhook was received."""
    result: dict[str, Mapping | None] = {}
    for app in APPS:
        record = queries.org_installation(svc.apps, svc.github, app, login)
        account = (record or {}).get("account") or {}
        result[app] = (
            record
            if account.get("type") == "Organization"
            and int(account.get("id", 0)) == account_id
            else None
        )
    return result


def sync_org_installations(
    svc: Services, account_id: int, records: Mapping[str, Mapping]
) -> None:
    """Record three live grants and repos without overwriting newer webhooks."""
    with svc.database().transaction() as conn:
        seen = {
            row["app"]: (row["installation_id"], row["updated_at"])
            for row in conn.execute(
                "SELECT app, installation_id, updated_at FROM app_installations "
                "WHERE account_id = %s AND status <> 'deleted'",
                (account_id,),
            ).fetchall()
        }
    repos = {
        app: queries.installation_repositories(
            svc.apps, svc.github, app, int(records[app]["id"])
        )
        for app in APPS
    }
    with svc.database().transaction() as conn:
        coverage.serialize(conn, account_id)
        current = {
            row["app"]: (row["installation_id"], row["updated_at"])
            for row in conn.execute(
                "SELECT app, installation_id, updated_at FROM app_installations "
                "WHERE account_id = %s AND status <> 'deleted' FOR UPDATE",
                (account_id,),
            ).fetchall()
        }
        if current != seen:
            raise Conflict("the installations changed while being checked; try again")
        for app in APPS:
            record = records[app]
            selection = record.get("repository_selection")
            if selection not in ("all", "selected"):
                raise Rejected(f"GitHub did not report {app}'s repository selection")
            intake.upsert_installation(
                conn,
                installation_id=int(record["id"]),
                app=app,
                account=record["account"],
                repository_selection=selection,
                permissions=record.get("permissions") or {},
                events=record.get("events") or [],
                status="active",
            )
            intake.replace_installation_repos(
                conn, int(record["id"]), account_id, repos[app]
            )
        changes = coverage.reconcile_account(conn, account_id)
    prepare.plan_resumed(svc, changes)
