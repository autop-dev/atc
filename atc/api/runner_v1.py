"""`/api/runner/v1` — the outbound-only runner protocol (US3, FR-013 … FR-020).

Authentication is a bearer credential (`autop_runner_…`) whose SHA-256 maps to
exactly one (workspace, runner); the runner never names a workspace. The only
other accepted bearer is a one-time enrollment token (`autop_enroll_…`), and
only on `register`, which rotates it into the credential.

Every route answers with typed, deterministic results:
* 401 — unknown, revoked, or wrong-kind credential (no hint which);
* 426 — disjoint protocol ranges, body carries only the plane's range;
* 409 `stale_lease` + reason — the caller does not own the live lease/epoch;
* 409 `sequence_gap` + expected — resend events from that sequence.

No response carries a secret other than the new credential returned once by
enrollment; task packets carry ids, refs and redacted policy only.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import logging
import time
from typing import Any, Literal

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, Field, field_validator
from starlette.concurrency import run_in_threadpool

from atc import actions, routing, verdicts
from atc.auth.sessions import new_token, token_hash
from atc.db import NotFound
from atc.flows import (
    audit,
    authoring,
    ci_rerun,
    comment_interpret,
    comment_recovery,
    implementation_hold,
    outcomes,
    prepare,
    reap,
)
from atc.github import repo_auth
from atc.github.apps import AppNotConfigured
from atc.projectconfig import identity as commit_identity
from atc.protocol import (
    AUTHORING,
    PLANE_TAG,
    PROTOCOL_MAX,
    PROTOCOL_MIN,
    RUNNER_CONTROL,
    RUNNER_TOOLS,
    RUNTIME_AUTH,
    SETUP_TURN,
    negotiate,
)
from atc.redact import redact
from atc.services import Services
from atc.store import (
    IdentityStore,
    circuits,
    incidents,
    runner_control,
    runner_load,
    runners,
)
from atc.store.identity import valid_uuid
from atc.store.leases import LeaseStore
from atc.store.records import Claim, JobRecord
from atc.store.runners import (
    RunnerIdentity,
    RunnerStore,
    authenticate,
    issue_credential,
    lookup_enrollment,
)

router = APIRouter(prefix="/api/runner/v1")
log = logging.getLogger(__name__)

CREDENTIAL_PREFIX = "autop_runner_"
ENROLLMENT_PREFIX = "autop_enroll_"
# How often a waiting claim re-checks the queue. Overridable for tests.
CLAIM_POLL_SECONDS = 1.0
# Job kinds whose per-job Coder token is narrowed to reads (D36). prepare_repo
# only clones, so it needs `contents: read`; it is `mutating=False`, so its
# recovery path (abandon/expire/retry) must never have been able to change
# GitHub, and a read-only token is what makes that true regardless of the
# recovery path taken.
READ_ONLY_KINDS = frozenset({"pr_review", "prepare_repo", "project_audit"})
READ_ONLY_PERMISSIONS = {"contents": "read", "pull_requests": "read", "issues": "read"}


def _svc(request: Request) -> Services:
    return request.app.state.services


def _bearer(request: Request) -> str:
    header = request.headers.get("authorization", "")
    return header[7:].strip() if header.lower().startswith("bearer ") else ""


def _unauthorized() -> HTTPException:
    return HTTPException(401, "invalid runner credential")


def runner_identity(request: Request) -> RunnerIdentity:
    token = _bearer(request)
    if not token.startswith(CREDENTIAL_PREFIX):
        raise _unauthorized()
    identity = authenticate(_svc(request).database(), token_hash(token))
    if identity is None:
        raise _unauthorized()
    return identity


def _shadows(db: Any, identity: RunnerIdentity) -> list[tuple[Any, tuple[str, ...]]]:
    """The source's live shadows and the projects each may serve."""
    with db.transaction() as conn:
        result = []
        for workspace_id, runner_id in RunnerStore.shadows_of(
            conn, identity.workspace_id, identity.runner_id
        ):
            runner = RunnerStore(db, workspace_id).runner_in(conn, runner_id)
            rows = conn.execute(
                """SELECT a.project_id FROM project_runners a JOIN runners s
                         ON s.workspace_id = a.workspace_id
                        AND s.source_workspace_id = a.runner_workspace_id
                        AND s.source_runner_id = a.runner_id
                    WHERE s.workspace_id = %s AND s.id = %s
                    ORDER BY a.project_id""",
                (workspace_id, runner_id),
            ).fetchall()
            result.append((runner, tuple(str(row["project_id"]) for row in rows)))
        return result


