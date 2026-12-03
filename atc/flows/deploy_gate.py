"""The final epic PR's deploy gate (spec 300, with the operator's narrower
rule of D94 item 4).

The core deferred the final epic→default-branch PR while any structured
`Blocked-by:` ref of the epic was open (`_open_epic_blockers`,
`boardsweep.rule_finalize_epic`). Spec 300 opens it first so a human can
review the code before the deploy-time work (typically a migration filed as
a `human-task`). Autop builds the narrower form the operator chose: the PR
opens early only when EVERY open blocker is labelled `human-task`; any other
open blocker still defers it, exactly as before (`boardrules`, `epic`).

While the gate is pending the PR carries:

* a `pending` commit status `Autop / deploy-blockers` on its current head,
  turned `success` once every blocker is closed (statuses are immutable
  events: "clear" is a new `success` on the same context);
* ONE comment carrying `MARKER`, listing the open blockers, edited in place
  (never a second comment) when the set changes or clears;
* a `retry_state` record (`key`) — the plane's own view of the gate, which
  `targetmerge` reads so automerge waits while it is pending even when the
  status could not be posted (statuses are best effort) or the head moved
  before the next status landed.

Who drives it: the epic-finalize settle (the PR was just published, under
the job's lease epoch), every board sweep (the durable reconciler: blockers
closed, reopened or added, a moved head — Autop tracks blockers from the
sweep, not from the issue-closed webhook), and `pull_request.synchronize`
(a new head gets the current state at once). Every GitHub write is a
plane action (outbox); the record and its actions commit in one transaction.
No `needs-human` or other hold label: a hold would stop BEHIND/DIRTY
maintenance (spec 300 A2).

A PR that never had a blocker gets no status, comment or record (FR-004).
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

from atc.flows import boardrules as rules
from atc.store import actions as outbox
from atc.store import counters

MARKER = "<!-- autop:deploy-blockers -->"
# `issues.status_context` maps it to `Autop / deploy-blockers`.
STATUS_KIND = "deploy-blockers"
HUMAN_TASK = "human-task"
PENDING, SUCCESS = "pending", "success"
_LISTED = 20  # refs named in the comment; the rest are counted


def key(repo: str, pr: int) -> str:
    return f"deploy-gate:{repo.lower()}#{int(pr)}"


def deferring(open_refs: Iterable[str], human_tasks: Iterable[str]) -> list[str]:
    """The open blockers that still defer the final PR: every one that is
    not a known `human-task` (an unreadable one is unknown, so it defers —
    fail closed, as the core's `_open_epic_blockers`)."""
    tasks = set(human_tasks)
    return [ref for ref in open_refs if ref not in tasks]


def description(refs: list[str]) -> str:
    if not refs:
        return "Deploy blockers closed"
    return f"Waiting on {len(refs)} deploy blocker(s): {', '.join(refs)}"


def comment_body(refs: list[str]) -> str:
    """Receiver-authored text only: normalized refs and fixed wording."""
    if not refs:
        return (
            f"{MARKER}\n**Deploy blockers cleared.** Every `Blocked-by:` issue of "
            "this epic is closed, so `Autop / deploy-blockers` is now success. "
            "The usual review and merge rules still apply."
        )
    listed = "\n".join(f"- [ ] {ref}" for ref in refs[:_LISTED])
    more = f"\n- … and {len(refs) - _LISTED} more" if len(refs) > _LISTED else ""
    return (
        f"{MARKER}\n**Deploy blockers open.** This epic's final PR was opened "
        "for review before its deploy-time work is done. It must not merge "
        "until these `Blocked-by:` issues are closed:\n\n"
        f"{listed}{more}\n\nClosing an issue is the confirmation that its "
        "step was done. Until then `Autop / deploy-blockers` stays pending "
        "and Autop will not merge this PR."
    )


def pending(conn: Any, workspace_id: str, project_id: str, repo: str, pr: int) -> bool:
    """Whether automerge must wait for this PR (`targetmerge`)."""
    record = counters.evidence(conn, workspace_id, project_id, key(repo, pr))
    return record.get("state") == PENDING


def reconcile(
    conn: Any,
    workspace_id: str,
    project_id: str,
    *,
    repo_id: int,
    repo: str,
    pr: int,
    epic: int,
    refs: Iterable[str],
    head: str = "",
    dedup: str = "",
) -> list[outbox.Planned]:
    """Bring the record to `refs` (the currently open blockers) on `head`
    and return the actions that project the change; the caller plans them
    in this same transaction. Nothing changes → no action and no write, so
    a sweep every minute posts nothing. `head` "" (the settle, which does
    not know it): the status goes to the PR's current head at execution
    time and the next sweep records the real sha."""
    refs = sorted(set(refs))
    record_key = key(repo, pr)
    record = counters.evidence(conn, workspace_id, project_id, record_key)
    if not refs and not record:
        return []  # FR-004: never gated, never touched
    state = PENDING if refs else SUCCESS
    new_state = record.get("state") != state
    new_refs = list(record.get("refs") or []) != refs
    new_head = bool(head) and record.get("sha") != head
    if not (new_state or new_refs or new_head):
        return []
    version = int(record.get("version") or 0) + 1
    # Stable per transition: a replayed report or a second planner of the
    # same transition inserts nothing (the outbox dedups per workspace).
    stem = dedup or f"deploy-gate:{repo_id}#{int(pr)}:v{version}"
    # Any change re-posts the status: a new state, a new head, or a new
    # set (the description names the refs).
    planned = [
        outbox.Planned(
            kind="status",
            dedup=f"{stem}:status",
            repo_id=repo_id,
            number=int(pr),
            payload={
                "kind": STATUS_KIND,
                "state": state,
                "description": description(refs)[:140],
                "sha": head,
            },
        )
    ]
    if new_state or new_refs:
        planned.append(
            outbox.Planned(
                kind="deploy_gate_comment",
                dedup=f"{stem}:comment",
                repo_id=repo_id,
                number=int(pr),
                payload={"body": comment_body(refs)},
            )
        )
    counters.set_evidence(
        conn,
        workspace_id,
        project_id,
        record_key,
        {
            "epic": int(epic),
            "refs": refs,
            "state": state,
            "sha": head or str(record.get("sha") or ""),
            "version": version,
        },
    )
    return planned


def on_head(
    conn: Any,
    workspace_id: str,
    project_id: str,
    *,
    repo_id: int,
    repo: str,
    pr: int,
    head: str,
) -> list[outbox.Planned]:
    """`pull_request.synchronize`: the current state on the new head, at
    once (a gated PR only; the refs are the record's)."""
    record = counters.evidence(conn, workspace_id, project_id, key(repo, pr))
    if not record or not head:
        return []
    return reconcile(
        conn,
        workspace_id,
        project_id,
        repo_id=repo_id,
        repo=repo,
        pr=pr,
        epic=int(record.get("epic") or 0),
        refs=(record.get("refs") or []) if record.get("state") == PENDING else [],
        head=head,
    )


# ── the sweep's pure half ────────────────────────────────────────────────────


def candidates(cards: list[dict], rows_by_repo: dict | None) -> list[tuple]:
    """(epic card, final PR number, head sha) for every open epic whose final
    PR is open: an open PR from the epic's integration branch (the body's
    `Integration branch:` line, else the one `epic/*` base its merged
    sub-PRs used — `rule_finalize_epic`'s derivation) into a non-epic base.
    Whatever its board status: a finalized epic sits in Ready for Review,
    outside the dependency statuses the blocker map covers (spec 300 D4).
    A repo whose open-PR list is missing yields nothing (never a clear)."""
    out = []
    for c in cards:
        if (
            c["state"] != "OPEN"
            or HUMAN_TASK in c["labels"]
            or rules.EPIC_LABEL not in c["labels"]
        ):
            continue
        body_branch, bases = rules.epic_branch_sources(cards, c["ref"])
        branch = body_branch or (next(iter(bases)) if len(bases) == 1 else None)
        rows = (rows_by_repo or {}).get(c["repo"])
        if not branch or not isinstance(rows, list):
            continue
        for row in rows:
            if (
                isinstance(row, dict)
                and str(row.get("state") or "").upper() == "OPEN"
                and row.get("headRefName") == branch
                and not str(row.get("baseRefName") or "").startswith("epic/")
                and isinstance(row.get("number"), int)
                and isinstance(row.get("headRefOid"), str)
            ):
                out.append((c, row["number"], row["headRefOid"]))
    return out


def release_candidates(cards: list[dict], rows_by_repo: dict | None) -> list[tuple]:
    """Spec 012: (epic card, repo, final PR number, head sha) for an open
    epic's release PRs in every other project repository — a coordinated
    release opens one per repository from the same `epic/<slug>` name, which
    `candidates` (the epic's own repository) does not see."""
    out = []
    for c in cards:
        if (
            c["state"] != "OPEN"
            or HUMAN_TASK in c["labels"]
            or rules.EPIC_LABEL not in c["labels"]
        ):
            continue
        body_branch, bases = rules.epic_branch_sources(cards, c["ref"])
        branch = body_branch or (next(iter(bases)) if len(bases) == 1 else None)
        if not branch:
            continue
        for repo, rows in sorted((rows_by_repo or {}).items()):
            if repo.lower() == c["repo"].lower() or not isinstance(rows, list):
                continue
            for row in rows:
                if (
                    isinstance(row, dict)
                    and str(row.get("state") or "").upper() == "OPEN"
                    and row.get("headRefName") == branch
                    and not str(row.get("baseRefName") or "").startswith("epic/")
                    and isinstance(row.get("number"), int)
                    and isinstance(row.get("headRefOid"), str)
                ):
                    out.append((c, repo, row["number"], row["headRefOid"]))
    return out


def direct_candidates(cards: list[dict], rows_by_repo: dict | None) -> list[tuple]:
    """(epic, repo, PR, head) for each open direct story PR."""
    out = []
    for epic in cards:
        if (
            epic["state"] != "OPEN"
            or HUMAN_TASK in epic["labels"]
            or rules.EPIC_LABEL not in epic["labels"]
        ):
            continue
        direct = rules.direct_repos(epic.get("body") or "", rules._owner(epic["repo"]))
        if not direct:
            continue
        names = {name.casefold() for name in direct}
        for sub in cards:
            repo = sub.get("repo") or ""
            if (
                sub.get("parent") != epic["ref"]
                or HUMAN_TASK in sub.get("labels", ())
                or repo.casefold() not in names
            ):
                continue
            numbers = {
                p["number"]
                for p in sub.get("prs") or ()
                if p.get("state") == "OPEN" and type(p.get("number")) is int
            }
            rows = (rows_by_repo or {}).get(repo)
            if not isinstance(rows, list):
                continue
            for row in rows:
                if (
                    isinstance(row, dict)
                    and str(row.get("state") or "").upper() == "OPEN"
                    and row.get("number") in numbers
                    and not str(row.get("baseRefName") or "").startswith("epic/")
                    and isinstance(row.get("number"), int)
                    and isinstance(row.get("headRefOid"), str)
                ):
                    out.append((epic, repo, row["number"], row["headRefOid"]))
    return out


def open_refs(card: dict, native: dict, states: dict[str, str]) -> list[str] | None:
    """The epic's open blockers, or None when any state is unknown: an
    unreadable snapshot leaves the gate exactly as it is (FR-006) instead of
    flapping it — the settle already recorded the pending gate."""
    refs = rules.card_blocker_refs(card, native)
    if any(ref not in states for ref in refs):
        return None
    return [ref for ref in refs if states[ref] == "OPEN"]
