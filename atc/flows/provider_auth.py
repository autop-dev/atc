"""The plane half of a runner's provider login fault (spec 029 US4).

The runner reclassifies a job run whose runtime refused its login as
`provider_auth_fault` (the run block, the pre-review's own run, or its
repair's `fix.run`) and names itself (`runner_name`). That is the runner's
fault, not the work's, so in the lease's terminal transaction and before any
flow tail:

* the claim's attempt charge is refunded with the "nobody charged since"
  guard (`counters.refund`); a pre-review head's evidence is left as it is;
* a review kind's commit status goes `pending` with the waiting note; no
  verdict, comment, label or card move, and no review-retry, review-runtime
  health, unclassified-failure or suppression accounting;
* the same work is queued again in that transaction (FR-017) under the
  same logical key — the faulted row yields the key as a terminal one does,
  a once-keyed kind (a mention's comment) included — with the job's packet
  and route runtime (only a runner advertising it claims it) and the fault
  list in `packet.auth_faults`; the third consecutive fault on one logical
  key hands the PR or issue to a human with every runner, runtime and line
  named.

The fault history lives in `retry_state` under `provider-auth:<logical key>`
(FR-018): a job that intake or a sweep creates under the key afterwards
still counts the earlier faults. Any other ending of
the key clears it, a cancellation and a lost lease's terminal ending included
(the lease store's `_end_auth_faults` on every path to `cancelled` and on an
expired lease's exhaustion; reconciliation's terminal decision). The hand-off
turns it into a capped hold that `gates.check` honours, so a job intake or a
sweep builds before the deferred escalation applies `needs-human` stops too;
removing the label (`intake.resolve_escalations`) releases it and resumes
afresh: intake or the sweep builds a re-keyed kind again, and a once-keyed
one (a mention's comment, which nothing re-creates) is queued again here. A
job with no PR or issue (the day's retro) hands off as an open console
escalation on its target instead, resolved by the target's next ending that
is not a login fault.

A forged fault needs a leased job of this project and only re-queues it,
at most `MAX_FAULTS` times.
"""

from __future__ import annotations

import dataclasses
import re
import uuid
from collections.abc import Mapping
from typing import Any

from psycopg.types.json import Jsonb

from atc.flows.outcomes import ISSUE_KINDS, Job, Plan, charged_key
from atc.flows.review_context import commit_oid
from atc.redact import redact_text
from atc.store import counters

SUBTYPE = "provider_auth_fault"
MAX_FAULTS = 3
NOTE = (
    "provider login failed on runner {runner} ({runtime}); "
    "waiting for a runner with a working login"
)
CAP_NOTE = "provider login failed on 3 attempts"
HOLD_NOTE = "held: provider login failed on 3 attempts — remove needs-human"
CAP_POLICY = "provider-auth-fault-cap"
STATUS_KINDS = frozenset({"pre_review", "pr_review", "address_review"})
LINE_MAX = 300
# Runner names (`v1_runners._NAME`) and runtime names: safe in a comment.
_NAME = re.compile(r"[a-z0-9][a-z0-9_.-]{0,62}")


@dataclasses.dataclass(frozen=True)
class Fault:
    runner: str
    runtime: str
    line: str


def fault(detail: Mapping[str, Any]) -> Fault | None:
    """The fault a terminal report carries, re-derived from its run block.
    A job's own run decides; the pre-review's run, then its repair's
    (`fix.run`), only when there is none (an implement whose in-lease
    pre-review faulted still published)."""
    block = detail.get("pre_review")
    run = detail.get("run")
    if not isinstance(run, Mapping) and isinstance(block, Mapping):
        fix = block.get("fix") if isinstance(block.get("fix"), Mapping) else {}
        runs = (block.get("run"), fix.get("run"))
        run = next((r for r in runs if _faulted(r)), None)
    if _faulted(run):
        name = str(detail.get("runner_name") or "")
        runtime = str(run.get("provider") or "")
        return Fault(
            runner=name if _NAME.fullmatch(name) else "unknown runner",
            runtime=runtime if _NAME.fullmatch(runtime) else "unknown",
            line=redact_text(str(run.get("terminal_reason") or ""))[:LINE_MAX],
        )
    return None


def _faulted(run: Any) -> bool:
    return isinstance(run, Mapping) and run.get("subtype") == SUBTYPE


def attributed(conn: Any, workspace_id: str, attempt_id: str, found: Fault) -> Fault:
    """The fault named after the attempt's authenticated runner: a runner
    cannot report a fault under another's name."""
    row = conn.execute(
        "SELECT r.name FROM attempts a JOIN runners r ON r.id::text = a.runner_id "
        "WHERE a.workspace_id = %s AND a.id = %s",
        (workspace_id, attempt_id),
    ).fetchone()
    return dataclasses.replace(found, runner=str(row["name"])) if row else found