def _lease_identity(
    db: Any,
    identity: RunnerIdentity,
    job_id: str,
    attempt_id: str | None,
) -> RunnerIdentity:
    """Resolve a lease/attempt across the source's authorized shadows."""
    if not valid_uuid(job_id) or (
        attempt_id is not None and not valid_uuid(attempt_id)
    ):
        raise NotFound("job does not exist")
    with db.transaction() as conn:
        if attempt_id is None:
            row = conn.execute(
                "SELECT workspace_id, runner_id FROM leases WHERE job_id = %s",
                (job_id,),
            ).fetchone()
        else:
            row = conn.execute(
                "SELECT workspace_id, runner_id FROM attempts "
                "WHERE id = %s AND job_id = %s",
                (attempt_id, job_id),
            ).fetchone()
        allowed = {
            (identity.workspace_id, identity.runner_id),
            *RunnerStore.shadows_of(conn, identity.workspace_id, identity.runner_id),
        }
    if row is None or (str(row["workspace_id"]), str(row["runner_id"])) not in allowed:
        raise NotFound("job does not exist")
    return RunnerIdentity(
        str(row["workspace_id"]), str(row["runner_id"]), identity.drain_requested
    )


def _incompatible() -> JSONResponse:
    return JSONResponse(
        {
            "detail": "incompatible protocol",
            "plane_min": PROTOCOL_MIN,
            "plane_max": PROTOCOL_MAX,
            "plane_tag": PLANE_TAG,
        },
        status_code=426,
    )


# ── enrollment read (protocol 2, D70) ────────────────────────────────────────


@router.get("/enrollment")
def enrollment(request: Request) -> dict[str, Any]:
    """What the console configured for this runner, so `autop runner setup` can
    write `runner.json` without a paste. A *read*: the one-time token stays
    usable for the single `register` that follows, and the body carries nothing
    the tenant cannot already see in the console."""
    svc = _svc(request)
    db = svc.database()
    token = _bearer(request)
    if not token.startswith(ENROLLMENT_PREFIX):
        raise _unauthorized()
    identity = lookup_enrollment(db, token_hash(token))
    if identity is None:
        raise _unauthorized()
    offer = RunnerStore(db, identity.workspace_id).offer(identity.runner_id)
    return {
        "name": offer.name,
        "max_concurrent_jobs": offer.max_concurrent_jobs,
        "policy": {
            "repos": list(offer.repos),
            "runtimes": list(offer.runtimes) if offer.runtimes is not None else None,
        },
        "protocol_min": PROTOCOL_MIN,
        "protocol_max": PROTOCOL_MAX,
    }


# ── register ─────────────────────────────────────────────────────────────────


class RuntimeAuthIn(BaseModel):
    """One runtime's login state from the runner's probe (spec 029). The
    detail has no length limit here: the store redacts it, then cuts it to its
    bound, and never logs it (S1.5)."""

    state: str = Field(max_length=16)
    checked_at: str | None = Field(default=None, max_length=40)
    detail: str = ""


class RegisterBody(BaseModel):
    protocol_min: int
    protocol_max: int
    build_tag: str | None = Field(default=None, max_length=100)
    name: str | None = Field(default=None, max_length=63)
    os: str | None = Field(default=None, max_length=32)
    arch: str | None = Field(default=None, max_length=32)
    labels: list[str] = Field(default_factory=list, max_length=20)
    max_concurrent_jobs: int = Field(default=1, ge=1, le=16)
    repos_ready: list[str] = Field(default_factory=list, max_length=500)
    runtimes_ready: list[str] = Field(default_factory=list, max_length=10)
    tools_ready: list[Any] = Field(default_factory=list)
    tool_checks: dict[str, Any] = Field(default_factory=dict)
    tool_versions: dict[str, Any] = Field(default_factory=dict)
    runtime_auth: dict[str, RuntimeAuthIn] | None = Field(default=None, max_length=10)
    execution: str | None = Field(default=None, pattern="^(container|direct-host)$")
    helper: bool = False


