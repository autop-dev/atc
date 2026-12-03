"""`/api/v1` runners and jobs — the console side of the runner protocol.

Same guard as the rest of `/api/v1` (session; CSRF + Origin on mutations) and
the same workspace resolution, so every id here is workspace-scoped and a
foreign one is the standard audited 404.

The enrollment token is returned exactly once, in the response that creates
it; the plane keeps only its hash. Phase 2's only job kind the console can
create is `noop` ("test this runner"); real work arrives through intake in
phase 4.
"""

from __future__ import annotations

import datetime as dt
import uuid
from typing import Any, Literal

from fastapi import APIRouter, BackgroundTasks, Depends, Query
from fastapi.responses import Response
from pydantic import BaseModel, Field

from atc import actions
from atc.api.deps import Scope, authenticated, workspace_scope
from atc.api.runner_v1 import ENROLLMENT_PREFIX
from atc.auth.sessions import new_token, token_hash
from atc.db import Conflict, Rejected
from atc.flows import audit as audit_flow
from atc.flows import epic as epic_flow
from atc.flows import followups, outcomes, pr_jobs, prepare
from atc.flows import implement as implement_flow
from atc.flows import retro as retro_flow
from atc.flows import review as review_flow
from atc.store import actions as plane_actions
from atc.store import job_attribution, runner_control, runner_load, timing
from atc.store.records import JobRecord
from atc.store.runner_control import parse_version, version_of
from atc.store.runners import ENROLLMENT_TTL_SECONDS, Runner, RunnerStore
from atc.store.service_info import job_spend

router = APIRouter(prefix="/api/v1", dependencies=[Depends(authenticated)])

_NAME = r"^[a-z0-9][a-z0-9-]{0,62}$"


def _status(runner: Runner, online_window: int) -> str:
    if runner.revoked_at is not None:
        return "revoked"
    if runner.registered_at is None:
        return "pending"
    if runner.drain_requested:
        return "draining"
    control = runner.control or {}
    if control.get("state") in runner_control.NON_TERMINAL:
        return "upgrading" if control.get("action") == "upgrade" else "restarting"
    seen = runner.last_seen_at
    if seen and dt.datetime.now(dt.UTC) - seen < dt.timedelta(seconds=online_window):
        return "online"
    return "offline"


def _latest(scope: Scope) -> str | None:
    """The cached latest runner version: one read per request, never a poll."""
    svc = scope.ctx.svc
    with svc.database().transaction() as conn:
        return svc.releases.latest(conn)[0]


def _update_available(build_tag: str | None, latest: str | None) -> bool:
    have, want = parse_version(build_tag), parse_version(latest)
    return have is not None and want is not None and have < want


def _window(scope: Scope) -> int:
    return 2 * scope.ctx.svc.settings.runner_claim_wait_seconds + 15


def _loads(scope: Scope, ids: list[str]) -> tuple[dict, dict[str, int]]:
    """The latest samples and lease counts of these runners: two queries per
    request, never one per runner."""
    with scope.ctx.svc.database().transaction() as conn:
        return (
            runner_load.latest(conn, scope.workspace.id, ids),
            runner_load.active_jobs(conn, scope.workspace.id, ids),
        )


def _runner(
    scope: Scope,
    runner: Runner,
    *,
    latest: str | None,
    load: dict[str, dict | None] | None = None,
    active_jobs: int = 0,
) -> dict[str, Any]:
    caps = runner.capabilities
    attached = runner.source_runner_id is not None
    return {
        "id": runner.id,
        "name": runner.name,
        "status": _status(runner, _window(scope)),
        "policy": runner.policy,
        "max_concurrent_jobs": runner.max_concurrent_jobs,
        "capabilities": {
            "repos": caps.get("repos", []),
            "runtimes": caps.get("runtimes", []),
            "tools": caps.get("tools", []),
            "tool_checks": caps.get("tool_checks", {}),
            "tool_versions": caps.get("tool_versions", {}),
            "max_concurrent_jobs": caps.get("max_concurrent_jobs"),
            "runtime_auth": {} if attached else caps.get("runtime_auth", {}),
        },
        "os": runner.os,
        "arch": runner.arch,
        "protocol": runner.protocol,
        "build_tag": runner.build_tag,
        "version": version_of(runner.build_tag),
        "latest_version": latest,
        "update_available": _update_available(runner.build_tag, latest),
        "labels": list(runner.labels),
        "drain_requested": runner.drain_requested,
        "execution": runner.execution,
        "helper": runner.helper,
        "control": None if attached else runner_control.view(runner.control),
        "load": None if attached else load or dict.fromkeys(runner_load.SOURCES),
        "active_jobs": active_jobs,
        "enrollment_pending": runner.enrollment_pending,
        "registered_at": runner.registered_at.isoformat()
        if runner.registered_at
        else None,
        "last_seen_at": runner.last_seen_at.isoformat()
        if runner.last_seen_at
        else None,
        "attached": {"owner_login": runner.source_owner_login} if attached else None,
    }


