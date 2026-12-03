"""A reviewer that could not run is not a code verdict (control C90).

shop-web#344 (2026-11-22): the PR reviewer on runner `macmini-1` searched
the home directory for the pinned spec (`find ~ -maxdepth 6 …`), printed
nothing for 300 s, and the runner's shell-phase watchdog killed it
(`phase_stall`). The plane posted `Autop / review` FAILURE with the stalled
command as its description; an operator's forced re-review did the same. A
red review context on a PR whose CI, E2E and pre-review were green read as a
code verdict, and nothing retried it.

A failed `pr_review` whose reported run ended on a runtime fault — the agent
stalled, timed out, never started, crashed or ended without a result — is
settled here instead of as an ordinary failure:

* the job's first attempt is requeued once (the job row goes back to
  `queued`; the lease store's next claim runs it again, on any runner), with a
  `pending` status saying so;
* a fault on a later attempt ends the job with an `error` status — GitHub's
  state for "could not run", not `failure` — whose description says it is not
  a code verdict and how to re-run it.

Neither posts a review, so neither counts toward the PR's review-round cap
(`review_context.reviewer_review_count` counts Reviewer-App reviews only).
A turn-capped review (`error_max_turns`) is not a runtime fault: it reviewed,
and its partial output is attached as before (`outcomes_pr._attach_partial`).
A moved head, an abort and a login fault (`provider_auth`) keep their own
paths, which run first. A zero-turn startup fault is retried by the runner in
the job and counted by the runtime-health tracker (`review_runtime`), whose
recovery requeues the PR: it gets the `error` status here, never a second
retry of its own.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from atc.flows import review_runtime
from atc.flows.outcomes import Job, Plan

# RunOutcome subtypes (runner `executor/outcome.py`) that mean the reviewer
# runtime could not finish a review, as opposed to a review that concluded.
RUNTIME_FAULTS: dict[str, str] = {
    "phase_stall": "shell phase stalled",
    "timeout": "wall-clock timeout",
    "invocation_fault": "invocation fault",
    "spawn_failed": "runtime did not start",
    "agent_start_failed": "runtime did not start",
    "completion_missing": "runtime ended without a result",
    "error_during_execution": "runtime execution error",
}
RETRY_DESCRIPTION = (
    "Reviewer runtime fault ({cause}), not a code verdict — retrying once"
)
ERROR_DESCRIPTION = (
    "Reviewer runtime fault ({cause}), not a code verdict — comment "
    "`@autop review` to re-run"
)
RETRIES = 1


def fault(outcome: str, detail: Mapping[str, Any]) -> str:
    """The plain cause of a runtime fault this report ended on, or ""."""
    if outcome != "failed" or detail.get("head_moved") or detail.get("abort"):
        return ""
    run = detail.get("run")
    if not isinstance(run, Mapping) or run.get("ok") or run.get("exhausted"):
        return ""
    return RUNTIME_FAULTS.get(str(run.get("subtype") or ""), "")


def _attempts(conn: Any, job: Job) -> tuple[int, int]:
    """(attempts used, the job's max_attempts), read in this transaction."""
    row = conn.execute(
        "SELECT j.max_attempts, (SELECT count(*) FROM attempts a "
        "WHERE a.workspace_id = j.workspace_id AND a.job_id = j.id) AS used "
        "FROM jobs j WHERE j.workspace_id = %s AND j.id = %s",
        (job.workspace_id, job.id),
    ).fetchone()
    return int(row["used"]), int(row["max_attempts"])


def settle(
    conn: Any,
    plan: Plan,
    job: Job,
    cause: str,
    sha: str,
    note: str,
    detail: Mapping[str, Any],
) -> tuple[str, str]:
    """Requeue the first runtime fault; end a repeated one as an `error`."""
    used, limit = _attempts(conn, job)
    startup = review_runtime.startup_fault(detail.get("run"))
    if not startup and used <= RETRIES and used < limit:
        description = RETRY_DESCRIPTION.format(cause=cause)
        plan.status("pr_review", "pending", description, sha=sha)
        return "queued", f"{description}: {note}"[:500]
    description = ERROR_DESCRIPTION.format(cause=cause)
    plan.status("pr_review", "error", description, sha=sha)
    return "failed", f"{description}: {note}"[:500]