@router.post("/register")
def register(
    body: RegisterBody, request: Request, background: BackgroundTasks
) -> JSONResponse:
    svc = _svc(request)
    db = svc.database()
    protocol = negotiate(body.protocol_min, body.protocol_max)
    token = _bearer(request)
    credential: str | None = None
    if token.startswith(ENROLLMENT_PREFIX):
        identity = lookup_enrollment(db, token_hash(token))
        if identity is None:
            raise _unauthorized()
        if protocol is None:  # checked before consuming: the token stays usable
            return _incompatible()
        credential = CREDENTIAL_PREFIX + new_token()
        if not issue_credential(db, token_hash(token), token_hash(credential)):
            raise _unauthorized()  # lost a race with another use of the token
    elif token.startswith(CREDENTIAL_PREFIX):
        identity = authenticate(db, token_hash(token))
        if identity is None:
            raise _unauthorized()
        if protocol is None:
            return _incompatible()
    else:
        raise _unauthorized()

    capability = RunnerStore(db, identity.workspace_id).register(
        identity.runner_id,
        os=body.os,
        arch=body.arch,
        protocol=protocol,
        build_tag=body.build_tag,
        labels=body.labels,
        max_concurrent_jobs=body.max_concurrent_jobs,
        repos_ready=body.repos_ready,
        runtimes_ready=body.runtimes_ready,
        tools_ready=body.tools_ready if protocol >= RUNNER_TOOLS else (),
        tool_checks=body.tool_checks if protocol >= RUNNER_TOOLS else {},
        tool_versions=body.tool_versions if protocol >= RUNNER_TOOLS else {},
        # Below RUNTIME_AUTH the runner sends no login state: "not reported".
        runtime_auth={k: v.model_dump() for k, v in body.runtime_auth.items()}
        if body.runtime_auth and protocol >= RUNTIME_AUTH
        else None,
        # Below RUNNER_CONTROL the runner reports neither (spec 028 FR-001).
        execution=body.execution if protocol >= RUNNER_CONTROL else None,
        helper=body.helper and protocol >= RUNNER_CONTROL,
    )
    identity_store = IdentityStore(db)
    if credential is not None:
        identity_store.audit(
            "runner_enrolled",
            workspace_id=identity.workspace_id,
            detail={"runner_id": identity.runner_id, "build_tag": body.build_tag},
        )
    if capability.ignored_repos or capability.ignored_runtimes:
        # FR-009: a report outside policy narrows nothing and is audited.
        identity_store.audit(
            "runner_scope_expansion",
            workspace_id=identity.workspace_id,
            detail={
                "runner_id": identity.runner_id,
                "repos": list(capability.ignored_repos),
                "runtimes": list(capability.ignored_runtimes),
            },
        )
    # A registered runner may now be missing clones of repos its policy
    # permits (spec prepare-repo.md §Planning). Planning is deferred so the
    # request's own write and response — here, credential delivery — never
    # depend on it; the next trigger (a registration, a project change, an
    # un-drain) re-plans anything a failed run missed.
    if protocol >= prepare.MIN_PROTOCOL:
        background.add_task(prepare.plan, svc, identity.workspace_id)
        for shadow, _ in _shadows(db, identity):
            background.add_task(prepare.plan, svc, shadow.workspace_id)
    settings = svc.settings
    response: dict[str, Any] = {
        "runner_id": identity.runner_id,
        "protocol": protocol,
        "plane_tag": PLANE_TAG,
        "claim_wait_seconds": settings.runner_claim_wait_seconds,
        "lease_seconds": settings.runner_lease_seconds,
        "heartbeat_seconds": settings.runner_heartbeat_seconds,
        "capabilities": {
            "repos": list(capability.repos),
            "runtimes": list(capability.runtimes),
            "tools": list(capability.tools),
            "tool_checks": dict(capability.tool_checks),
            "tool_versions": dict(capability.tool_versions),
            "max_concurrent_jobs": capability.max_concurrent_jobs,
        },
        "ignored": {
            "repos": list(capability.ignored_repos),
            "runtimes": list(capability.ignored_runtimes),
        },
        "drain_requested": identity.drain_requested,
    }
    if settings.profile == "solo":
        response["profile"] = "solo"
    if credential is not None:
        response["credential"] = credential  # the only time it is ever sent
    return JSONResponse(response, background=background)


