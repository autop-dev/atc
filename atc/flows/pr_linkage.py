"""Native issue ↔ PR linkage before review readiness (control spec 007, US1).

GitHub ignores closing keywords for a PR whose base is not the default branch
(an epic integration branch), so `Closes #N` alone may leave the board's
Linked pull requests empty. The plane therefore creates the association
itself with GitHub's one-pair GraphQL mutation and treats only a live,
complete read of the issue's native links as proof — the core's inference
(`boardrules.attach_unlinked_prs`) finds candidates, never proof:

* `ensure` — the `link_issue_pr` action: read first (an earlier, ambiguous
  attempt may already have linked), mutate only a missing pair of an open PR
  of this repository under a still-current claim, then read back;
* `require` — the readiness boundary (`ready`, `card` → Ready for Review, the
  pre-review publication and the sweep's backstop): the pair, or for a card
  without a known PR any open non-draft PR of the repository, must be in the
  live native list;
* `backstop` / `plan_repairs` — the sweep's halves: the live proof before
  its Ready for Review move, and the durable repairs of inferred pairs.

Every read and write is scoped to the one repository the caller already
validated against the project; issue and PR are numbers in it, never node ids
from a payload. Errors carry `GitHubError`'s path label only.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from atc.db import Database
from atc.github import pulls
from atc.github.client import GitHubClient, GitHubError, GitHubUnavailable
from atc.store import actions as outbox

# Repairs one sweep plans at most; the rest wait for the next sweep.
MAX_REPAIRS = 20


class Unproven(Exception):
    """The native association is not proven; dependent readiness waits (a
    plane action retries under the outbox's attempt cap)."""


class Refused(Exception):
    """Out of scope or stale authority: no GitHub mutation, recorded."""


def links(
    gh: GitHubClient, token: str, repo: str, issue: int
) -> tuple[str, list[dict[str, Any]], bool]:
    try:
        read = pulls.native_links(gh, token, repo, issue)
    except GitHubUnavailable:
        raise
    except GitHubError as exc:
        raise Unproven(f"native links unreadable: {exc}") from None
    if read is None:
        raise Unproven(f"native links of {repo}#{issue} are unreadable")
    return read


def _has(found: list[dict[str, Any]], repo: str, pr: int | None, ready: bool) -> bool:
    return any(
        link["repo"].casefold() == repo.casefold()
        and (pr is None or link["number"] == int(pr))
        and (not ready or (link["state"] == "OPEN" and not link["draft"]))
        for link in found
    )


def require(
    gh: GitHubClient,
    token: str,
    repo: str,
    issue: int,
    pr: int | None = None,
    *,
    ready: bool = False,
) -> None:
    """Live proof, or `Unproven`. `ready`: the linked PR must also be open
    and non-draft (a card's Ready for Review). A link present in a partial
    list is proof; one absent from it is unknown."""
    _, found, complete = links(gh, token, repo, issue)
    if _has(found, repo, pr, ready):
        return
    if not complete:
        raise Unproven(f"native links of {repo}#{issue} are partial or unreadable")
    what = f"PR #{int(pr)}" if pr is not None else "no open non-draft PR"
    raise Unproven(f"{what} is not natively linked to {repo}#{int(issue)}")


def ensure(ctx: Any, a: outbox.Action) -> dict[str, Any]:
    """The `link_issue_pr` action (`ctx`: the executor's validated scope).
    Read first (an earlier, ambiguous attempt may have linked), mutate only a
    proven-missing pair of an open PR of the repository under the action's
    still-current claim, then read back."""
    gh, token, repo = ctx.svc.github, ctx.token, ctx.repo
    issue, pr = int(a.payload["issue"]), int(a.number)
    issue_id, found, complete = links(gh, token, repo, issue)
    if _has(found, repo, pr, False):
        return {"note": "already linked", "issue": issue, "pr": pr}
    if not complete:
        raise Unproven(f"native links of {repo}#{issue} are partial or unreadable")
    pull = pulls.pull(gh, token, repo, pr)
    base = str(((pull.get("base") or {}).get("repo") or {}).get("full_name"))
    if base.casefold() != repo.casefold() or pull.get("state") != "open":
        raise Refused(f"#{pr} is not an open pull request of {repo}")
    if not outbox.claim_current(ctx.svc.database(), a):
        raise Refused("the action's claim is no longer current")
    pulls.add_native_link(gh, token, issue_id, str(pull.get("node_id") or ""))
    require(gh, token, repo, issue, pr)
    return {"note": "linked", "issue": issue, "pr": pr}


# ── the sweep ────────────────────────────────────────────────────────────────


def backstop(
    db: Database, gh: GitHubClient, token: str, project: Any, effect: tuple
) -> tuple:
    """`ready_backstop` → the board move, only with a live native link of an
    open non-draft PR and the sweep's authority re-read (the project still
    active, its organisation still verified, D23); else a note."""
    _op, card_id, repo, number = effect
    try:
        require(gh, token, repo, number, ready=True)
    except Unproven as exc:
        return ("note", f"{repo}#{number}: Ready for Review withheld — {exc}")
    with db.transaction() as conn:
        current = conn.execute(
            "SELECT 1 FROM projects p JOIN workspace_orgs o "
            "ON o.workspace_id = p.workspace_id AND o.account_id = p.account_id "
            "WHERE p.workspace_id = %s AND p.id = %s AND p.status = 'active' "
            "AND o.role = 'admin'",
            (project.workspace_id, project.id),
        ).fetchone()
    if current is None:
        return ("note", f"{repo}#{number}: Ready for Review withheld — stale sweep")
    return ("set_status", card_id, "Ready for Review")


def plan_repairs(
    db: Database,
    project: Any,
    sweep_id: str,
    effects: list[tuple],
    repo_id: Callable[[str], int | None],
) -> list[str]:
    """One durable `link_issue_pr` per observed missing pair, at most
    MAX_REPAIRS per sweep, none while one for the pair is pending, running
    or recently failed. A later removal is a new observation (the dedup key
    carries the sweep), so it is repaired again. Returns the sweep's notes."""
    notes, planned = [], 0
    for _op, repo, issue, pr in (e for e in effects if e[0] == "link_repair"):
        rid = repo_id(repo)
        if rid is None:
            notes.append(f"{repo}#{pr}: outside the project — not linked")
            continue
        if planned >= MAX_REPAIRS:
            notes.append(f"{repo}#{pr}: link repair deferred to the next sweep")
            continue
        with db.transaction() as conn:
            if outbox.link_pending(
                conn, project.workspace_id, project.id, rid, issue, pr
            ):
                continue
            planned += outbox.plan(
                conn,
                project.workspace_id,
                project.id,
                f"link:{rid}#{issue}:{pr}",
                [
                    outbox.Planned(
                        kind="link_issue_pr",
                        dedup=f"sweep:{sweep_id}:link:{rid}#{issue}:{pr}",
                        repo_id=rid,
                        number=pr,
                        payload={"issue": issue},
                    )
                ],
            )
    if planned:
        notes.append(f"native issue link repairs planned: {planned}")
    return notes