HISTORY = "provider-auth:{key}"


# Kinds keyed once (by their comment): nothing re-creates them after the
# cap, so releasing the hold queues the stopped job again.
ONCE_KEYED = frozenset({"issue_mention"})


def clear(conn: Any, job: Job) -> None:
    """Any other ending of the logical key ends its run of faults; a capped
    hold stays until a person removes `needs-human`. A numberless target's
    cap escalation resolves."""
    conn.execute(
        "DELETE FROM retry_state WHERE workspace_id = %s AND scope = %s "
        "AND state_key = 'provider-auth:' || (SELECT idempotency_key FROM jobs "
        "WHERE workspace_id = %s AND id = %s) AND evidence->>'hold' IS NULL",
        (job.workspace_id, job.project_id, job.workspace_id, job.id),
    )
    if not job.number:
        conn.execute(
            "UPDATE escalations SET status = 'resolved', resolved_at = "
            "CURRENT_TIMESTAMP WHERE workspace_id = %s AND project_id = %s "
            "AND reason = %s AND status = 'open' AND scope = (SELECT target "
            "FROM jobs WHERE workspace_id = %s AND id = %s)",
            (job.workspace_id, job.project_id, CAP_POLICY, job.workspace_id, job.id),
        )


def held(conn: Any, workspace_id: str, project_id: str, key: str) -> bool:
    """The logical key's work was handed off at the cap and not resumed."""
    recorded = counters.evidence(
        conn, workspace_id, project_id, HISTORY.format(key=key)
    )
    return bool(recorded.get("hold"))


def release(conn: Any, workspace_id: str, project_id: str, scope: str) -> None:
    """`needs-human` left the PR or issue (`pr:<repo>#<n>`, `issue:...`):
    its capped holds end and the next fault starts a fresh run. A once-keyed
    job the cap stopped is queued again, with no faults in its packet."""
    released = conn.execute(
        "DELETE FROM retry_state WHERE workspace_id = %s AND scope = %s "
        "AND state_key LIKE 'provider-auth:%%' AND evidence->>'hold' = %s "
        "RETURNING state_key",
        (workspace_id, str(project_id), scope),
    ).fetchall()
    for row in released:
        key = str(row["state_key"]).removeprefix("provider-auth:")
        stopped = conn.execute(
            "SELECT id FROM jobs WHERE workspace_id = %s AND project_id = %s "
            "AND idempotency_key = %s AND state = 'needs_human' AND kind = ANY(%s) "
            "FOR UPDATE",
            (workspace_id, str(project_id), key, sorted(ONCE_KEYED)),
        ).fetchone()
        if stopped is not None:
            _requeue(conn, workspace_id, str(stopped["id"]), key, None)


def _hold_scope(conn: Any, job: Job) -> str:
    """The escalation's scope (`actions._escalate`): the PR, or the issue in
    its own repository."""
    entity = "issue" if job.kind in ISSUE_KINDS else "pr"
    repo = job.repo
    if entity == "issue" and job.issue_repo_id != job.repo_id:
        row = conn.execute(
            "SELECT full_name FROM github_repos WHERE id = %s", (job.issue_repo_id,)
        ).fetchone()
        repo = str(row["full_name"]) if row else repo
    return f"{entity}:{repo}#{job.number}"


def reported_head(job: Job, detail: Mapping[str, Any]) -> str:
    """The head the run reported (a pre-review block's or verdict's
    `head_sha`, a revise's `sha`), else the head the job was built for."""
    block = detail.get("pre_review")
    verdict = detail.get("verdict")
    for source, key in (
        (block, "head_sha"),
        (verdict, "head_sha"),
        (detail, "head_sha"),
        (detail, "sha"),
    ):
        if isinstance(source, Mapping) and commit_oid(source.get(key)):
            return commit_oid(source.get(key)).lower()
    pr = job.packet.get("pr")
    head = str(pr.get("head_sha") or "") if isinstance(pr, Mapping) else ""
    return head or str(job.packet.get("head_sha") or "")