# ── claim ────────────────────────────────────────────────────────────────────


class ClaimBody(BaseModel):
    protocol_min: int
    protocol_max: int
    request_id: str | None = Field(default=None, min_length=8, max_length=100)
    wait_seconds: int = Field(default=30, ge=0, le=60)
    build_tag: str | None = Field(default=None, max_length=100)
    # The runner's reserved interactive slot names one or both conversation
    # kinds; any other kind is 422.
    kinds: list[Literal["authoring_turn", "setup_turn"]] | None = Field(
        default=None, min_length=1, max_length=2
    )

    @field_validator("kinds")
    @classmethod
    def kinds_are_unique(cls, kinds: list[str] | None) -> list[str] | None:
        if kinds is not None and len(kinds) != len(set(kinds)):
            raise ValueError("kinds must be unique")
        return kinds


def _packet(
    svc: Services,
    claim_workspace: str,
    claim: Claim,
    job: JobRecord,
    protocol: int,
    runner_runtimes: tuple[str, ...],
) -> dict[str, Any]:
    repo = None
    with svc.database().transaction() as conn:
        # Circuits are read at claim, not at build: the job may have waited in
        # the queue while one opened or closed (the core read them at run time).
        open_now = circuits.open_identities(conn, claim_workspace, job.project_id)
        row = None
        if job.repo_id is not None:
            row = conn.execute(
                "SELECT id, full_name, default_branch FROM github_repos WHERE id = %s",
                (job.repo_id,),
            ).fetchone()
        if row is not None:
            repo = {
                "id": int(row["id"]),
                "full_name": row["full_name"],
                "default_branch": row["default_branch"],
            }
        packet = routing.with_open_circuits(job.packet, open_now, runner_runtimes)
        packet.pop("review_round_exception", None)  # plane-only cap boundary
        if job.kind == reap.KIND and repo is not None:
            # Branches live work still needs, read at claim (spec 306).
            packet = reap.at_claim(
                conn, claim_workspace, job, str(repo["full_name"]), packet
            )
        # The commit identity is read at claim too: the owner may have changed
        # it while the job waited (spec 027). Never logged (FR-020).
        if svc.settings.profile == "solo":
            assert claim.solo_offer is not None
            if claim.solo_offer.git_dir is not None:
                assert repo is not None
                repo["git_dir"] = claim.solo_offer.git_dir
            git_identity = claim.solo_offer.git_identity
        else:
            project = conn.execute(
                "SELECT config FROM projects WHERE workspace_id = %s AND id = %s",
                (claim_workspace, job.project_id),
            ).fetchone()
            coder = svc.settings.apps["coder"]
            git_identity = commit_identity.resolve(
                project["config"] if project else None,
                slug=coder.slug,
                bot_user_id=coder.bot_user_id,
            )
    return {
        "job_id": job.id,
        "attempt_id": claim.attempt_id,
        "epoch": claim.epoch,
        "ordinal": claim.ordinal,
        "protocol": protocol,
        "project_id": job.project_id,
        "kind": job.kind,
        "target": job.target,
        "priority": job.priority,
        "repo": repo,
        "runtime": job.runtime,
        "mutating": job.mutating,
        "packet": packet,
        "git_identity": git_identity,
        "lease_expires_at": claim.expires_at.isoformat(),
        "lease_seconds": svc.settings.runner_lease_seconds,
        "heartbeat_seconds": svc.settings.runner_heartbeat_seconds,
    }


def _offered(
    db: Any, workspace_id: str, runner_id: str, pending: dict[str, Any]
) -> None:
    with db.transaction() as conn:
        runner_control.deliver(conn, workspace_id, runner_id, pending["requested_at"])


