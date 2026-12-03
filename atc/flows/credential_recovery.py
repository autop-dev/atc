"""The no-agent exact-SHA recovery of a credential-refused implement (D78).

Ported from dispatcher.py @5885ecf (#464): the `credential_recovery_sha`
branch of `implement` (prior failure subtype in {credential failure,
`publication_check_auth_failed`} with a durable `publication_expected_sha`)
and the fail-closed rule around `retry_preserved_credential_publication`:
once the credential is healthy the kept commit is republished exactly, and
nothing about that state ever authorises a replacement coding run.

The split changes where each half lives:

* **Pending record.** When an implement ends on a credential cause with a
  40-hex expected SHA, the terminal transaction records
  `impl:{repo}#{n}:credential-recovery` in `retry_state` (evidence: the SHA,
  branch, the runner that holds the checkout, and two bounded counters).
  The SHA is the attempt's own report, stored by the plane — the runner-local
  marker the core used was rejected in D78 as forgeable by a later agent on
  the same machine. While the record exists `implement.build_job` refuses a
  fresh implement for the issue, whatever path asks (sweep pick, webhook,
  console).
* **Sweep.** Only a project without a credential hold sweeps (D78), and a
  record is acted on only while its org has no open `credential-invalid`
  incident. It queues `implement` under the issue's own idempotency key with
  `packet.recover = {sha, branch}`, `packet.runner_id` (the claim query
  admits only that runner) and `packet.min_protocol` = `protocol.RECOVER`
  (only a claim negotiated at protocol 4 sees it) — and only when that runner
  is registered at protocol ≥ 4, live and not draining. A bound job not
  claimed within `UNCLAIMED_SWEEPS` sweeps, a runner that becomes ineligible,
  or `MAX_REQUEUES` recovery jobs without an ending drop the binding and hand
  the issue to a human (`implement-worktree-recovery`): never a fresh agent.
* **Settle.** A published recovery settles as any implement publication and
  clears the record; `recovery: exact_sha_refused` (or any other ending but a
  still-refused credential) is one `implement-worktree-recovery` hand-off.
  A still-refused credential keeps the record behind its incident.

Every write shares its transaction with the terminal report or the sweep's
decision, and with an audit event. Nothing here holds or logs a token; the
reason text is the runner's already-redacted, bounded evidence.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Mapping
from typing import Any

from psycopg.types.json import Jsonb

from atc import protocol
from atc.db import NotFound, Rejected
from atc.store import actions as outbox
from atc.store import counters, incidents
from atc.store.leases import LeaseStore
from atc.store.runners import Runner, RunnerStore

log = logging.getLogger("atc.credential_recovery")

POLICY = "implement-worktree-recovery"
REFUSED = "exact_sha_refused"
CAUSES = frozenset({"credential_invalid", "publication_check_auth_failed"})
# Sweeps a bound recovery may stay unclaimed before the binding is dropped:
# the runner polls every few seconds, so three sweeps (minutes) without a
# claim means it is gone, stuck or missing the repo.
UNCLAIMED_SWEEPS = 3
# Recovery jobs queued for one record without a settled ending (abandons
# that exhausted their attempts, operator cancels of the lease): bounded.
MAX_REQUEUES = 3
_SHA = re.compile(r"^[0-9a-f]{40}$")
_LIVE = ("queued", "leased", "reconciling")


def key(repo: str, number: int) -> str:
    return f"impl:{repo}#{number}:credential-recovery"


def expected_sha(run: Mapping[str, Any]) -> str:
    """The attempt's durable expected SHA, only as a validated 40-hex id."""
    value = str(run.get("publication_expected_sha") or "").strip().lower()
    return value if _SHA.fullmatch(value) else ""


def pending(
    conn: Any, workspace_id: str, project_id: str, repo: str, number: int
) -> dict[str, Any]:
    """The pending record for an issue, or {}."""
    return counters.evidence(conn, workspace_id, project_id, key(repo, number))


def _audit(conn: Any, workspace_id: str, action: str, detail: dict) -> None:
    conn.execute(
        "INSERT INTO audit_log (workspace_id, action, detail) VALUES (%s, %s, %s)",
        (workspace_id, action, Jsonb(detail)),
    )


# ── settle ───────────────────────────────────────────────────────────────────


