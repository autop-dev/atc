"""Review-runtime health per (workspace, project, runtime) — core 3ad2da6 (#510).

Ported from dispatcher.py @829afa7 `_review_runtime_health_state`,
`_record_review_runtime_startup_failure`, `_raise_review_runtime_unhealthy_alert`,
`_recover_review_runtime` and `_ack_recovered_review_runtime`. The core kept a
locked JSON file per machine; Autop keeps the same projection in PostgreSQL,
with no migration:

* the window and the targets live in the `retry_state` row
  `review-runtime:{runtime}` of the project (`scope` = project id), as
  evidence `{failures: [epoch seconds], pending: [...], affected: [...],
  unhealthy}` — a target is `{repo_id, number}` of this project;
* the one operator-visible alert is a row in `escalations` (the D77 incident
  mechanism): reason `review-runtime-unhealthy`, scope
  `project:{id}/runtime:{runtime}`, a fixed text and a repeat count, opened
  and resolved with an audit event. It replaces the core's notify-URL alert.

Concurrency: one transaction-scoped advisory lock per (workspace, project,
runtime) serialises the read-modify-write, as the core's process and file
locks did. Time is the database's (`CURRENT_TIMESTAMP`, the transaction's
start), so every plane replica agrees. Every function takes the caller's
connection: the health moves in the terminal transaction of the report that
proved it, epoch-checked by the lease.
"""

from __future__ import annotations

import re
from typing import Any

from psycopg.types.json import Jsonb

REASON = "review-runtime-unhealthy"
WINDOW_SECONDS = 300
THRESHOLD = 3
MAX_FAILURES = 100
# Bounds a hostile or runaway state row; the affected set is a work queue, so
# it is capped far above any real project's open-PR count, never truncated to
# the diagnostic window.
MAX_TARGETS = 1_000
_RUNTIME = re.compile(r"[a-z0-9_.-]{1,80}")


def valid_runtime(runtime: Any) -> str:
    value = str(runtime or "").strip().lower()
    return value if _RUNTIME.fullmatch(value) else ""


def key(runtime: str) -> str:
    return f"review-runtime:{runtime}"


def scope(project_id: str, runtime: str) -> str:
    return f"project:{project_id}/runtime:{runtime}"


def alert_text(project: str, runtime: str, count: int) -> str:
    """`_raise_review_runtime_unhealthy_alert`: fixed text, no diagnostic."""
    return (
        "Autop runtime unhealthy: "
        f"{count} zero-turn review startup failures were observed for project "
        f"`{project}` and runtime `{runtime}`. Affected PR reviews are paused "
        "until a later healthy review call proves recovery."
    )


def _lock(conn: Any, workspace_id: str, project_id: str, runtime: str) -> None:
    conn.execute(
        "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
        (f"{workspace_id}:{project_id}:{key(runtime)}",),
    )


def _now(conn: Any) -> float:
    row = conn.execute("SELECT extract(epoch FROM CURRENT_TIMESTAMP) AS t").fetchone()
    return float(row["t"])


def _targets(raw: Any) -> list[dict[str, int]]:
    out: list[dict[str, int]] = []
    for item in raw if isinstance(raw, list) else []:
        if not isinstance(item, dict):
            continue
        repo_id, number = item.get("repo_id"), item.get("number")
        if type(repo_id) is int and type(number) is int and repo_id > 0 and number > 0:
            out.append({"repo_id": repo_id, "number": number})
    return out[-MAX_TARGETS:]


def state(conn: Any, workspace_id: str, project_id: str, runtime: str) -> dict:
    """The validated projection (`_review_runtime_health_state`): a malformed
    row reads as healthy and empty rather than pinning a hold."""
    row = conn.execute(
        "SELECT evidence FROM retry_state WHERE workspace_id = %s AND scope = %s "
        "AND state_key = %s",
        (workspace_id, str(project_id), key(runtime)),
    ).fetchone()
    raw = dict(row["evidence"]) if row else {}
    failures = [
        float(t)
        for t in (raw.get("failures") if isinstance(raw.get("failures"), list) else [])
        if isinstance(t, int | float) and not isinstance(t, bool) and t > 0
    ]
    return {
        "failures": failures[-MAX_FAILURES:],
        "pending": _targets(raw.get("pending")),
        "affected": _targets(raw.get("affected")),
        "unhealthy": raw.get("unhealthy") is True,
    }


def _save(
    conn: Any, workspace_id: str, project_id: str, runtime: str, st: dict
) -> None:
    if not (st["failures"] or st["pending"] or st["affected"] or st["unhealthy"]):
        conn.execute(
            "DELETE FROM retry_state WHERE workspace_id = %s AND scope = %s "
            "AND state_key = %s",
            (workspace_id, str(project_id), key(runtime)),
        )
        return
    conn.execute(
        """
        INSERT INTO retry_state (workspace_id, scope, state_key, attempts, evidence)
        VALUES (%s, %s, %s, 0, %s)
        ON CONFLICT (workspace_id, scope, state_key) DO UPDATE
        SET evidence = EXCLUDED.evidence, updated_at = CURRENT_TIMESTAMP
        """,
        (workspace_id, str(project_id), key(runtime), Jsonb(st)),
    )


def _audit(conn: Any, workspace_id: str, action: str, detail: dict) -> None:
    conn.execute(
        "INSERT INTO audit_log (workspace_id, action, detail) VALUES (%s, %s, %s)",
        (workspace_id, action, Jsonb(detail)),
    )