@router.post("/claim")
async def claim(
    body: ClaimBody,
    request: Request,
    background: BackgroundTasks,
    identity: RunnerIdentity = Depends(runner_identity),
) -> JSONResponse:
    svc = _svc(request)
    protocol = negotiate(body.protocol_min, body.protocol_max)
    if protocol is None:
        return _incompatible()
    if body.kinds is not None:
        need = SETUP_TURN if "setup_turn" in body.kinds else AUTHORING
        if protocol < need:
            raise HTTPException(422, f"kinds needs protocol {need}")
    if "coder" not in svc.settings.apps:
        # No bot identity to default to (spec 027): refuse before a lease is
        # taken rather than strand a claimed job behind a failed reply.
        raise AppNotConfigured("GitHub App 'coder' is not configured")
    db = svc.database()
    runner_store = RunnerStore(db, identity.workspace_id)
    runner = await run_in_threadpool(runner_store.runner, identity.runner_id)
    if runner.registered_at is None or not runner.capabilities:
        raise HTTPException(409, "register before claiming")
    control = {"control_requested": None} if protocol >= RUNNER_CONTROL else {}
    if runner.drain_requested:
        await run_in_threadpool(runner_store.touch, identity.runner_id)
        return JSONResponse({"job": None, "drain_requested": True} | control)
    pending = runner_control.offer(runner, body.build_tag, protocol)
    if pending is not None:
        # The runner drains for the helper: no lease, the queue left to others.
        await run_in_threadpool(runner_store.touch, identity.runner_id)
        await run_in_threadpool(
            _offered, db, identity.workspace_id, identity.runner_id, pending
        )
        return JSONResponse(
            {"job": None, "drain_requested": False, "control_requested": pending}
        )
    caps = runner.capabilities
    leases = LeaseStore(db, identity.workspace_id)
    wait = min(body.wait_seconds, svc.settings.runner_claim_wait_seconds)
    deadline = time.monotonic() + wait
    while True:
        # Attach/detach is effective on the next poll: never keep a stale
        # project allowlist across a long-poll wait.
        shadows = _shadows(db, identity)
        peer_ids = [shadow.id for shadow, _ in shadows]
        result = await run_in_threadpool(
            leases.claim_next,
            identity.runner_id,
            lease_seconds=svc.settings.runner_lease_seconds,
            repo_ids=caps.get("repo_ids") or [],
            runtimes=caps.get("runtimes") or [],
            online_window=runners.online_window(svc.settings),
            max_concurrent_jobs=int(caps.get("max_concurrent_jobs") or 1),
            protocol=protocol,
            runner_tag=body.build_tag,
            plane_tag=PLANE_TAG,
            request_id=body.request_id,
            on_claim=outcomes.claim_hook,
            kinds=body.kinds,
            peer_runner_ids=peer_ids,
            solo=svc.settings.profile == "solo",
        )
        claim_workspace = identity.workspace_id
        if result is None:
            for shadow, project_ids in shadows:
                result = await run_in_threadpool(
                    LeaseStore(db, shadow.workspace_id).claim_next,
                    shadow.id,
                    lease_seconds=svc.settings.runner_lease_seconds,
                    repo_ids=shadow.capabilities.get("repo_ids") or [],
                    runtimes=caps.get("runtimes") or [],
                    online_window=runners.online_window(svc.settings),
                    max_concurrent_jobs=int(caps.get("max_concurrent_jobs") or 1),
                    protocol=protocol,
                    runner_tag=body.build_tag,
                    plane_tag=PLANE_TAG,
                    request_id=body.request_id,
                    on_claim=outcomes.claim_hook,
                    kinds=body.kinds,
                    peer_runner_ids=[
                        identity.runner_id,
                        *(peer.id for peer, _ in shadows if peer.id != shadow.id),
                    ],
                    project_ids=project_ids,
                    solo=svc.settings.profile == "solo",
                )
                if result is not None:
                    claim_workspace = shadow.workspace_id
                    break
        if result is not None:
            claim_, job = result
            packet = await run_in_threadpool(
                _packet,
                svc,
                claim_workspace,
                claim_,
                job,
                protocol,
                claim_.runner_runtimes,
            )
            # Start-of-run projections (pending status, `eyes`) run after the
            # response; the claim already committed them to the outbox.
            background.add_task(actions.run_due, svc)
            return JSONResponse(
                {"job": packet, "drain_requested": False} | control,
                background=background,
            )
        if time.monotonic() >= deadline or await request.is_disconnected():
            await run_in_threadpool(runner_store.touch, identity.runner_id)
            return JSONResponse({"job": None, "drain_requested": False} | control)
        await asyncio.sleep(
            min(CLAIM_POLL_SECONDS, max(0.0, deadline - time.monotonic()))
        )


