"""Reviewer-bot retry progress (the core's review-retry-progress.json).

Ported from dispatcher.py @48839d0 `_review_retry_input_hash` (7995),
`_review_retry_fingerprint` (8009), `_review_retry_backoff` (8026),
`record_review_retry_failure` (8044), `review_retry_gate` (8125) and
`clear_review_retry_progress` (8167). One failed bot round is fingerprinted
by (head SHA, unresolved review-thread ids, failure identity): the same
fingerprint twice — or an immediate clean exit once — cannot be helped by
another agent run and is terminal (the `review-response-no-progress`
hand-off); anything else backs off `min(3600, 300·2^(n-1))` seconds. A
changed head or thread set is progress: the record and the attempt counter
are cleared (the only automatic re-arm).

State lives in `retry_state` under `review-progress:{repo}#{pr}`, next to the
attempt counter `review:{repo}#{pr}`, per project. Divergence (D46): the input
is the PR head only — the core also hashed the unresolved review-thread ids it
read from GitHub right after the run; the plane may not do network I/O inside
the report's transaction, and a different id source at the gate would re-arm
spuriously. A moved head is still progress.

Review-worktree preflight failures (`PREFLIGHT_RETRY_SUBTYPES`) never reach
`record_failure`: the core returned before it for them.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
from collections.abc import Iterable, Mapping
from typing import Any

from atc.store import counters

BACKOFF_SECONDS = 300
# Review-worktree preflight failures the runner already repaired and retried
# once (core 0272b4b #397, e36f1fc #402). None proves residue, so none is a
# hand-off or a no-progress fingerprint: each is an ordinary charged attempt.
# `worktree_dirty` is absent on purpose — it arrives as the runner's
# `review-response-dirty-worktree` escalation.
PREFLIGHT_RETRY_SUBTYPES = frozenset(
    {"worktree_missing", "worktree_probe_failed", "review_worktree_foreign"}
)
MAX_BACKOFF_SECONDS = 3600


def _progress_key(job) -> str:
    return f"review-progress:{job.repo}#{job.number}"


def _counter_key(job) -> str:
    return f"review:{job.repo}#{job.number}"


def input_hash(head_sha: str, threads: Iterable[str]) -> str:
    payload = json.dumps(
        {
            "head_sha": str(head_sha),
            "unresolved_thread_ids": sorted({str(t) for t in threads}),
        },
        separators=(",", ":"),
    )
    return hashlib.sha256(payload.encode()).hexdigest()


def fingerprint(head_sha: str, threads: Iterable[str], identity: str) -> str:
    payload = json.dumps(
        {
            "head_sha": str(head_sha),
            "unresolved_thread_ids": sorted({str(t) for t in threads}),
            "failure_reason": " ".join(str(identity).split()),
        },
        separators=(",", ":"),
    )
    return hashlib.sha256(payload.encode()).hexdigest()


def backoff(attempt: int) -> int:
    multiplier = 2 ** min(max(int(attempt) - 1, 0), 30)
    return int(min(MAX_BACKOFF_SECONDS, BACKOFF_SECONDS * multiplier))


def record_failure(
    conn: Any, job, run: Mapping[str, Any], detail: Mapping[str, Any]
) -> tuple[bool, str, int]:
    """(terminal, failure reason, attempt) after one failed bot round."""
    ws, pid = job.workspace_id, job.project_id
    attempt = counters.get(conn, ws, pid, _counter_key(job))
    reason = " ".join(str(run.get("headline") or run.get("result") or "").split())[:500]
    identity = " ".join(
        str(detail.get("failure_identity") or reason or "agent_failure").split()
    )[:500]
    head = str(detail.get("pushed_sha") or detail.get("sha") or "")
    # Head-only input (D46): the plane cannot read the review threads inside
    # this transaction, and a thread-id source differing from the gate's read
    # would re-arm a loop spuriously. A moved head is still the re-arm signal.
    threads: list[str] = []
    digest = input_hash(head, threads)
    print_ = fingerprint(head, threads, identity)
    previous = counters.evidence(conn, ws, pid, _progress_key(job))
    repeats = (
        int(previous.get("repeats", 0)) + 1
        if previous.get("fingerprint") == print_
        else 1
    )
    known = identity != "unpublished_work_unknown_commit"
    terminal = identity == "completion_missing_immediate_clean_exit" or (
        known and repeats >= 2
    )
    delay = 0 if terminal else backoff(attempt)
    counters.set_evidence(
        conn,
        ws,
        pid,
        _progress_key(job),
        {
            "input_hash": digest,
            "fingerprint": print_,
            "failure_reason": reason,
            "attempt": attempt,
            "repeats": repeats,
            "terminal": terminal,
            "next_retry_at": (
                dt.datetime.now(dt.UTC) + dt.timedelta(seconds=delay)
            ).isoformat(),
        },
        cooldown_seconds=delay or None,
    )
    if previous and previous.get("input_hash") != digest:
        # Progress made during the failed run re-arms like a later poll would.
        counters.reset(conn, ws, pid, _counter_key(job))
    return terminal, reason or "unchanged failure", attempt


def gate(conn: Any, job, head_sha: str, threads: Iterable[str]) -> tuple[str, dict]:
    """`review_retry_gate`: ready | rearmed | terminal | backoff."""
    ws, pid = job.workspace_id, job.project_id
    record = counters.evidence(conn, ws, pid, _progress_key(job))
    if not record:
        return "ready", {}
    if record.get("input_hash") != input_hash(head_sha, threads):
        counters.reset(conn, ws, pid, _progress_key(job))
        counters.reset(conn, ws, pid, _counter_key(job))
        return "rearmed", {}
    if record.get("terminal") is True:
        return "terminal", record
    if counters.cooling_down(conn, ws, pid, _progress_key(job)):
        return "backoff", record
    return "ready", record


def last(conn: Any, job) -> dict:
    return counters.evidence(conn, job.workspace_id, job.project_id, _progress_key(job))


def clear(conn: Any, job) -> None:
    counters.reset(conn, job.workspace_id, job.project_id, _progress_key(job))