def observe(
    conn: Any,
    job: Any,
    attempt_id: str,
    detail: Mapping[str, Any],
    cause: str,
    state: str,
) -> None:
    """Keep the pending record in step with an implement's terminal report
    (called from `outcomes.settle`, inside its epoch-checked transaction).

    * A credential cause with an expected SHA opens (or refreshes) the record,
      bound to the runner of this attempt.
    * A recovery job refused its credential again: the record stays, pending
      behind the reopened incident.
    * A recovery that did not publish is handed off (`hand_off`); the record
      stays as a tombstone (`handed_off`).
    * Any other ending closes it: the recovery published, or an ordinary
      implement ran — a human chose that path.
    """
    if job.kind != "implement" or not job.repo or job.number <= 0:
        return
    ws, pid = job.workspace_id, job.project_id
    k = key(job.repo, job.number)
    recovering = isinstance(job.packet.get("recover"), Mapping)
    run = detail.get("run") if isinstance(detail.get("run"), Mapping) else {}
    sha = expected_sha(run)
    if not recovering and cause in CAUSES and sha:
        row = conn.execute(
            "SELECT runner_id FROM attempts WHERE workspace_id = %s AND id = %s",
            (ws, attempt_id),
        ).fetchone()
        runner_id = str(row["runner_id"]) if row and row["runner_id"] else ""
        branch = str(detail.get("branch") or job.packet.get("branch") or "")
        record = {
            "sha": sha,
            "branch": branch,
            "runner_id": runner_id,
            "repo_id": job.repo_id,
            "number": job.number,
            "cause": cause,
            # What the recovery job must reuse: the PR's base (an epic's
            # integration branch) and the pick's priority and epic.
            "base": job.packet.get("base"),
            "epic": job.packet.get("epic"),
            "priority": str(job.packet.get("priority") or "P1"),
            "source_job_id": job.id,
            "unclaimed_sweeps": 0,
            "requeues": 0,
        }
        counters.set_evidence(conn, ws, pid, k, record)
        _audit(
            conn,
            ws,
            "credential_recovery_pending",
            {
                "project_id": str(pid),
                "job_id": job.id,
                "repo": job.repo,
                "number": job.number,
                "sha": sha,
                "runner_id": runner_id,
                "cause": cause,
            },
        )
        return
    if recovering and cause == "credential_invalid":
        return
    if recovering and state != "succeeded":
        handed_off(conn, job.workspace_id, job.project_id, job.repo, job.number)
        return
    close(conn, job, "settled" if recovering else "superseded")


def handed_off(
    conn: Any, workspace_id: str, project_id: str, repo: str, number: int
) -> None:
    """Keep the record as a tombstone after a hand-off. The `needs-human`
    label and the Blocked card land later, through the outbox; until a human
    moves the card back to Todo (their authority, as `timeout_handoff`) the
    record still refuses a fresh implement, so a sweep that runs before the
    outbox cannot pick the issue."""
    k = key(repo, number)
    record = counters.evidence(conn, workspace_id, project_id, k)
    if record:
        counters.set_evidence(
            conn, workspace_id, project_id, k, {**record, "handed_off": True}
        )


def close(conn: Any, job: Any, why: str) -> None:
    ws, pid = job.workspace_id, job.project_id
    k = key(job.repo, job.number)
    if not counters.evidence(conn, ws, pid, k):
        return
    counters.reset(conn, ws, pid, k)
    _audit(
        conn,
        ws,
        "credential_recovery_closed",
        {
            "project_id": str(pid),
            "job_id": job.id,
            "ref": f"{job.repo}#{job.number}",
            "why": why,
        },
    )


def hand_off_reason(number: int, branch: str, sha: str, why: str) -> str:
    return (
        f"Autop could not republish the kept commit `{sha}` of `{branch}` for "
        f"issue #{number} after its credential recovered: {why[:500]}. The "
        "work is still in the runner's retained worktree; nothing was "
        "overwritten and no new coding run was started. Inspect the worktree "
        "and the remote branch, publish it by hand or return the card to "
        "Todo to start over."
    )


def hand_off(plan: Any, job: Any, why: str) -> tuple[str, str]:
    """The settle-side hand-off for a recovery job that did not publish
    (`outcomes_implement`, and an operator cancel in `outcomes.settle`):
    one `implement-worktree-recovery` escalation and the Blocked card, under
    the job's own action group. The record closes in `observe`/`close`."""
    recover = job.packet.get("recover") or {}
    plan.escalate(
        "issue",
        POLICY,
        hand_off_reason(
            job.number,
            str(recover.get("branch") or ""),
            str(recover.get("sha") or ""),
            why,
        ),
    )
    plan.add(
        "card",
        "card-blocked",
        job.number,
        to="Blocked",
        **{"from": ["Todo", "In Progress"]},
    )
    return "needs_human", f"exact-SHA recovery refused — {why}"[:120]