# ── control (protocol 20, spec 028) ──────────────────────────────────────────


class ControlReport(BaseModel):
    state: Literal["waiting", "started", "succeeded", "failed"]
    from_version: str | None = Field(default=None, max_length=40)
    to_version: str | None = Field(default=None, max_length=40)
    # Redacted and cut to 500 by the store.
    reason: str | None = Field(default=None, max_length=2000)
    # The request reported on, as `GET /control` and the claim name it; a
    # protocol-20 runner sends none (`runner_control.report` fences that).
    requested_at: str | None = Field(default=None, max_length=64)


def _control_view(record: dict[str, Any] | None) -> dict[str, Any]:
    record = record or {}
    keys = ("state", "action", "mode", "target", "requested_at")
    return {k: record.get(k) for k in keys}


@router.get("/control")
def control_state(
    request: Request, identity: RunnerIdentity = Depends(runner_identity)
) -> dict[str, Any]:
    """The helper's poll: the record and whether it may act now. Never
    touches `last_seen_at`: the helper being alive says nothing of the worker."""
    db = _svc(request).database()
    with db.transaction() as conn:
        # Keep the snapshot used by polled() locked against late claim delivery.
        record = (
            RunnerStore(db, identity.workspace_id)
            .runner_in(conn, identity.runner_id, for_update=True)
            .control
        )
        ready = runner_control.actionable(
            conn, identity.workspace_id, identity.runner_id, record
        )
        # What the helper reports next may now be this request's (FR-018).
        runner_control.polled(
            conn, identity.workspace_id, identity.runner_id, record, ready
        )
    return _control_view(record) | {"actionable": ready}


@router.post("/control")
def control_report(
    body: ControlReport,
    request: Request,
    identity: RunnerIdentity = Depends(runner_identity),
) -> dict[str, Any]:
    db = _svc(request).database()
    with db.transaction() as conn:
        record = runner_control.report(
            conn,
            identity.workspace_id,
            identity.runner_id,
            body.state,
            from_version=body.from_version,
            to_version=body.to_version,
            reason=body.reason,
            requested_at=body.requested_at,
        )
    if record is None:  # no request, or not this one: answer so, write nothing
        return {"state": None}
    if body.state == "waiting":  # the idle worker's report: it is alive
        RunnerStore(db, identity.workspace_id).touch(identity.runner_id)
    return _control_view(record)


# ── load samples (protocol 21, spec 028 US8) ─────────────────────────────────


class LoadBody(BaseModel):
    source: Literal["runner", "host"]
    sample: dict[str, Any]


@router.post("/load", status_code=204)
def load_sample(
    body: LoadBody,
    request: Request,
    identity: RunnerIdentity = Depends(runner_identity),
) -> Response:
    """Store one sample. Never touches `last_seen_at`: the host helper posts
    here too, and its being alive says nothing of the worker."""
    sample = runner_load.validate(body.sample)
    with _svc(request).database().transaction() as conn:
        runner_load.record(
            conn, identity.workspace_id, identity.runner_id, body.source, sample
        )
    return Response(status_code=204)


# ── lease-bound calls ────────────────────────────────────────────────────────


class LeaseRef(BaseModel):
    attempt_id: str = Field(max_length=64)
    epoch: int = Field(ge=1)


class EventIn(BaseModel):
    sequence: int = Field(ge=1)
    kind: str = Field(max_length=20)
    detail: dict[str, Any] = Field(default_factory=dict)
    occurred_at: dt.datetime | None = None


class EventsBody(LeaseRef):
    events: list[EventIn] = Field(max_length=200)


