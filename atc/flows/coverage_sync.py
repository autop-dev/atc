"""Re-read an organisation's App coverage from GitHub (spec 032 US2, FR-008).

A delivery can be lost: GitHub removed the control repository from an App's
selection, switched an installation from all repositories to selected ones,
suspended or deleted the installation, and the plane never heard. Before a
project's sweep runs, the plane re-reads every active installation of the
three Apps on the project's organisation from GitHub (the API is the
authority, as for an `installation` delivery whose payload omits repos),
replaces the stored facts, and reconciles the organisation's projects in that
one transaction, as a delivery would (`coverage.reconcile_account`).

Each installation is read with its App's JWT first (`GET
/app/installations/{id}`): a 404 records it `deleted`, a `suspended_at`
records it `suspended`, as their lost deliveries would have, and otherwise its
`repository_selection` is the stored selection (the repository listing may
omit it). The repository list is then read with an installation token; a 401
or 403 can be a cached token GitHub revoked, so the installation's cached
tokens are dropped and the list re-read with a freshly minted one. Any read
that still fails (a refusal, a 404 of a token mint or listing, a 5xx, a
transport error, a record without a selection) is never read as "unchanged"
nor as a deletion: only the App's own read says an installation is gone.
Nothing is written, `Unverified` holds the sweep and the next sweep reads
again (FR-008: no project sweeps on coverage the plane could not re-verify).

An all-repositories selection covers every repository of the organisation,
so it cannot say a deleted or transferred control repository is gone; its
full listing can. A repository bound to the organisation that every freshly
read listing omits is recorded absent (`intake.mark_absent`) and covered by
nothing until a listing or transfer names it again. The listings are read one
after another, so a repository created meanwhile can be omitted by an earlier
one and named by a later one: any listing naming it is proof it exists, and a
repository row a delivery wrote after the reads began (it may postdate every
listing) is never recorded absent by them.

Concurrency: a delivery may change an installation between the read and the
write. The write takes the organisation's coverage lock first, as every
installation delivery does before its first installation write (one lock
order, so the two cannot deadlock), then locks each installation row and
compares `updated_at` with the value seen before the read (every delivery
that changes an installation's selection, repos or status bumps it); a
changed row keeps the delivery's newer facts. A repository delivery (a
transfer, a rename) changes no installation row, so the listings' repository
facts are written under the same fence as the absence rule: a repository row
written after the reads began keeps the delivery's facts (`intake.upsert_repo`).
Rows are stamped when written, not when their transaction began, so a delivery
begun before the fence that writes after it is newer too.
"""

from __future__ import annotations

from typing import Any

from atc.github import queries
from atc.github.client import GitHubError, GitHubUnavailable
from atc.services import Services
from atc.store import coverage, intake
from atc.store.records import APPS


class Unverified(RuntimeError):
    """An installation's grant could not be re-read from GitHub."""


def _repos(svc: Services, app: str, installation_id: int) -> list[dict[str, Any]]:
    try:
        return queries.installation_repositories(
            svc.apps, svc.github, app, installation_id
        )
    except GitHubError as exc:
        if exc.status not in (401, 403) or isinstance(exc, GitHubUnavailable):
            raise
    # The cached token may have been revoked: revalidate with a fresh mint.
    svc.apps[app].forget(installation_id)
    return queries.installation_repositories(svc.apps, svc.github, app, installation_id)


def _grant(
    svc: Services, app: str, installation_id: int
) -> tuple[str, str, list[dict[str, Any]]]:
    """(status, repository selection, repos) as GitHub holds them now."""
    record = queries.app_installation(svc.apps, svc.github, app, installation_id)
    if record is None:
        return "deleted", "", []
    if record.get("suspended_at"):
        return "suspended", "", []
    selection = record.get("repository_selection")
    if selection not in ("all", "selected"):
        raise GitHubError(502, "GET /app/installations/{id} (no repository_selection)")
    return "active", selection, _repos(svc, app, installation_id)


def refresh_account(svc: Services, account_id: int) -> list[dict[str, Any]]:
    """Refresh the organisation's installations from GitHub and reconcile its
    projects; returns the coverage changes (`coverage.reconcile_account`).
    Raises `Unverified`, writing nothing, when any grant read fails (an
    installation GitHub no longer knows is the App read's None, not a
    failure)."""
    with svc.database().transaction() as conn:
        # Every listing is read after this instant (the repository fence),
        # compared with each row's write-time `clock_timestamp()` stamp.
        fence = conn.execute("SELECT clock_timestamp() AS at").fetchone()["at"]
        live = conn.execute(
            "SELECT installation_id, app, updated_at FROM app_installations "
            "WHERE account_id = %s AND app = ANY(%s) AND status = 'active' "
            "ORDER BY installation_id",
            (account_id, list(APPS)),
        ).fetchall()
    read: list[tuple[dict[str, Any], tuple[str, str, list[dict[str, Any]]]]] = []
    for inst in live:
        try:
            grant = _grant(svc, inst["app"], int(inst["installation_id"]))
        except GitHubError as exc:
            raise Unverified(
                f"{inst['app']} installation {inst['installation_id']}: {exc}"
            ) from exc
        read.append((dict(inst), grant))
    gone: list[dict[str, Any]] = []
    listed: set[int] = set()
    all_repositories = False
    with svc.database().transaction() as conn:
        coverage.serialize(conn, account_id)
        for inst, grant in read:
            installation_id = int(inst["installation_id"])
            now = conn.execute(
                "SELECT status, updated_at FROM app_installations "
                "WHERE installation_id = %s FOR UPDATE",
                (installation_id,),
            ).fetchone()
            if now is None or (now["status"], now["updated_at"]) != (
                "active",
                inst["updated_at"],
            ):
                continue  # a delivery changed it meanwhile; its facts are newer
            status, selection, repos = grant
            if status != "active":
                intake.set_installation_status(conn, installation_id, status)
                gone.append(inst)
            else:
                intake.set_installation_selection(conn, installation_id, selection)
                intake.replace_installation_repos(
                    conn, installation_id, account_id, repos, fence
                )
                listed.update(int(r["id"]) for r in repos)
                all_repositories = all_repositories or selection == "all"
        # Only what no listing named: an earlier listing may predate a
        # repository a later one names.
        if all_repositories:
            intake.mark_absent(conn, account_id, listed, fence)
        changes = coverage.reconcile_account(conn, account_id)
    for inst in gone:
        svc.apps[inst["app"]].forget(int(inst["installation_id"]))
    return changes