# ── sweep ────────────────────────────────────────────────────────────────────


def servable(runner: Runner | None) -> str:
    """Why this runner cannot take a recovery now ("" when it can)."""
    if runner is None:
        return "the runner holding the checkout no longer exists"
    if runner.revoked_at is not None:
        return "the runner holding the checkout was revoked"
    if runner.registered_at is None:
        return "the runner holding the checkout is not registered"
    if runner.drain_requested:
        return "the runner holding the checkout is draining"
    if (runner.protocol or 0) < protocol.RECOVER:
        return (
            f"the runner holding the checkout speaks protocol "
            f"{runner.protocol or 0}; exact-SHA recovery needs {protocol.RECOVER}"
        )
    return ""


def _runner(conn: Any, runners: RunnerStore, runner_id: str) -> Runner | None:
    try:
        return runners.runner_in(conn, runner_id)
    except NotFound:
        return None


def _escalate(
    conn: Any, project: Any, record: Mapping[str, Any], repo: str, why: str
) -> None:
    """Drop the binding and plan the one hand-off, in the caller's
    transaction: the `needs-human` label and the Blocked card are what keep
    the sweep from picking the issue for a fresh run afterwards."""
    ws, pid = project.workspace_id, project.id
    number, repo_id = int(record["number"]), int(record["repo_id"])
    sha, branch = str(record.get("sha") or ""), str(record.get("branch") or "")
    handed_off(conn, ws, pid, repo, number)
    tag = f"credential-recovery:{record.get('source_job_id')}:{sha[:12]}"
    outbox.plan(
        conn,
        ws,
        pid,
        f"credential-recovery:{repo_id}#{number}",
        [
            outbox.Planned(
                kind="escalate",
                dedup=f"{tag}:escalate",
                repo_id=repo_id,
                number=number,
                payload={
                    "entity": "issue",
                    "policy_id": POLICY,
                    "reason": hand_off_reason(number, branch, sha, why),
                },
            ),
            outbox.Planned(
                kind="card",
                dedup=f"{tag}:card-blocked",
                repo_id=repo_id,
                number=number,
                payload={"to": "Blocked", "from": ["Todo", "In Progress"]},
            ),
        ],
    )
    _audit(
        conn,
        ws,
        "credential_recovery_escalated",
        {"project_id": str(pid), "ref": f"{repo}#{number}", "reason": why[:500]},
    )


def _records(conn: Any, project: Any) -> list[tuple[str, dict[str, Any]]]:
    rows = conn.execute(
        "SELECT state_key, evidence FROM retry_state WHERE workspace_id = %s "
        "AND scope = %s AND state_key LIKE 'impl:%%:credential-recovery' "
        "ORDER BY updated_at",
        (project.workspace_id, str(project.id)),
    ).fetchall()
    out = []
    for row in rows:
        k = str(row["state_key"])
        repo = k[len("impl:") : k.rindex("#")]
        out.append((repo, dict(row["evidence"] or {})))
    return out


def _org_healthy(conn: Any, project: Any) -> bool:
    return not any(
        i.get("cause") == incidents.CREDENTIAL_INVALID
        for i in incidents.open_incidents(conn, project.workspace_id, project.id)
    )


