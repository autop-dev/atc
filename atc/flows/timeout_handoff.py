"""The timeout-draft hand-off record (core eef7e7b, #482, spec 302).

After a wall-clock timeout the runner publishes the agent's commits as a
draft PR carrying `<!-- autop:timeout-wip -->`, and the plane hands the
issue to a person (`implement-timeout-published`, `needs-human`) and moves
its card to Blocked. The move is best effort, and nothing kept the generic
stranded-draft sweep from sending that unreviewed draft through `pre_review`
— which publishes it. The core's fix, ported here:

* the implement settle keeps a small plane-written record — repo, issue, PR,
  branch, job — in `retry_state.evidence` under
  `impl-timeout-handoff:{repo}#{issue}` (the core's
  `implement-timeout-handoffs.json`; one row per issue, so the core's
  "conflicting pointers" case cannot arise), written in the same transaction
  that plans the hand-off, and cleared by the next implement run that ends in
  anything but a timeout (`_clear_implement_timeout_sequence`);
* the record is necessary, never sufficient: every decision re-matches it
  against current evidence — the issue open and labeled `needs-human`, and
  exactly one open draft with the recorded number and branch, the `autop`
  label (labels read completely) and the exact marker in its body;
* the card moves to Blocked from In Progress *or* Ready for Review (the core
  widened `_move_issue_card_from_in_progress`); the settle's own move is
  re-verified live when the outbox runs it (`live_state`), and a later sweep
  retries it only from those two states and only on full evidence — Todo,
  Done and a closed issue are human authority;
* the verified draft is excluded from stranded-draft `pre_review` even while
  its card sits in Todo or Done; a `pre_review` built later re-checks live
  and is refused while held or unverifiable, and a queued one is skipped when
  the record lands (the core re-checked at job entry). A complete contrary
  read is a human resolution: ordinary policy resumes.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from typing import Any

from atc.github import issues, pulls
from atc.github.client import GitHubClient, GitHubError
from atc.store import counters

MARKER = "<!-- autop:timeout-wip -->"
PREFIX = "impl-timeout-handoff:"
HELD_NOTE = "timeout hand-off held"
UNKNOWN_NOTE = "timeout hand-off could not be re-verified"
REPAIR_FROM = ("In Progress", "Ready for Review")
_REPO = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")
_BRANCH = re.compile(r"feat/issue-[1-9][0-9]*")
_AUTOP_LABEL = "autop"


def key(repo: str, issue: int) -> str:
    return f"{PREFIX}{repo}#{int(issue)}"


def normalise(value: Any) -> dict[str, Any] | None:
    """`_normalise_timeout_handoff`: the record's narrow shape, or None. It
    authorises neither publishing nor a broad board rewrite."""
    if not isinstance(value, Mapping):
        return None
    repo, issue, pr, branch = (value.get(k) for k in ("repo", "issue", "pr", "branch"))
    if (
        not isinstance(repo, str)
        or not _REPO.fullmatch(repo)
        or type(issue) is not int
        or issue < 1
        or type(pr) is not int
        or pr < 1
        or not isinstance(branch, str)
        or not _BRANCH.fullmatch(branch)
    ):
        return None
    return {"repo": repo, "issue": issue, "pr": pr, "branch": branch}


def record(conn: Any, job: Any, pr: int, branch: str) -> bool:
    """Persist the publication identity before its best-effort projection,
    in the settle transaction; a still-queued `pre_review` of that draft (a
    sweep may have queued it just before) is skipped in the same one."""
    handoff = normalise(
        {"repo": job.repo, "issue": job.number, "pr": pr, "branch": branch}
    )
    if handoff is None:
        return False
    ws, pid = job.workspace_id, job.project_id
    counters.set_evidence(
        conn, ws, pid, key(job.repo, job.number), {**handoff, "job_id": job.id}
    )
    conn.execute(
        """
        UPDATE jobs SET state = 'skipped', note = %s,
               finished_at = CURRENT_TIMESTAMP, updated_at = CURRENT_TIMESTAMP
        WHERE workspace_id = %s AND project_id = %s AND kind = 'pre_review'
          AND state = 'queued' AND repo_id = %s
          AND packet->'pr'->>'number' = %s
        """,
        (HELD_NOTE, ws, pid, job.repo_id, str(pr)),
    )
    return True


def clear(conn: Any, job: Any) -> None:
    counters.reset(conn, job.workspace_id, job.project_id, key(job.repo, job.number))


def load(conn: Any, workspace_id: str, project_id: str) -> list[dict[str, Any]]:
    """This project's valid records (a malformed one is no proof)."""
    rows = conn.execute(
        "SELECT evidence FROM retry_state WHERE workspace_id = %s AND scope = %s "
        "AND state_key LIKE %s",
        (workspace_id, str(project_id), PREFIX.replace("_", r"\_") + "%"),
    ).fetchall()
    return [h for h in (normalise(r["evidence"]) for r in rows) if h is not None]


