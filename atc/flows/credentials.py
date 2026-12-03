"""The plane half of a credential cause in a terminal report.

Ported from dispatcher.py @f597b8d (#469, on 0471f06 #432) — `_finish_run`'s
`credential_invalid` branch ("retrying": no failure accounting),
`_finish_credential_failure_retry` (refund the charged attempt), the
address_review / pre_review credential tails (pending status, reaction
removed, the draft kept) and `handle_credential_preflight` /
`_record_credential_incident` — and @fb0ed26 (#439)
`_raise_publication_check_auth_alert`. The runner names the cause
(`credential_check`); here it becomes job state, counters and incidents
(`atc.store.incidents`), all inside the terminal transaction.

* `credential_invalid` — before any flow tail runs: the claim's attempt
  charge is refunded, no issue-level needs-human, no board move, no
  "will not retry" comment, no review-retry failure; the job ends `failed`
  with the cause in its note, and the target stays eligible for the next
  dispatch. One incident per (workspace, project, org).
* `publication_check_auth_failed` — recorded as the org incident, then the
  flow's own tail runs (implement blocks the card without a per-issue
  hand-off, `outcomes_implement`).

Autop adaptation: the cause comes from the Coder-token broker's refusal, not
the core's stderr regex (see the runner's `credential_check`), and a
stale-lease refusal never reaches here — that attempt reports nothing.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from atc.flows.outcomes import Job, Plan, charged_key, trigger_of
from atc.store import actions as outbox
from atc.store import counters, incidents

CREDENTIAL_INVALID = "credential_invalid"
AUTH_FAILED = "publication_check_auth_failed"
RETRYING = "credential authentication failed; retrying"
_CAUSE = {CREDENTIAL_INVALID: incidents.CREDENTIAL_INVALID}
_CAUSE[AUTH_FAILED] = incidents.PUBLICATION_AUTH
# Kinds whose claim posted a pending commit status (`on_claim`).
_PENDING_STATUS = frozenset({"ci_fix", "address_review", "pre_review"})


def cause(detail: Mapping[str, Any]) -> tuple[str, str]:
    """(cause, bounded detail) the runner reported, or ("", "")."""
    fact = detail.get("credential")
    if isinstance(fact, Mapping) and fact.get("state") in _CAUSE:
        return str(fact["state"]), str(fact.get("detail") or "")[:500]
    run = detail.get("run")
    if isinstance(run, Mapping) and run.get("subtype") in _CAUSE:
        text = run.get("completion_detail") or run.get("result") or ""
        return str(run["subtype"]), str(text)[:500]
    block = detail.get("pre_review")
    if isinstance(block, Mapping) and block.get("result") == CREDENTIAL_INVALID:
        fix = block.get("fix") if isinstance(block.get("fix"), Mapping) else {}
        return CREDENTIAL_INVALID, str(fix.get("reason") or "")[:500]
    return "", ""


def _org(job: Job) -> str:
    return job.repo.partition("/")[0]


def record(conn: Any, job: Job, which: str, text: str) -> None:
    """Count the incident; when this report opened it, plan its one
    operator task (core 5885ecf `handle_credential_preflight` →
    `file_credential_human_task`).

    The core filed a marker-backed `human-task` best-effort with the very
    credential that had just failed. Autop files it as Autop ATC — another
    App, unaffected by a Coder-token refusal — into the project's control
    repo only (D41), through the outbox in this (epoch-checked) terminal
    transaction. It gets its own action group, so a failed filing never
    holds up the job's own card/label steps, and it is planned only on the
    opening report: a repeat just counts. The executor dedups by marker
    (`atc.incident_task`)."""
    cause = _CAUSE[which]
    opened = incidents.record(
        conn,
        job.workspace_id,
        job.project_id,
        _org(job),
        cause,
        detail=text,
        repo=job.repo,
        job_id=job.id,
    )
    if not opened:
        return
    project = conn.execute(
        "SELECT control_repo_id FROM projects WHERE workspace_id = %s AND id = %s",
        (job.workspace_id, job.project_id),
    ).fetchone()
    if project is None:
        return
    outbox.plan(
        conn,
        job.workspace_id,
        job.project_id,
        f"incident-task:{job.project_id}:{_org(job).lower()}:{cause}",
        [
            outbox.Planned(
                kind="incident_task",
                dedup=f"job:{job.id}:incident-task:{cause}",
                repo_id=int(project["control_repo_id"]),
                payload={
                    "org": _org(job),
                    "cause": cause,
                    "repo": job.repo,
                    "detail": text,
                },
            )
        ],
        job_id=job.id,
    )


def settle_invalid(
    conn: Any, plan: Plan, job: Job, text: str, charged: int | None
) -> tuple[str, str]:
    """`credential_invalid`, for every kind: nothing is charged and nothing
    is handed to a human; the next dispatch runs once the credential works."""
    ws, pid = job.workspace_id, job.project_id
    key = charged_key(job)
    if key and charged:
        counters.refund(conn, ws, pid, key, int(charged))
    trigger = trigger_of(job)
    if trigger:
        # The core removed its reaction and left the review replayable.
        plan.add(
            "unreact",
            "unreact-eyes",
            comment_id=trigger[0],
            comment_kind=trigger[1],
            content="eyes",
        )
    if job.kind in _PENDING_STATUS:
        pr = job.packet.get("pr")
        sha = str(pr.get("head_sha") or "") if isinstance(pr, Mapping) else ""
        plan.status(job.kind, "pending", RETRYING, sha=sha)
    record(conn, job, CREDENTIAL_INVALID, text)
    return "failed", f"{CREDENTIAL_INVALID} — {text}"[:120]


def clear_on_proof(conn: Any, job: Job, detail: Mapping[str, Any]) -> None:
    """A proven publication clears the auth-proof incident: the same Coder
    identity just read its own push back (the core's alert had no clear;
    Autop keeps the console list honest)."""
    run = detail.get("run")
    if isinstance(run, Mapping) and run.get("ok") and run.get("pushed") and job.repo:
        incidents.clear(
            conn,
            job.workspace_id,
            job.project_id,
            _org(job),
            incidents.PUBLICATION_AUTH,
        )