def _same(a: dict, b: dict) -> bool:
    return (a["repo_id"], a["number"]) == (b["repo_id"], b["number"])


def would_be_unhealthy(
    conn: Any, workspace_id: str, project_id: str, runtime: str
) -> bool:
    """Read-only: would one more startup fault leave the runtime unhealthy?
    The pre-review poster asks before the terminal transaction records the
    fault, to publish the draft without a failure marker (a concurrent report
    can make the answer one fault stale — at worst one extra or one missing
    marker, never a trapped draft)."""
    st = state(conn, workspace_id, project_id, runtime)
    if st["unhealthy"]:
        return True
    now = _now(conn)
    recent = [t for t in st["failures"] if now - WINDOW_SECONDS <= t <= now]
    return len(recent) + 1 >= THRESHOLD


def record_fault(
    conn: Any,
    workspace_id: str,
    project_id: str,
    runtime: str,
    target: dict[str, int],
    *,
    project_name: str,
    job_id: str,
) -> bool:
    """Record one terminal startup fault; True when the runtime is unhealthy
    after it. The fault that reaches the threshold opens the incident (one
    audited event); later faults of the same outage only count."""
    _lock(conn, workspace_id, project_id, runtime)
    st = state(conn, workspace_id, project_id, runtime)
    now = _now(conn)
    failures = [
        t for t in st["failures"] if now - WINDOW_SECONDS <= t <= now + WINDOW_SECONDS
    ][-(MAX_FAILURES - 1) :]
    failures.append(now)
    was_unhealthy = st["unhealthy"]
    unhealthy = was_unhealthy or len(failures) >= THRESHOLD
    pending, affected = st["pending"], st["affected"]
    if unhealthy:
        # Once the outage reaches the threshold, every fault in its window is
        # recovery work; during it, new faults join that work directly.
        for candidate in [*pending, target]:
            affected = [a for a in affected if not _same(a, candidate)] + [candidate]
        pending = []
    elif not any(_same(a, target) for a in affected):
        pending = [p for p in pending if not _same(p, target)] + [target]
    _save(
        conn,
        workspace_id,
        project_id,
        runtime,
        {
            "failures": failures,
            "pending": pending[-MAX_TARGETS:],
            "affected": affected[-MAX_TARGETS:],
            "unhealthy": unhealthy,
        },
    )
    if unhealthy:
        _incident(
            conn,
            workspace_id,
            project_id,
            runtime,
            opened=not was_unhealthy,
            text=alert_text(project_name, runtime, len(failures)),
            job_id=job_id,
        )
    return unhealthy


def _incident(
    conn: Any,
    workspace_id: str,
    project_id: str,
    runtime: str,
    *,
    opened: bool,
    text: str,
    job_id: str,
) -> None:
    evidence = {"reason": text, "runtime": runtime, "job_id": job_id, "count": 1}
    conn.execute(
        """
        INSERT INTO escalations (workspace_id, scope, reason, status, evidence,
                                 project_id)
        VALUES (%s, %s, %s, 'open', %s, %s)
        ON CONFLICT (workspace_id, scope, reason) DO UPDATE
        SET evidence = CASE WHEN escalations.status = 'open'
                            THEN escalations.evidence || jsonb_build_object(
                                'count',
                                COALESCE((escalations.evidence->>'count')::int, 1) + 1,
                                'job_id', EXCLUDED.evidence->'job_id')
                            ELSE EXCLUDED.evidence END,
            status = 'open',
            resolved_at = NULL,
            created_at = CASE WHEN escalations.status = 'open'
                              THEN escalations.created_at
                              ELSE CURRENT_TIMESTAMP END
        """,
        (workspace_id, scope(project_id, runtime), REASON, Jsonb(evidence), project_id),
    )
    if opened:
        _audit(
            conn,
            workspace_id,
            "review_runtime_unhealthy",
            {"project_id": str(project_id), "runtime": runtime, "job_id": job_id},
        )


def recover(
    conn: Any, workspace_id: str, project_id: str, runtime: str, *, job_id: str
) -> list[dict[str, int]]:
    """A healthy reviewer call (`_recover_review_runtime`): an unhealthy
    runtime is healthy again — its incident resolves (audited) and its
    affected targets are returned for requeueing, once; a sub-threshold
    window is simply closed, so a stale replay can never make a fresh
    isolated fault recoverable. The caller plans the requeues in this same
    transaction (durable outbox rows replace the core's acknowledgements)."""
    _lock(conn, workspace_id, project_id, runtime)
    st = state(conn, workspace_id, project_id, runtime)
    if not (st["unhealthy"] or st["failures"] or st["pending"] or st["affected"]):
        return []
    targets = st["affected"] if st["unhealthy"] else []
    _save(
        conn,
        workspace_id,
        project_id,
        runtime,
        {"failures": [], "pending": [], "affected": [], "unhealthy": False},
    )
    row = conn.execute(
        "UPDATE escalations SET status = 'resolved', resolved_at = CURRENT_TIMESTAMP "
        "WHERE workspace_id = %s AND project_id = %s AND scope = %s AND reason = %s "
        "AND status = 'open' RETURNING scope",
        (workspace_id, project_id, scope(project_id, runtime), REASON),
    ).fetchone()
    if row is not None or st["unhealthy"]:
        _audit(
            conn,
            workspace_id,
            "review_runtime_recovered",
            {
                "project_id": str(project_id),
                "runtime": runtime,
                "job_id": job_id,
                "requeued": len(targets),
            },
        )
    return targets
