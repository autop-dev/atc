"""Evidence-driven suppression of repeated unchanged implement hand-offs.

Ported from the core's implement_suppression.py at its end state: ca2c722
(#509, the fingerprint and the sweep gate), 1d78186 (#518, the separate
`:unchanged` attempt sequence, reset only by a proven change) and b24bb7f
(#520, `pr_present` from a complete board snapshot only).

The problem: an implement that ends `needs_human` with an "unchanged"
outcome (the runner's publication proof found the branch exactly where the
run started and no PR) hands off with a `needs-human` label and a Blocked
card. When that hand-off does not leave an effective hold (a failed label
write, a card dragged back to Todo), every sweep would pick the card again
and spend another agent run on the same input. The sweep may skip such a
pick only while every part of the fingerprint still matches; any change, or
any evidence that cannot be read, fails open to the normal dispatch path.

The runner/plane split (Autop adaptation, see DECISIONS.md):

* The local half (local and remote branch SHA, the worktree's porcelain
  digest) is read by the runner at the terminal and rides in the free-form
  report as `local_fingerprint` — no protocol change. The plane cannot read
  that machine again, so between sweeps it re-reads only what GitHub shows:
  the remote branch head (`reads.branch_head`) and the issue half from the
  board snapshot (`updatedAt`, labels, latest comment id, open branch PR).
  A change to the runner's worktree that reaches neither GitHub nor the
  issue does not re-arm; the `:unchanged` cap bounds that case.
* The core captured the issue half right before terminalising, after its
  own escalation. Here the hand-off (label, comment, card move) runs later
  from the outbox, so the first sweep that sees the card seeds the baseline
  instead, and only when nothing moved after the hand-off: the job's actions
  are finished, the issue's `updatedAt` is not later than the last of them,
  the remote head is the one the runner reported, and no PR has appeared.
  While the hand-off is still in flight the pick waits.

Records live in `retry_state` (workspace + project scoped, moved in the
caller's transaction): `impl-suppress:{repo}#{n}` holds the evidence,
`impl:{repo}#{n}:unchanged` the attempt sequence. Only SHAs, a status
digest, GitHub timestamps, label names and a comment node id are stored —
never comment text, git output or a credential.
"""

from __future__ import annotations

import datetime as dt
import re
from collections.abc import Iterable, Mapping
from typing import Any

from atc.store import counters

SUPPRESSED = "suppressed:unchanged"
HANDOFF_PENDING = "suppressed:hand-off pending"
UNCHANGED_CAP_NOTE = "unchanged implement recovery cap — needs a human"
_SHA = re.compile(r"^[0-9a-f]{40,64}$")
_STATUS = re.compile(r"^(?:clean|dirty):[0-9a-f]{64}$")
_REPEATS_MAX = 999_999


def unchanged_key(repo: str, number: int) -> str:
    """The 1d78186 attempt sequence (`_unchanged_implement_attempt_key`)."""
    return f"impl:{repo}#{number}:unchanged"


def record_key(repo: str, number: int) -> str:
    return f"impl-suppress:{repo}#{number}"


def terminal_unchanged(state: str | None, *texts: Any) -> bool:
    """`_terminal_unchanged`: only a `needs_human` ending that explicitly
    says "unchanged" can suppress or charge. Plain `failed` never does (the
    core's classification; see DECISIONS.md)."""
    if state != "needs_human":
        return False
    return any(isinstance(t, str) and "unchanged" in t.lower() for t in texts)


def _local(value: Any, branch: str) -> dict[str, str] | None:
    """The runner's `local_fingerprint`, validated field by field."""
    if not isinstance(value, Mapping) or value.get("branch") != branch:
        return None
    sha, remote, status = (
        value.get("branch_sha"),
        value.get("remote_branch_sha"),
        value.get("worktree_status"),
    )
    if not (isinstance(sha, str) and _SHA.fullmatch(sha)):
        return None
    if not (isinstance(remote, str) and (remote == "" or _SHA.fullmatch(remote))):
        return None
    if not (isinstance(status, str) and _STATUS.fullmatch(status)):
        return None
    return {
        "branch": branch,
        "branch_sha": sha,
        "remote_branch_sha": remote,
        "worktree_status": status,
    }