def sweep(
    svc: Any, project: Any, build: Any, cards: Mapping[str, Mapping[str, Any]]
) -> tuple[set[str], list[str]]:
    """One pass over the project's pending recoveries. Returns the refs it
    handled (queued, still bound, or handed off — the caller must not pick
    them this sweep) and notes. `build(record) -> JobRecord` builds the
    recovery job (`implement.build_job(..., recover=...)`); it reads GitHub,
    so it runs outside the transaction and a refusal is a note. `cards` is
    the sweep's snapshot by ref: a handed-off record ends when a human has
    moved its card back to Todo, any record when the card is Done."""
    handled: set[str] = set()
    notes: list[str] = []
    db = svc.database()
    ws = project.workspace_id
    runners = RunnerStore(db, ws)
    store = LeaseStore(db, ws)
    with db.transaction() as conn:
        records = _records(conn, project)
        healthy = _org_healthy(conn, project)
    for repo, record in records:
        number = int(record.get("number") or 0)
        ref = f"{repo}#{number}"
        if not number or record.get("repo_id") is None:
            continue
        status = str((cards.get(ref) or {}).get("status") or "")
        # A human's Todo ends a hand-off; a Done card (closed or merged by
        # hand) ends any record — there is nothing left to republish.
        if status == "Done" or (record.get("handed_off") and status == "Todo"):
            with db.transaction() as conn:
                counters.reset(conn, ws, project.id, key(repo, number))
                _audit(
                    conn,
                    ws,
                    "credential_recovery_closed",
                    {"project_id": str(project.id), "ref": ref, "why": status},
                )
            continue
        if record.get("handed_off"):
            handled.add(ref)
            continue
        handled.add(ref)
        if not healthy:
            notes.append(f"{ref}: exact-SHA recovery waits for the credential")
            continue
        job_key = f"implement:{int(record['repo_id'])}#{number}"
        with db.transaction() as conn:
            live = conn.execute(
                "SELECT id, state, packet FROM jobs WHERE workspace_id = %s "
                "AND idempotency_key = %s AND state = ANY(%s) FOR UPDATE",
                (ws, job_key, list(_LIVE)),
            ).fetchone()
            if live is not None:
                notes.extend(_bound(conn, project, runners, repo, record, live))
                continue
            if int(record.get("requeues") or 0) >= MAX_REQUEUES:
                _escalate(
                    conn,
                    project,
                    record,
                    repo,
                    f"{MAX_REQUEUES} recovery jobs ended without a result",
                )
                notes.append(f"{ref}: exact-SHA recovery handed off (requeue cap)")
                continue
            why = servable(_runner(conn, runners, str(record.get("runner_id") or "")))
            if why:
                _escalate(conn, project, record, repo, why)
                notes.append(f"{ref}: exact-SHA recovery handed off ({why})")
                continue
        try:
            job = build(record)
        except Rejected as exc:
            notes.append(f"{ref}: exact-SHA recovery not queued: {exc}")
            continue
        with db.transaction() as conn:
            current = pending(conn, ws, project.id, repo, number)
            if current.get("sha") != record.get("sha"):
                continue  # settled or replaced while the job was built
            created = store.create_job_in(conn, job, replace_terminal=True)
            if created.id != job.id:
                continue  # a live job won the key meanwhile; next sweep binds
            counters.set_evidence(
                conn,
                ws,
                project.id,
                key(repo, number),
                {
                    **current,
                    "unclaimed_sweeps": 0,
                    "requeues": int(current.get("requeues") or 0) + 1,
                },
            )
            _audit(
                conn,
                ws,
                "credential_recovery_queued",
                {
                    "project_id": str(project.id),
                    "job_id": created.id,
                    "ref": ref,
                    "sha": record.get("sha"),
                    "runner_id": record.get("runner_id"),
                },
            )
        notes.append(f"{ref}: exact-SHA recovery queued")
    return handled, notes


def _bound(
    conn: Any,
    project: Any,
    runners: RunnerStore,
    repo: str,
    record: Mapping[str, Any],
    live: Mapping[str, Any],
) -> list[str]:
    """A live job already holds the issue's key. A queued recovery counts one
    more unclaimed sweep; at the cap, or when its runner cannot take it any
    more, it ends `needs_human` and the issue is handed off. Anything else
    (a leased recovery, or an implement some other path started before the
    record existed) is left alone."""
    number = int(record["number"])
    ref = f"{repo}#{number}"
    packet = live["packet"] or {}
    if not isinstance(packet.get("recover"), Mapping) or live["state"] != "queued":
        return []
    why = servable(_runner(conn, runners, str(packet.get("runner_id") or "")))
    sweeps = int(record.get("unclaimed_sweeps") or 0) + 1
    if not why and sweeps < UNCLAIMED_SWEEPS:
        counters.set_evidence(
            conn,
            project.workspace_id,
            project.id,
            key(repo, number),
            {**record, "unclaimed_sweeps": sweeps},
        )
        return []
    why = why or f"the runner holding the checkout did not claim it in {sweeps} sweeps"
    conn.execute(
        "UPDATE jobs SET state = 'needs_human', note = %s, "
        "finished_at = CURRENT_TIMESTAMP, updated_at = CURRENT_TIMESTAMP "
        "WHERE workspace_id = %s AND id = %s AND state = 'queued'",
        (
            f"exact-SHA recovery unclaimed — {why}"[:120],
            project.workspace_id,
            live["id"],
        ),
    )
    _escalate(conn, project, record, repo, why)
    return [f"{ref}: exact-SHA recovery handed off ({why})"]