class TerminalBody(LeaseRef):
    outcome: dict[str, Any] = Field(default_factory=dict)
    retryable: bool = False
    effect_free: bool = False


@router.post("/jobs/{job_id}/heartbeat")
def heartbeat(
    job_id: str,
    body: LeaseRef,
    request: Request,
    identity: RunnerIdentity = Depends(runner_identity),
) -> dict[str, Any]:
    svc = _svc(request)
    lease_identity = _lease_identity(svc.database(), identity, job_id, body.attempt_id)
    status = LeaseStore(svc.database(), lease_identity.workspace_id).heartbeat(
        job_id,
        body.attempt_id,
        body.epoch,
        lease_identity.runner_id,
        svc.settings.runner_lease_seconds,
    )
    return {
        "cancel_requested": status.cancel_requested,
        "drain_requested": status.drain_requested,
        "lease_expires_at": status.lease_expires_at.isoformat(),
        "server_time": status.server_time.isoformat(),
    }


@router.post("/jobs/{job_id}/events")
def events(
    job_id: str,
    body: EventsBody,
    request: Request,
    identity: RunnerIdentity = Depends(runner_identity),
) -> dict[str, Any]:
    batch = [
        {
            "sequence": e.sequence,
            "kind": e.kind,
            "detail": redact(e.detail),
            "occurred_at": e.occurred_at,
        }
        for e in body.events
    ]
    svc = _svc(request)
    lease_identity = _lease_identity(svc.database(), identity, job_id, body.attempt_id)
    batch = audit.mask_events(svc, lease_identity.workspace_id, job_id, batch)
    next_sequence = LeaseStore(
        svc.database(), lease_identity.workspace_id
    ).append_events(
        job_id,
        body.attempt_id,
        body.epoch,
        lease_identity.runner_id,
        batch,
        circuit_cooldown_seconds=svc.settings.provider_cooldown_seconds,
    )
    return {"next_sequence": next_sequence}


def _finish(
    request: Request,
    identity: RunnerIdentity,
    job_id: str,
    body: TerminalBody,
    outcome: str,
    background: BackgroundTasks,
) -> dict[str, Any]:
    svc = _svc(request)
    lease_identity = _lease_identity(svc.database(), identity, job_id, body.attempt_id)
    detail = redact(body.outcome)
    detail = audit.mask_report(
        svc, lease_identity.workspace_id, job_id, detail, raw=body.outcome
    )
    # A turn's result keeps its own bounds; above 512 KiB it fails (S3.8),
    # never retried: the same turn would report the same result again.
    outcome, detail = authoring.bound_report(
        svc, lease_identity.workspace_id, job_id, outcome, detail, body.outcome
    )
    retryable = body.retryable and detail.get("oversized") is not True
    detail = implementation_hold.verify_report(
        svc,
        lease_identity.workspace_id,
        lease_identity.runner_id,
        job_id,
        body.attempt_id,
        body.epoch,
        outcome,
        detail,
    )
    # A ci_fix classification learns the PR's live head before it may
    # supersede another head's rerun sequence (control spec 020).
    detail = ci_rerun.verify_report(
        svc,
        lease_identity.workspace_id,
        lease_identity.runner_id,
        job_id,
        body.attempt_id,
        body.epoch,
        outcome,
        detail,
    )
    # A review job's verdict is posted here, under the still-live lease and
    # before the lease is released (D36); other kinds pass through untouched.
    outcome, detail = verdicts.process(
        svc,
        lease_identity.workspace_id,
        lease_identity.runner_id,
        job_id,
        body.attempt_id,
        body.epoch,
        outcome,
        detail,
    )
    leases = LeaseStore(svc.database(), lease_identity.workspace_id)
    with authoring.spec_read(
        svc, lease_identity.workspace_id, job_id, outcome, body.outcome
    ):
        state = leases.finish(
            job_id,
            body.attempt_id,
            body.epoch,
            lease_identity.runner_id,
            outcome=outcome,
            detail=detail,
            retryable=retryable,
            effect_free=body.effect_free,
            settle=outcomes.settle_hook,
        )
    after_settle = getattr(svc.github, "after_settle", None)
    if after_settle is not None:
        try:
            after_settle(svc, leases.get_job(job_id))
        except Exception as exc:  # noqa: BLE001 -- retry observation at the next settle
            log.warning(
                "Post-settle observation failed for job %s: %s",
                job_id,
                type(exc).__name__,
            )
    # The plane actions the report planned run after the response (D44).
    background.add_task(actions.run_due, svc)
    return {"job_state": state}