# ── the terminal (outcomes_implement.settle) ─────────────────────────────────


def on_terminal(
    conn: Any,
    job: Any,
    state: str,
    note: str | None,
    run: Mapping[str, Any],
    detail: Mapping[str, Any],
) -> None:
    """`_charge_unchanged_implement_terminal` + `record_terminal`, in the
    terminal transaction. Every unchanged `needs_human` is charged; the
    record needs the runner's complete local evidence, else nothing may be
    suppressed later (an earlier record is dropped so it cannot outlive
    this newer terminal)."""
    repo, number = job.repo, job.number
    if job.kind != "implement" or not repo or number <= 0:
        return
    if not terminal_unchanged(
        state,
        note,
        run.get("headline"),
        run.get("terminal_reason"),
        run.get("completion_detail"),
    ):
        return
    ws, pid = job.workspace_id, job.project_id
    counters.bump(conn, ws, pid, unchanged_key(repo, number))
    branch = str(detail.get("branch") or job.packet.get("branch") or "")
    local = (
        _local(detail.get("local_fingerprint"), branch)
        if branch == f"feat/issue-{number}"
        else None
    )
    if local is None:
        counters.reset(conn, ws, pid, record_key(repo, number))
        return
    counters.set_evidence(
        conn,
        ws,
        pid,
        record_key(repo, number),
        {
            "job_id": job.id,
            "branch": branch,
            "terminal_local_fingerprint": local,
            # The unchanged ending is decided on a clean "no PR" lookup.
            "terminal_pr_present": bool(detail.get("pr")),
            "suppressed_repeats": 0,
        },
    )


# ── the sweep's evidence ─────────────────────────────────────────────────────


def issue_state(
    card: Mapping[str, Any], pr_rows: Any, pr_list_complete: Any
) -> dict[str, Any]:
    """The card's issue half (b24bb7f `sweep`): `pr_present` only when the
    board-wide open-PR list and the card's linked-PR list are both complete;
    otherwise None, which fails the gate open."""
    branch = f"feat/issue-{card.get('number')}"
    repo_prs = (
        pr_rows.get(card.get("repo"))
        if pr_list_complete is True
        and card.get("prs_complete") is True
        and isinstance(pr_rows, Mapping)
        else None
    )
    pr_present = (
        any(
            isinstance(pr, Mapping)
            and pr.get("state") == "OPEN"
            and pr.get("headRefName") == branch
            for pr in repo_prs
        )
        if isinstance(repo_prs, list)
        else None
    )
    labels = card.get("labels")
    return {
        "updated_at": card.get("updated_at"),
        "labels": labels if card.get("labels_complete") is True else None,
        "latest_comment": card.get("latest_comment"),
        "pr_present": pr_present,
    }


def _parse(value: str) -> dt.datetime | None:
    try:
        parsed = dt.datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else None


def issue_fingerprint(state: Mapping[str, Any] | None) -> dict[str, Any] | None:
    """`_issue_fingerprint`: every field present and well-typed, or None."""
    if not isinstance(state, Mapping):
        return None
    updated_at, latest = state.get("updated_at"), state.get("latest_comment")
    labels, pr_present = state.get("labels"), state.get("pr_present")
    if (
        not isinstance(updated_at, str)
        or _parse(updated_at) is None
        or not isinstance(latest, str)
        or not isinstance(labels, (list, set, tuple, frozenset))
        or not all(isinstance(label, str) for label in labels)
        or not isinstance(pr_present, bool)
    ):
        return None
    return {
        "updated_at": updated_at,
        "labels": sorted(set(labels)),
        "latest_comment": latest,
        "pr_present": pr_present,
    }


# ── the gate (sweep `_dispatch_picks`) ───────────────────────────────────────


def armed(conn: Any, workspace_id: str, project_id: str, repo: str, n: int) -> bool:
    """Whether a record exists: the sweep reads the remote head only then."""
    return bool(counters.evidence(conn, workspace_id, project_id, record_key(repo, n)))


def _rearm(conn: Any, ws: str, pid: str, repo: str, number: int) -> None:
    """A proven change: drop the record and re-arm the attempt sequence
    (`_clear_unchanged_attempts`, 1d78186)."""
    counters.reset(conn, ws, pid, record_key(repo, number))
    counters.reset(conn, ws, pid, unchanged_key(repo, number))