def for_pr(handoffs: Iterable[Mapping], repo: str, pr: int) -> dict | None:
    matches = [
        dict(h)
        for h in handoffs
        if str(h["repo"]).lower() == repo.lower() and h["pr"] == pr
    ]
    return matches[0] if len(matches) == 1 else None


# ── the sweep (pure) ─────────────────────────────────────────────────────────


def held_draft_refs(
    cards: list[dict], handoffs: Iterable[Mapping] | None
) -> set[tuple[str, int]]:
    """`_timeout_handoff_draft_refs`: the (lower-case repo, PR) drafts that still prove
    one plane hand-off in this snapshot. A card in any status counts here —
    Todo and Done never trigger a repair, but their still-held draft stays
    out of generic recovery until the hold goes or the draft is resolved."""
    by_issue = {(str(h["repo"]).lower(), h["issue"]): h for h in handoffs or ()}
    refs: set[tuple[str, int]] = set()
    for card in cards:
        handoff = by_issue.get(
            (str(card.get("repo") or "").lower(), card.get("number"))
        )
        if (
            handoff is None
            or card.get("state") != "OPEN"
            or "needs-human" not in (card.get("labels") or set())
            or not isinstance(card.get("prs"), list)
        ):
            continue
        matching = [
            p
            for p in card["prs"]
            if isinstance(p, dict)
            and str(p.get("repo") or "").lower() == str(handoff["repo"]).lower()
            and p.get("number") == handoff["pr"]
            and p.get("state") == "OPEN"
            and p.get("is_draft") is True
            and p.get("head") == handoff["branch"]
            and p.get("labels_complete") is True
            and _AUTOP_LABEL in (p.get("labels") or set())
            and isinstance(p.get("body"), str)
            and MARKER in p["body"]
        ]
        if len(matching) == 1:
            refs.add((str(matching[0]["repo"]).lower(), handoff["pr"]))
    return refs


def rule_repairs(cards: list[dict], handoffs: Iterable[Mapping] | None) -> list[tuple]:
    """`rule_timeout_handoff_repairs`: retry Blocked only for a pending,
    verified hand-off. Blocked is not a source state, so a landed move is
    never repeated."""
    handoffs = list(handoffs or ())
    held = held_draft_refs(cards, handoffs)
    return [
        ("set_status", card["card_id"], "Blocked")
        for card in cards
        if card.get("status") in REPAIR_FROM
        and any(
            isinstance(p, dict)
            and (str(p.get("repo") or "").lower(), p.get("number")) in held
            for p in card.get("prs") or []
        )
    ]


# ── live re-verification (pre_review builder, the settle's card move) ────────


def _names(labels: Any) -> set[str] | None:
    """Label names, or None when the list is not completely readable."""
    if not isinstance(labels, list):
        return None
    names = {
        label["name"]
        for label in labels
        if isinstance(label, dict) and isinstance(label.get("name"), str)
    }
    return names if len(names) == len(labels) else None


def live_state(
    client: GitHubClient,
    token: str,
    repo: str,
    handoff: Mapping[str, Any],
    *,
    pull: Mapping[str, Any] | None = None,
) -> str:
    """`_timeout_handoff_pre_review_state`: `held`, `released` (a complete
    contrary read — a human resolved it) or `unknown` (a failed or partial
    read: a stop, never a publish). `pull` is a PR the caller already read."""
    pr = handoff.get("pr")
    if type(pr) is not int or not isinstance(handoff.get("branch"), str):
        return "unknown"
    try:
        current = pull if pull is not None else pulls.pull(client, token, repo, pr)
    except GitHubError:
        return "unknown"
    labels = _names(current.get("labels"))
    if labels is None:
        return "unknown"
    body = current.get("body")
    if (
        current.get("number") != pr
        or current.get("state") != "open"
        or current.get("draft") is not True
        or (current.get("head") or {}).get("ref") != handoff["branch"]
        or not isinstance(body, str)
        or MARKER not in body
        or _AUTOP_LABEL not in labels
    ):
        return "released"
    try:
        issue = issues.issue(client, token, repo, int(handoff["issue"]))
    except GitHubError:
        return "unknown"
    issue_labels = _names(issue.get("labels"))
    if issue_labels is None:
        return "unknown"
    if issue.get("state") != "open" or "needs-human" not in issue_labels:
        return "released"
    return "held"