def _reject_shadow(runner: Runner) -> None:
    if runner.source_runner_id is not None:
        raise Conflict("attached runner: detach it from its projects instead")


def _incidents(value: Any) -> int:
    try:
        return max(1, int(value))
    except (TypeError, ValueError):
        return 1


def _job(job: JobRecord) -> dict[str, Any]:
    return {
        "id": job.id,
        "project_id": job.project_id,
        "kind": job.kind,
        "target": job.target,
        "priority": job.priority,
        "state": job.state,
        "repo_id": job.repo_id,
        "runtime": job.runtime,
        "mutating": job.mutating,
        "cancel_requested": job.cancel_requested,
        "note": job.note,
        # Identical unchanged-implement incidents coalesced on this row
        # (core 1d78186); 1 for every ordinary job.
        "incident_count": _incidents(job.packet.get("incident_count")),
        # A partial review's bounded coverage record (core 307aa9d); None for
        # every complete review and every other kind.
        "review_coverage": _coverage(job.packet.get("review_coverage")),
        # A worktree reap's revalidated report (spec 306): counts, kept
        # reasons, bounded lists; None for every other kind.
        "worktree_reap": _coverage(job.packet.get("worktree_reap")),
        "created_at": job.created_at.isoformat(),
        "updated_at": job.updated_at.isoformat(),
    }


def _coverage(value: Any) -> dict[str, Any] | None:
    return dict(value) if isinstance(value, dict) else None


def _one(scope: Scope, runner: Runner) -> dict[str, Any]:
    load, jobs = _loads(scope, [runner.id])
    return _runner(
        scope,
        runner,
        latest=_latest(scope),
        load=load[runner.id],
        active_jobs=jobs[runner.id],
    )


def _enrollment(scope: Scope, runner: Runner, token: str) -> dict[str, Any]:
    return {
        **_one(scope, runner),
        "enrollment_token": token,
        "enrollment_expires_in": ENROLLMENT_TTL_SECONDS,
    }


# ── runners ──────────────────────────────────────────────────────────────────


class RunnerCreate(BaseModel):
    name: str = Field(pattern=_NAME)
    repo_ids: list[int] | None = None
    runtimes: list[str] | None = None
    max_concurrent_jobs: int = Field(default=1, ge=1, le=16)


class RunnerUpdate(BaseModel):
    """Only the fields sent change; `repo_ids`/`runtimes` null means "all"."""

    name: str | None = Field(default=None, pattern=_NAME)
    repo_ids: list[int] | None = None
    runtimes: list[str] | None = None
    max_concurrent_jobs: int | None = Field(default=None, ge=1, le=16)


class DrainBody(BaseModel):
    drain: bool = True


class ControlBody(BaseModel):
    action: Literal["upgrade", "restart"]
    mode: Literal["safe", "force"]


@router.post("/workspaces/{workspace_id}/runners", status_code=201)
def create_runner(body: RunnerCreate, scope: Scope = Depends(workspace_scope)) -> dict:
    token = ENROLLMENT_PREFIX + new_token()
    runner = RunnerStore(scope.ctx.svc.database(), scope.workspace.id).create(
        body.name,
        policy={"repo_ids": body.repo_ids, "runtimes": body.runtimes},
        max_concurrent_jobs=body.max_concurrent_jobs,
        enrollment_hash=token_hash(token),
    )
    return _enrollment(scope, runner, token)