def _handoff(conn: Any, ws: str, job_id: Any) -> tuple[bool, dt.datetime] | None:
    """(in flight, settled at) of the terminal job's hand-off: its outbox
    actions, and the latest moment any of them (or the job) changed."""
    if not isinstance(job_id, str):
        return None
    row = conn.execute(
        """
        SELECT GREATEST(j.finished_at, j.updated_at,
                        (SELECT max(a.updated_at) FROM plane_actions a
                          WHERE a.workspace_id = j.workspace_id AND a.job_id = j.id))
               AS settled,
               EXISTS (SELECT 1 FROM plane_actions a
                        WHERE a.workspace_id = j.workspace_id AND a.job_id = j.id
                          AND a.state IN ('pending', 'running')) AS pending
        FROM jobs j WHERE j.workspace_id = %s AND j.id::text = %s
        """,
        (ws, job_id),
    ).fetchone()
    if row is None or row["settled"] is None:
        return None
    return bool(row["pending"]), row["settled"]


def decide(
    conn: Any,
    workspace_id: str,
    project_id: str,
    repo: str,
    number: int,
    state: Mapping[str, Any] | None,
    remote: str | None,
) -> str | None:
    """`dispatch_gate`: the visible suppression outcome, or None to dispatch.

    A newer implement result that is not an unchanged terminal makes the
    record stale (dropped) without proving new input, so the attempt
    sequence stays (1d78186). Unreadable evidence dispatches and touches
    nothing. A first sighting seeds the baseline; each later matching pick
    counts one suppressed repeat; any difference re-arms."""
    ws, pid = workspace_id, project_id
    key = record_key(repo, number)
    record = counters.evidence(conn, ws, pid, key)
    if not record:
        return None
    latest = conn.execute(
        "SELECT state, note FROM jobs WHERE workspace_id = %s AND project_id = %s "
        "AND kind = 'implement' AND target = %s ORDER BY created_at DESC LIMIT 1",
        (ws, pid, f"{repo}#{number}"),
    ).fetchone()
    if latest is not None and not terminal_unchanged(latest["state"], latest["note"]):
        counters.reset(conn, ws, pid, key)
        return None
    issue_bits = issue_fingerprint(state)
    if issue_bits is None or remote is None:
        return None
    fingerprint = {**issue_bits, "remote_branch_sha": remote}
    if "fingerprint" not in record:
        handoff = _handoff(conn, ws, record.get("job_id"))
        if handoff is None:
            return None
        pending, settled = handoff
        if pending:
            # The terminal's own label/comment/card move are still queued:
            # the core's terminal was atomic with them; wait, do not seed.
            return HANDOFF_PENDING
        terminal = record.get("terminal_local_fingerprint") or {}
        updated = _parse(issue_bits["updated_at"])
        if (
            remote != terminal.get("remote_branch_sha")
            or issue_bits["pr_present"] != record.get("terminal_pr_present")
            or updated is None
            or updated > settled
        ):
            # A push, a PR, a comment, a label: never absorbed as baseline.
            _rearm(conn, ws, pid, repo, number)
            return None
        counters.set_evidence(
            conn, ws, pid, key, {**record, "fingerprint": fingerprint}
        )
        return SUPPRESSED
    if record.get("fingerprint") != fingerprint:
        _rearm(conn, ws, pid, repo, number)
        return None
    repeats = _count(record.get("suppressed_repeats")) + 1
    counters.set_evidence(
        conn,
        ws,
        pid,
        key,
        {**record, "suppressed_repeats": min(_REPEATS_MAX, repeats)},
    )
    return SUPPRESSED


def _count(value: Any) -> int:
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        return 0


def suppressed_repeats(conn: Any, workspace_id: str, project_id: str) -> int:
    """The project's one visible counter (`suppressed_repeats`), summed over
    its current records."""
    rows: Iterable[Mapping[str, Any]] = conn.execute(
        "SELECT evidence FROM retry_state WHERE workspace_id = %s AND scope = %s "
        "AND state_key LIKE 'impl-suppress:%%'",
        (workspace_id, str(project_id)),
    ).fetchall()
    return sum(_count((r["evidence"] or {}).get("suppressed_repeats")) for r in rows)