def settle(
    conn: Any,
    plan: Plan,
    job: Job,
    detail: Mapping[str, Any],
    charged: int | None,
    fault: Fault,
) -> tuple[str, str]:
    """(state, note): `skipped` and requeued, or `needs_human` at the cap."""
    ws, pid = job.workspace_id, job.project_id
    charge = charged_key(job)
    if charge and charged:
        counters.refund(conn, ws, pid, charge, int(charged))
    note = NOTE.format(runner=fault.runner, runtime=fault.runtime)
    row = conn.execute(
        "SELECT idempotency_key, target FROM jobs WHERE workspace_id = %s AND id = %s",
        (ws, job.id),
    ).fetchone()
    key = str(row["idempotency_key"])
    history = HISTORY.format(key=key)
    recorded = counters.evidence(conn, ws, pid, history)
    previous = recorded.get("faults")
    faults = (
        [f for f in previous if isinstance(f, Mapping)]
        if isinstance(previous, list)
        else []
    )
    faults = [*faults[-(MAX_FAULTS - 1) :], dataclasses.asdict(fault)]
    count = int(recorded.get("count") or 0) + 1
    capped = count >= MAX_FAULTS
    if job.kind in STATUS_KINDS:
        # FR-016: `pending` with the fault's line, at the cap as before it.
        plan.status(job.kind, "pending", note, sha=reported_head(job, detail))
    if capped:
        if not job.number:  # the day's retro has no PR or issue to hold
            counters.reset(conn, ws, pid, history)
            _escalate_target(conn, job, str(row["target"]), faults)
        else:
            hold = _hold_scope(conn, job)
            record = {"count": count, "faults": faults, "hold": hold}
            counters.set_evidence(conn, ws, pid, history, record)
            plan.escalate(
                "issue" if job.kind in ISSUE_KINDS else "pr",
                CAP_POLICY,
                _cap_comment(faults),
            )
        return "needs_human", CAP_NOTE
    counters.set_evidence(conn, ws, pid, history, {"count": count, "faults": faults})
    _requeue(conn, ws, job.id, key, {"count": count, "faults": faults})
    return "skipped", note


def _escalate_target(
    conn: Any, job: Job, target: str, faults: list[Mapping[str, Any]]
) -> None:
    """The operator's hand-off for a job with no PR or issue: an open
    escalation on its target (the console's list), naming every runner,
    runtime and line as the comment would."""
    evidence = {"reason": _cap_comment(faults), "job_id": job.id}
    conn.execute(
        """
        INSERT INTO escalations (workspace_id, scope, reason, status, evidence,
                                 project_id)
        VALUES (%s, %s, %s, 'open', %s, %s)
        ON CONFLICT (workspace_id, scope, reason) DO UPDATE
        SET evidence = EXCLUDED.evidence, status = 'open', resolved_at = NULL,
            created_at = CASE WHEN escalations.status = 'open'
                              THEN escalations.created_at
                              ELSE CURRENT_TIMESTAMP END
        """,
        (job.workspace_id, target, CAP_POLICY, Jsonb(evidence), job.project_id),
    )


def _requeue(
    conn: Any, ws: str, job_id: str, key: str, faults: Mapping[str, Any] | None
) -> None:
    """FR-017: the same job again under its logical key, queued in the
    terminal transaction. The faulted row, terminal when it commits, gives
    up the key as `create_job_in` takes it from a terminal one; the copy
    keeps the packet, the priority and the route's runtime, like the lease's
    own requeue of a job (no builder or gate runs again). The packet keeps a
    pre-review's `fix_route` too, so the claim still requires its repair's
    runtime as well as the reviewer's. `faults` None: a released hold's
    fresh start, without the earlier faults."""
    extra = {"auth_faults": dict(faults)} if faults is not None else {}
    conn.execute(
        "UPDATE jobs SET idempotency_key = %s WHERE workspace_id = %s AND id = %s",
        (f"{key}:terminal:{job_id}", ws, job_id),
    )
    conn.execute(
        "INSERT INTO jobs (id, workspace_id, project_id, idempotency_key, kind, "
        "target, priority, state, packet, repo_id, runtime, mutating, "
        "max_attempts) SELECT %s, workspace_id, project_id, %s, kind, target, "
        "priority, 'queued', (packet - 'auth_faults') || %s, repo_id, runtime, "
        "mutating, max_attempts FROM jobs WHERE workspace_id = %s AND id = %s",
        (str(uuid.uuid4()), key, Jsonb(extra), ws, job_id),
    )


def _cap_comment(faults: list[Mapping[str, Any]]) -> str:
    lines = [
        f"Autop stopped: the provider login failed on {len(faults)} "
        f"attempt{'s' if len(faults) > 1 else ''} of this work, so it is not "
        "retried automatically.",
        "",
    ]
    for f in faults:
        line = " ".join(str(f.get("line") or "").replace("`", "'").split())
        lines.append(
            f"- runner `{f.get('runner')}` ({f.get('runtime')}): "
            f"`{line or '(no line reported)'}`"
        )
    lines += [
        "",
        "Log the runtime in again on those runners (see the Runners page), "
        "then remove `needs-human` to resume.",
    ]
    return "\n".join(lines)