@router.get("/workspaces/{workspace_id}/runners")
def list_runners(scope: Scope = Depends(workspace_scope)) -> list[dict[str, Any]]:
    store = RunnerStore(scope.ctx.svc.database(), scope.workspace.id)
    latest, runners = _latest(scope), store.runners()
    load, jobs = _loads(scope, [r.id for r in runners])
    return [
        _runner(scope, r, latest=latest, load=load[r.id], active_jobs=jobs[r.id])
        for r in runners
    ]


@router.get("/workspaces/{workspace_id}/runners/{runner_id}")
def get_runner(runner_id: str, scope: Scope = Depends(workspace_scope)) -> dict:
    store = RunnerStore(scope.ctx.svc.database(), scope.workspace.id)
    return _one(scope, store.runner(runner_id))


@router.get("/workspaces/{workspace_id}/runners/{runner_id}/load")
def runner_load_window(
    runner_id: str,
    hours: int = Query(1, ge=1, le=24),
    scope: Scope = Depends(workspace_scope),
) -> dict[str, Any]:
    """The last `hours` of load samples, oldest first (a foreign id is 404)."""
    db = scope.ctx.svc.database()
    runner = RunnerStore(db, scope.workspace.id).runner(runner_id)
    with db.transaction() as conn:
        samples = runner_load.series(conn, scope.workspace.id, runner.id, hours)
    return {"samples": samples}


@router.patch("/workspaces/{workspace_id}/runners/{runner_id}")
def update_runner(
    runner_id: str,
    body: RunnerUpdate,
    background: BackgroundTasks,
    scope: Scope = Depends(workspace_scope),
) -> dict:
    store = RunnerStore(scope.ctx.svc.database(), scope.workspace.id)
    _reject_shadow(store.runner(runner_id))
    sent = body.model_fields_set
    if "name" in sent and body.name is None:
        raise Rejected("name cannot be empty")
    if "max_concurrent_jobs" in sent and body.max_concurrent_jobs is None:
        raise Rejected("max_concurrent_jobs must be 1-16")
    runner = store.update(
        runner_id,
        name=body.name,
        policy={k: getattr(body, k) for k in ("repo_ids", "runtimes") if k in sent},
        max_concurrent_jobs=body.max_concurrent_jobs,
    )
    # A widened policy may name repos the runner has no clone of; the
    # planner queues them (D74). Deferred like the un-drain path.
    background.add_task(prepare.plan, scope.ctx.svc, scope.workspace.id)
    return _one(scope, runner)


@router.post("/workspaces/{workspace_id}/runners/{runner_id}/enrollment")
def reissue_enrollment(runner_id: str, scope: Scope = Depends(workspace_scope)) -> dict:
    store = RunnerStore(scope.ctx.svc.database(), scope.workspace.id)
    _reject_shadow(store.runner(runner_id))
    token = ENROLLMENT_PREFIX + new_token()
    return _enrollment(
        scope, store.reissue_enrollment(runner_id, token_hash(token)), token
    )


@router.post("/workspaces/{workspace_id}/runners/{runner_id}/drain")
def drain_runner(
    runner_id: str,
    body: DrainBody,
    background: BackgroundTasks,
    scope: Scope = Depends(workspace_scope),
) -> dict:
    store = RunnerStore(scope.ctx.svc.database(), scope.workspace.id)
    _reject_shadow(store.runner(runner_id))
    runner = store.set_drain(runner_id, body.drain)
    if not body.drain:
        # An un-drained runner may now be missing clones queued for it while
        # it was draining (plan() skips a draining runner entirely). Planning
        # is deferred so the request's own write and response never depend
        # on it; the next trigger re-plans anything a failed run missed.
        background.add_task(prepare.plan, scope.ctx.svc, scope.workspace.id)
    return _one(scope, runner)


