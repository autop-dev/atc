"""Reviewer runtime startup faults and recovery, the plane half (core 3ad2da6).

Ported from dispatcher.py @829afa7 (#510): the call sites of
`_is_review_runtime_startup_failure`, `_record_review_runtime_startup_failure`
and `_requeue_recovered_review_runtime` in `pr_review` and `pre_review`.

The runner already spent the one in-job retry of a startup fault (an
`error_during_execution` with zero turns, nothing published, under 10 s) and
reports the final run. Here, in the terminal transaction:

* a report whose reviewer call succeeded (`reviewer_healthy`, or a verdict
  that needed a call) is recovery evidence: an unhealthy (project, runtime)
  becomes healthy, its incident resolves and one ordinary `pr_review` is
  queued for every affected PR except the one just reviewed, each through the
  outbox's `enqueue` (the builders' gates apply, workspace-scoped);
* a report that ends on a startup fault is counted
  (`atc.store.review_health`): three within 300 s open one fixed-text
  incident, and while the runtime is unhealthy the job is left waiting for
  that recovery — a pending status instead of a per-PR failure; a pre-review
  draft is still published, without the failure marker (`atc.verdicts`).

The plane re-derives the classification from the reported run rather than
trusting a runner flag, and takes the runtime from its own packet route —
the reviewer the project configured, as the core's `rv.name`. A forged
healthy signal can only resolve the incident early and queue ordinary
reviews; a forged fault needs a leased review job of this project.
"""

from __future__ import annotations

import math
from collections.abc import Mapping
from typing import Any

from atc.flows.outcomes import Job
from atc.store import actions as outbox
from atc.store import review_health

# A run with zero turns never reviewed anything, however long the CLI spent
# reconnecting: Codex's "workspace routing discovery failed" retries took
# 34-48 s on 2026-10-11 and each charged a pre-review attempt (control C62;
# the core's bound was 10 s).
STARTUP_MAX_SECONDS = 300
UNHEALTHY_NOTE = "review runtime unhealthy — awaiting recovery"


def runtime_of(packet: Mapping[str, Any]) -> str:
    route = packet.get("route") if isinstance(packet.get("route"), Mapping) else {}
    full = route.get("full") if isinstance(route.get("full"), Mapping) else {}
    return review_health.valid_runtime(full.get("provider"))


def startup_fault(run: Any) -> bool:
    """`_is_review_runtime_startup_failure` on the reported run."""
    if not isinstance(run, Mapping) or run.get("ok"):
        return False
    elapsed, turns = run.get("elapsed_seconds"), run.get("turns")
    if isinstance(elapsed, bool) or not isinstance(elapsed, int | float):
        return False
    return (
        run.get("subtype") == "error_during_execution"
        and type(turns) is int
        and turns == 0
        and math.isfinite(elapsed)
        and 0 <= elapsed < STARTUP_MAX_SECONDS
        and not run.get("pushed")
        and not run.get("pushed_sha")
        and not run.get("pr")
    )


def _parts(kind: str, outcome: str, detail: Mapping[str, Any]) -> tuple[bool, Any]:
    """(a reviewer call succeeded, the failed reviewer run or None)."""
    if kind == "pre_review":
        block = detail.get("pre_review")
        block = block if isinstance(block, Mapping) else {}
        healthy = block.get("reviewer_healthy") is True or block.get("result") in {
            "verdict",
            "fix_failed",
            "credential_invalid",
        }
        run = block.get("run") if block.get("result") == "fail_open" else None
        return healthy, run
    verdict = (
        detail.get("verdict") if isinstance(detail.get("verdict"), Mapping) else {}
    )
    invocations = verdict.get("invocations")
    healthy = detail.get("reviewer_healthy") is True or (
        outcome == "succeeded" and type(invocations) is int and invocations > 0
    )
    return healthy, detail.get("run") if outcome == "failed" else None


def reviewer_never_ran(kind: str, outcome: str, detail: Mapping[str, Any]) -> bool:
    """The report ends on a reviewer runtime fault: nothing was reviewed, so
    the claim's attempt charge is refunded (control C62)."""
    healthy, run = _parts(kind, outcome, detail)
    return not healthy and startup_fault(run)


def would_wait(
    conn: Any,
    workspace_id: str,
    project_id: str,
    kind: str,
    packet: Mapping[str, Any],
    outcome: str,
    detail: Mapping[str, Any],
) -> bool:
    """Read-only forecast of `settle` for the pre-review poster, which runs
    before the terminal transaction: will this report leave the job waiting
    on an unhealthy runtime? A healthy call in the same report resets the
    window first, as `settle` does."""
    runtime = runtime_of(packet)
    healthy, run = _parts(kind, outcome, detail)
    if not runtime or not startup_fault(run):
        return False
    if healthy:
        return review_health.THRESHOLD <= 1
    return review_health.would_be_unhealthy(conn, workspace_id, project_id, runtime)


def settle(conn: Any, job: Job, outcome: str, detail: Mapping[str, Any]) -> bool:
    """Apply one review report to the runtime's health; True when it ended on
    a startup fault and the runtime is unhealthy (the job then waits for
    recovery). Recovery is applied first, as the core requeued after each
    healthy chunk before a later chunk could fail."""
    runtime = runtime_of(job.packet)
    if not runtime or job.repo_id is None:
        return False
    healthy, run = _parts(job.kind, outcome, detail)
    ws, pid = job.workspace_id, job.project_id
    if healthy:
        targets = review_health.recover(conn, ws, pid, runtime, job_id=job.id)
        _requeue(conn, job, runtime, targets)
    if not startup_fault(run):
        return False
    return review_health.record_fault(
        conn,
        ws,
        pid,
        runtime,
        {"repo_id": int(job.repo_id), "number": job.number},
        project_name=_project_name(conn, job),
        job_id=job.id,
    )


def _requeue(conn: Any, job: Job, runtime: str, targets: list[dict[str, int]]) -> None:
    """One ordinary final review per affected PR; the PR just reviewed is
    already answered (the core acknowledged it first)."""
    for target in targets:
        if (target["repo_id"], target["number"]) == (job.repo_id, job.number):
            continue
        dedup = (
            f"review-runtime-recover:{runtime}:{target['repo_id']}#"
            f"{target['number']}:{job.id}"
        )
        outbox.plan(
            conn,
            job.workspace_id,
            job.project_id,
            dedup,
            [
                outbox.Planned(
                    kind="enqueue",
                    dedup=dedup,
                    repo_id=target["repo_id"],
                    number=target["number"],
                    payload={
                        "kind": "pr_review",
                        "repo_id": target["repo_id"],
                        "number": target["number"],
                    },
                )
            ],
            job_id=job.id,
        )


def _project_name(conn: Any, job: Job) -> str:
    row = conn.execute(
        "SELECT slug FROM projects WHERE workspace_id = %s AND id = %s",
        (job.workspace_id, job.project_id),
    ).fetchone()
    return str(row["slug"]) if row else str(job.project_id)