@router.post("/jobs/{job_id}/complete")
def complete(
    job_id: str,
    body: TerminalBody,
    request: Request,
    background: BackgroundTasks,
    identity: RunnerIdentity = Depends(runner_identity),
) -> dict[str, Any]:
    return _finish(request, identity, job_id, body, "succeeded", background)


@router.post("/jobs/{job_id}/fail")
def fail(
    job_id: str,
    body: TerminalBody,
    request: Request,
    background: BackgroundTasks,
    identity: RunnerIdentity = Depends(runner_identity),
) -> dict[str, Any]:
    return _finish(request, identity, job_id, body, "failed", background)


@router.post("/jobs/{job_id}/abandon")
def abandon(
    job_id: str,
    body: TerminalBody,
    request: Request,
    background: BackgroundTasks,
    identity: RunnerIdentity = Depends(runner_identity),
) -> dict[str, Any]:
    return _finish(request, identity, job_id, body, "abandoned", background)


# ── per-job publishing token (D-A) ───────────────────────────────────────────


class TokenBody(LeaseRef):
    audit_repo: str | None = Field(default=None, min_length=3, max_length=200)
    read_repo: str | None = Field(default=None, min_length=3, max_length=200)


@router.post("/jobs/{job_id}/token")
def publishing_token(
    job_id: str,
    body: TokenBody,
    request: Request,
    identity: RunnerIdentity = Depends(runner_identity),
) -> dict[str, Any]:
    """A fresh Coder-App installation token for exactly the job's repository,
    under the current lease epoch. Called by the runner's git credential helper
    and gh wrapper on demand; the runner never stores it. Each issuance is
    audited; the token itself is never logged, stored, or cached here."""
    svc = _svc(request)
    db = svc.database()
    lease_identity = _lease_identity(db, identity, job_id, body.attempt_id)
    scope = LeaseStore(db, lease_identity.workspace_id).publishing_scope(
        job_id,
        body.attempt_id,
        body.epoch,
        lease_identity.runner_id,
        audit_repo=body.audit_repo,
        read_repo=body.read_repo,
        denied_kinds=frozenset({comment_interpret.KIND}),
    )
    comment_recovery.authorize_job(svc, lease_identity.workspace_id, job_id)
    permissions = (
        READ_ONLY_PERMISSIONS
        if body.read_repo is not None or scope.kind in READ_ONLY_KINDS
        else None
    )
    token = repo_auth.installation_token(
        svc,
        "coder",
        scope.installation_id,
        repository_ids=[scope.repo_id],
        # Review computation only reads the PR (D36): its token cannot push,
        # comment or approve even if the agent tried.
        permissions=permissions,
        fresh=True,
    )
    # A token issued is the credential working again: clear the project's
    # `credential-invalid` incident (the core's successful-preflight clear,
    # f597b8d). Keyed by the project's org, as the incident is.
    with db.transaction() as conn:
        incidents.clear(
            conn,
            lease_identity.workspace_id,
            scope.project_id,
            scope.repo.partition("/")[0],
            incidents.CREDENTIAL_INVALID,
        )
    IdentityStore(db).audit(
        "publishing_token",
        workspace_id=lease_identity.workspace_id,
        detail={
            "runner_id": lease_identity.runner_id,
            "job_id": job_id,
            "attempt_id": body.attempt_id,
            "epoch": body.epoch,
            "repo": scope.repo,
            **(
                {"read_repo": True, "permissions": dict(token.permissions)}
                if body.read_repo is not None
                else {}
            ),
        },
    )
    return {
        "token": token.token,
        "expires_at": dt.datetime.fromtimestamp(token.expires_at, dt.UTC).isoformat(),
        "repo": scope.repo,
        "permissions": dict(token.permissions),
    }