@router.post("/workspaces/{workspace_id}/runners/{runner_id}/control")
def request_control(
    runner_id: str, body: ControlBody, scope: Scope = Depends(workspace_scope)
) -> dict:
    """Record a safe or force upgrade or restart (spec 028 US4), or refuse it
    with the reason. The row is locked, so a drain or a second request cannot
    slip between the check and the write. A force request leaves in-flight
    leases alone: `expire_leases` fences them after the helper's kill."""
    latest = _latest(scope)
    store = RunnerStore(scope.ctx.svc.database(), scope.workspace.id)
    with scope.ctx.svc.database().transaction() as conn:
        runner = store.runner_in(conn, runner_id, for_update=True)
        _reject_shadow(runner)
        target = runner_control.validate_request(
            runner,
            action=body.action,
            mode=body.mode,
            latest=latest,
            status=_status(runner, _window(scope)),
        )
        runner_control.request(
            conn,
            scope.workspace.id,
            runner.id,
            action=body.action,
            mode=body.mode,
            target=target,
            from_version=version_of(runner.build_tag),
        )
        runner = store.runner_in(conn, runner.id)
    return _one(scope, runner)


@router.delete("/workspaces/{workspace_id}/runners/{runner_id}/control")
def cancel_control(runner_id: str, scope: Scope = Depends(workspace_scope)) -> dict:
    """Cancel a request the helper has not started, or dismiss an outcome."""
    store = RunnerStore(scope.ctx.svc.database(), scope.workspace.id)
    with scope.ctx.svc.database().transaction() as conn:
        _reject_shadow(store.runner_in(conn, runner_id, for_update=True))
        runner_control.cancel_or_clear(conn, scope.workspace.id, runner_id)
        runner = store.runner_in(conn, runner_id)
    return _one(scope, runner)


@router.delete("/workspaces/{workspace_id}/runners/{runner_id}", status_code=204)
def revoke_runner(runner_id: str, scope: Scope = Depends(workspace_scope)) -> Response:
    store = RunnerStore(scope.ctx.svc.database(), scope.workspace.id)
    _reject_shadow(store.runner(runner_id))
    store.revoke(runner_id)
    return Response(status_code=204)


# ── jobs ─────────────────────────────────────────────────────────────────────


_PR_REPAIRS = {
    "ci_fix": pr_jobs.build_ci_fix_job,
    "conflict_fix": pr_jobs.build_conflict_fix_job,
    "address_review": pr_jobs.build_address_review_job,
    "apply_suggestion": pr_jobs.build_apply_suggestion_job,
}


class JobCreate(BaseModel):
    kind: str = Field(
        pattern="^(noop|implement|pr_review|pre_review|ci_fix|conflict_fix|"
        "address_review|apply_suggestion|address_issue_comment|epic_finalize|retro|"
        "project_audit)$"
    )
    repo_id: int | None = None
    issue: int | None = Field(default=None, gt=0)
    pr: int | None = Field(default=None, gt=0)
    forced: bool = False
    note: str = Field(default="", max_length=4000)
    branch: str | None = Field(default=None, max_length=255)
    review_id: int | None = Field(default=None, gt=0)
    comment_id: int | None = Field(default=None, gt=0)
    priority: str = Field(default="P2", pattern="^P[0-3]$")
    duration_seconds: int = Field(default=1, ge=0, le=30)
    fail: bool = False


@router.post("/workspaces/{workspace_id}/projects/{project_id}/jobs", status_code=201)
def create_job(
    project_id: str,
    body: JobCreate,
    background: BackgroundTasks,
    scope: Scope = Depends(workspace_scope),
) -> dict[str, Any]:
    """`noop` tests a runner; `implement` runs the flow on one issue;
    `pr_review` / `pre_review` review one PR (a forced review is the console's
    "@reviewer re-review" and bypasses the label gate and round cap). Real
    intake (webhooks, board sweep) creates these jobs in phase 4; this is the
    console's manual trigger for the same jobs."""
    project = scope.store.project(project_id)
    svc = scope.ctx.svc
    # A gate that stops a job plans its hand-off; run it right away.
    background.add_task(actions.run_due, svc)
    if body.kind in _PR_REPAIRS:
        if body.repo_id is None or body.pr is None:
            raise Rejected(f"{body.kind} needs repo_id and pr")
        if body.kind == "address_review":
            job = pr_jobs.build_address_review_job(
                svc,
                project,
                body.repo_id,
                body.pr,
                review_id=body.review_id,
                comment_id=body.comment_id,
                priority=body.priority,
            )
        elif body.kind == "apply_suggestion":
            if body.comment_id is None:
                raise Rejected("apply_suggestion needs comment_id")
            job = pr_jobs.build_apply_suggestion_job(
                svc,
                project,
                body.repo_id,
                body.pr,
                body.comment_id,
                priority=body.priority,
            )
        else:
            job = _PR_REPAIRS[body.kind](
                svc, project, body.repo_id, body.pr, priority=body.priority
            )
        return _job(followups.create(svc, project, job))
    if body.kind == "address_issue_comment":
        if body.repo_id is None or body.issue is None or body.comment_id is None:
            raise Rejected("address_issue_comment needs repo_id, issue and comment_id")
        job = pr_jobs.build_issue_comment_job(
            svc,
            project,
            body.repo_id,
            body.issue,
            body.comment_id,
            priority=body.priority,
        )
        return _job(followups.create(svc, project, job))
    if body.kind == "epic_finalize":
        if body.repo_id is None or body.issue is None:
            raise Rejected("epic_finalize needs repo_id and issue")
        job = epic_flow.build_epic_finalize_job(
            svc,
            project,
            body.repo_id,
            body.issue,
            branch=body.branch,
            priority=body.priority,
        )
        return _job(followups.create(svc, project, job))
    if body.kind == "retro":
        # One retrospective per project per day (the core's "already
        # completed today"): the dated key returns the day's job.
        job = retro_flow.build_retro_job(svc, project)
        return _job(followups.create(svc, project, job))
    if body.kind == "project_audit":
        # Spec 035 S2.3: refused, naming the reason, while one is live, for a
        # paused project and when no runner holds every clone.
        job = audit_flow.build_job(svc, project, trigger="manual")
        return _job(followups.create(svc, project, job))
    if body.kind in {"pr_review", "pre_review"}:
        if body.repo_id is None or body.pr is None:
            raise Rejected(f"{body.kind} needs repo_id and pr")
        if body.kind == "pr_review":
            job = review_flow.build_pr_review_job(
                scope.ctx.svc,
                project,
                body.repo_id,
                body.pr,
                forced=body.forced,
                operator_note=body.note,
                priority=body.priority,
            )
        else:
            job = review_flow.build_pre_review_job(
                scope.ctx.svc,
                project,
                body.repo_id,
                body.pr,
                issue=body.issue,
                priority=body.priority,
            )
        return _job(followups.create(svc, project, job))
    if body.kind == "implement":
        if body.repo_id is None or body.issue is None:
            raise Rejected("implement needs repo_id and issue")
        if project.status != "active":
            raise Rejected("the project is paused")
        job = implement_flow.build_job(
            scope.ctx.svc, project, body.repo_id, body.issue, body.priority
        )
        return _job(followups.create(svc, project, job))
    if body.repo_id is not None and body.repo_id not in {
        *project.repo_ids,
        project.control_repo_id,
    }:
        raise Rejected("repo_id must be one of the project's repositories")
    marker = str(uuid.uuid4())
    job = scope.jobs.create_job(
        JobRecord(
            id=str(uuid.uuid4()),
            idempotency_key=f"noop:{marker}",
            project_id=project.id,
            kind="noop",
            target=f"noop:{marker[:8]}",
            priority="P3",
            state="queued",
            packet={"duration_seconds": body.duration_seconds, "fail": body.fail},
            repo_id=body.repo_id,
            mutating=False,
        )
    )
    return _job(job)


@router.get("/workspaces/{workspace_id}/jobs")
def list_jobs(
    project_id: str | None = None,
    state: list[str] = Query(default=[], max_length=12),
    kind: str | None = Query(default=None, max_length=40),
    exclude_kind: list[str] = Query(default=[], max_length=12),
    limit: int = Query(default=100, ge=1, le=500),
    scope: Scope = Depends(workspace_scope),
) -> list[dict[str, Any]]:
    """Newest first; filter by project, one or more states, and kind, and
    leave out any `exclude_kind`."""
    if project_id is not None:
        scope.require_project(project_id)
        scope.store.project(project_id)  # 404 for a foreign or unknown id
    jobs = scope.jobs.jobs(
        project_id,
        limit,
        project_ids=scope.project_ids,
        states=state,
        kind=kind,
        exclude_kinds=exclude_kind,
    )
    # Current or latest runner of every row in one read (spec 024 US1).
    runners = job_attribution.runners(
        scope.ctx.svc.database(), scope.workspace.id, [j.id for j in jobs]
    )
    return [{**_job(j), "runner": runners[j.id]} for j in jobs]


def _now() -> dt.datetime:
    return dt.datetime.now(dt.UTC)


@router.get("/workspaces/{workspace_id}/jobs/{job_id}")
def get_job(job_id: str, scope: Scope = Depends(workspace_scope)) -> dict[str, Any]:
    store = scope.jobs
    job = store.get_job(job_id)
    scope.require_project(job.project_id)
    rows = store.attempt_records_for_job(job_id)
    lease = store.lease_record(job_id)
    # One plane clock value for every duration in this response (spec 004).
    now = _now()
    attempts = []
    for attempt in rows:
        events = store.events_for_attempt(str(attempt["id"]))
        attempts.append(
            {
                **timing.attempt_timing(attempt, lease, now),
                "id": str(attempt["id"]),
                "ordinal": attempt["ordinal"],
                "runner_id": attempt["runner_id"],
                "state": attempt["state"],
                "protocol": attempt["protocol"],
                "runner_tag": attempt["runner_tag"],
                "outcome": attempt["outcome"],
                "service_info": attempt["service_info"],
                "events": [
                    {
                        "sequence": e.sequence,
                        "kind": e.kind,
                        "detail": e.detail,
                        "occurred_at": e.occurred_at.isoformat(),
                    }
                    for e in events[-500:]
                ],
            }
        )
    plane = [
        {
            "id": a["id"],
            "kind": a["kind"],
            "number": a["number"],
            "state": a["state"],
            "attempts": a["attempts"],
            "last_error": a["last_error"],
            "created_at": a["created_at"].isoformat(),
            "updated_at": a["updated_at"].isoformat(),
        }
        for a in plane_actions.for_job(
            scope.ctx.svc.database(), scope.workspace.id, job_id
        )
    ]
    job_timing = timing.job_timing(job, rows, lease, now)
    return {
        **_job(job),
        "timing": job_timing,
        "spend": job_spend(rows, job_timing["running"]),
        "attempts": attempts,
        "actions": plane,
    }


@router.get("/workspaces/{workspace_id}/escalations")
def list_escalations(
    project_id: str | None = None, scope: Scope = Depends(workspace_scope)
) -> list[dict[str, Any]]:
    """Open needs-human hand-offs (the core's policy ids), newest first."""
    if project_id is not None:
        scope.require_project(project_id)
        scope.store.project(project_id)  # 404 for a foreign or unknown id
    project_ids = None if scope.project_ids is None else list(scope.project_ids)
    with scope.ctx.svc.database().transaction() as conn:
        rows = conn.execute(
            "SELECT scope, reason, status, evidence, project_id, created_at "
            "FROM escalations WHERE workspace_id = %s "
            "AND (%s::uuid IS NULL OR project_id = %s::uuid) "
            "AND (%s::uuid[] IS NULL OR project_id = ANY(%s::uuid[])) "
            "ORDER BY created_at DESC LIMIT 200",
            (
                scope.workspace.id,
                project_id,
                project_id,
                project_ids,
                project_ids,
            ),
        ).fetchall()
    return [
        {
            "target": r["scope"],
            "policy_id": r["reason"],
            "status": r["status"],
            "reason": ev.get("reason", ""),
            "project_id": str(r["project_id"]) if r["project_id"] else None,
            # A runner login escalation (spec 029) names its runner and runtime.
            "runner_name": ev.get("runner_name"),
            "runtime": ev.get("runtime"),
            "created_at": r["created_at"].isoformat(),
        }
        for r in rows
        for ev in [r["evidence"] or {}]
    ]


@router.post("/workspaces/{workspace_id}/jobs/{job_id}/cancel")
def cancel_job(job_id: str, scope: Scope = Depends(workspace_scope)) -> dict[str, Any]:
    scope.require_project(scope.jobs.get_job(job_id).project_id)
    return _job(scope.jobs.request_cancel(job_id, on_cancel=outcomes.cancel_hook))
