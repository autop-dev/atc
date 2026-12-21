"""`/api/v1` console reads and actions added for the web app (phase 5).

* `GET …/jobs/{id}/events?after=O:S` — a page of a job's redacted events after
  a cursor; `GET …/jobs/{id}/events/stream` — the same as Server-Sent Events,
  resumable from `after` or the browser's `Last-Event-ID` (FR-040).
* `POST …/jobs/{id}/rerun` — a terminal job built again through the same
  gated builders the console trigger and intake use.
* `GET …/projects/{id}/board` — the organisation board, read-only.

Same guard as the rest of `/api/v1` (router dependency: session; CSRF and
Origin on mutations), same workspace resolution, so a foreign id is the
standard audited 404 before a stream starts. Open streams revalidate the live
session and workspace access before every data event and idle poll.

The stream is bounded (`STREAM_SECONDS`): the browser's EventSource reconnects
with `Last-Event-ID`, which re-runs the guard, so a revoked session or a
deleted job stops streaming within one window, and a stream never pins a
worker. Event details were redacted when the plane stored them
(`atc.redact`); nothing here renders or interprets them.
"""

from __future__ import annotations

import asyncio
import json
import threading
import time
import uuid
from collections.abc import AsyncIterator
from typing import Any

from fastapi import APIRouter, BackgroundTasks, Depends, Header, Query
from fastapi.responses import StreamingResponse

from atc import actions
from atc.api.deps import (
    Scope,
    authenticated,
    current_workspace_read_access,
    workspace_scope,
)
from atc.api.v1_runners import _job
from atc.db import NotFound, Rejected
from atc.flows import followups
from atc.github import boardview, repo_auth
from atc.github.client import GitHubError
from atc.store.jobs import _TERMINAL_STATES
from atc.store.leases import LeaseStore
from atc.store.records import JobRecord

router = APIRouter(prefix="/api/v1", dependencies=[Depends(authenticated)])

PAGE_LIMIT = 200
STREAM_SECONDS = 55.0
POLL_SECONDS = 1.0
KEEPALIVE_SECONDS = 15.0


# ── event cursor ─────────────────────────────────────────────────────────────


def parse_cursor(value: str | None) -> tuple[int, int]:
    """`"<attempt ordinal>:<sequence>"`; empty means "from the start"."""
    if value is None or value == "":
        return (0, -1)
    try:
        ordinal, sequence = value.split(":", 1)
        parsed = (int(ordinal), int(sequence))
    except ValueError as exc:
        raise Rejected("after must look like <attempt>:<sequence>") from exc
    if parsed[0] < 0 or parsed[1] < -1 or max(parsed) > 2**62:
        raise Rejected("after is out of range")
    return parsed


def _cursor(row: dict[str, Any]) -> str:
    return f"{row['ordinal']}:{row['sequence']}"


def _event(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "cursor": _cursor(row),
        "attempt": row["ordinal"],
        "sequence": row["sequence"],
        "kind": row["kind"],
        "detail": row["detail"],
        "occurred_at": row["occurred_at"].isoformat(),
    }


def _page(store: LeaseStore, job_id: str, after: tuple[int, int]) -> dict[str, Any]:
    # Job state is read *before* the events: if it was terminal then, every
    # event it will ever have is already committed and in this page's range.
    state = store.get_job(job_id).state
    rows = store.events_after(job_id, after, PAGE_LIMIT)
    events = [_event(r) for r in rows]
    next_cursor = events[-1]["cursor"] if events else f"{after[0]}:{after[1]}"
    return {
        "events": events,
        "next": next_cursor,
        "state": state,
        "done": state in _TERMINAL_STATES and len(rows) < PAGE_LIMIT,
    }


@router.get("/workspaces/{workspace_id}/jobs/{job_id}/events")
def job_events(
    job_id: str,
    after: str | None = Query(default=None, max_length=64),
    scope: Scope = Depends(workspace_scope),
) -> dict[str, Any]:
    """One page (≤ 200) of the job's events after `after`; `done` once the
    job is terminal and nothing is left."""
    scope.require_project(scope.jobs.get_job(job_id).project_id)
    return _page(scope.jobs, job_id, parse_cursor(after))


def _sse(event: str, data: dict[str, Any], event_id: str | None = None) -> str:
    # JSON never contains a raw newline, so one `data:` line is always enough.
    head = f"id: {event_id}\n" if event_id is not None else ""
    return f"{head}event: {event}\ndata: {json.dumps(data, separators=(',', ':'))}\n\n"


async def _stream_access_current(scope: Scope, project_id: str) -> bool | None:
    """True/False for current access; None closes on an unavailable store."""
    try:
        access = await asyncio.to_thread(
            current_workspace_read_access, scope.ctx, scope.workspace.id
        )
    except Exception:  # noqa: BLE001 — every authorization read must fail closed
        # Headers may already be sent. Closing without job data is the only
        # fail-closed response available for a storage failure at this point.
        return None
    if access is None:
        return False
    return access.role != "member" or project_id in {
        project.project_id for project in access.projects
    }


@router.get("/workspaces/{workspace_id}/jobs/{job_id}/events/stream")
def job_event_stream(
    job_id: str,
    after: str | None = Query(default=None, max_length=64),
    last_event_id: str | None = Header(default=None, max_length=64),
    scope: Scope = Depends(workspace_scope),
) -> StreamingResponse:
    store = scope.jobs
    cursor = parse_cursor(last_event_id or after)
    job = store.get_job(job_id)  # 404 before the stream starts
    scope.require_project(job.project_id)  # and before response headers

    async def stream() -> AsyncIterator[str]:
        nonlocal cursor
        yield "retry: 2000\n\n"
        started = last_write = time.monotonic()
        while time.monotonic() - started < STREAM_SECONDS:
            access_current = await _stream_access_current(scope, job.project_id)
            if access_current is None:
                return
            if not access_current:
                yield _sse("end", {"state": "access_revoked"})
                return
            try:
                page = await asyncio.to_thread(_page, store, job_id, cursor)
            except NotFound:  # deleted with its project while streaming
                yield _sse("end", {"state": "deleted"})
                return
            for event in page["events"]:
                access_current = await _stream_access_current(scope, job.project_id)
                if access_current is None:
                    return
                if not access_current:
                    yield _sse("end", {"state": "access_revoked"})
                    return
                yield _sse("job-event", event, event["cursor"])
                last_write = time.monotonic()
            cursor = parse_cursor(page["next"])
            if page["done"]:
                access_current = await _stream_access_current(scope, job.project_id)
                if access_current is None:
                    return
                if not access_current:
                    yield _sse("end", {"state": "access_revoked"})
                    return
                yield _sse("end", {"state": page["state"]})
                return
            if page["events"] and len(page["events"]) == PAGE_LIMIT:
                continue  # more backlog: no sleep
            if time.monotonic() - last_write >= KEEPALIVE_SECONDS:
                yield ": keepalive\n\n"
                last_write = time.monotonic()
            await asyncio.sleep(POLL_SECONDS)

    return StreamingResponse(
        stream(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
    )


# ── re-run ───────────────────────────────────────────────────────────────────

# Kinds rebuilt from what the job itself records. Comment-driven kinds
# (address_review, apply_suggestion, address_issue_comment) are re-run from
# GitHub, where the comment that triggers them lives.
RERUNNABLE = frozenset(
    {
        "noop",
        "implement",
        "pr_review",
        "pre_review",
        "ci_fix",
        "conflict_fix",
        "epic_finalize",
        "retro",
        "project_audit",
    }
)


def _number(job: JobRecord) -> int:
    try:
        return int(job.target.rsplit("#", 1)[1])
    except (IndexError, ValueError) as exc:
        raise Rejected("this job has no issue or pull request to re-run") from exc


def _spec(job: JobRecord) -> dict[str, Any]:
    packet = job.packet or {}
    spec: dict[str, Any] = {
        "kind": job.kind,
        "repo_id": job.repo_id,
        "priority": job.priority,
    }
    if job.kind == "retro":
        return spec
    if job.kind == "project_audit":
        return {"kind": "project_audit", "trigger": "manual"}
    spec["number"] = _number(job)
    if job.kind == "implement":
        spec["base"] = packet.get("base")
        spec["epic"] = packet.get("epic")
    elif job.kind == "pre_review" and isinstance(packet.get("issue"), int):
        spec["issue"] = packet["issue"]
    elif job.kind == "epic_finalize" and isinstance(packet.get("branch"), str):
        spec["branch"] = packet["branch"]
        # Spec 012: a release in another repository re-runs as that release.
        if isinstance(packet.get("epic_repo_id"), int):
            spec["epic_repo_id"] = packet["epic_repo_id"]
            spec["releases"] = int(packet.get("releases") or 1)
            spec["release_repos"] = packet.get("release_repos") or []
            spec["release_order"] = packet.get("release_order") or []
    return spec


@router.post("/workspaces/{workspace_id}/jobs/{job_id}/rerun", status_code=201)
def rerun_job(
    job_id: str, background: BackgroundTasks, scope: Scope = Depends(workspace_scope)
) -> dict[str, Any]:
    """Build the job again through the gated builders (labels, holds, caps and
    idempotency apply exactly as for a fresh trigger)."""
    job = scope.jobs.get_job(job_id)
    scope.require_project(job.project_id)
    if job.state not in _TERMINAL_STATES:
        raise Rejected("the job is still running; cancel it first")
    if job.kind == "epic_human_followups":
        raise Rejected("a post-release analysis runs once per release set")
    if job.kind not in RERUNNABLE:
        raise Rejected(f"{job.kind} is re-run from its comment on GitHub")
    project = scope.store.project(job.project_id)
    if project.status != "active":
        raise Rejected("the project is paused")
    svc = scope.ctx.svc
    background.add_task(actions.run_due, svc)
    if job.kind == "noop":
        fresh = JobRecord(
            id=str(uuid.uuid4()),
            idempotency_key=f"noop:rerun:{job.id}:{time.time_ns()}",
            project_id=project.id,
            kind="noop",
            target=job.target,
            priority=job.priority,
            state="queued",
            packet=dict(job.packet or {}),
            repo_id=job.repo_id,
            mutating=False,
        )
        return _job(scope.jobs.create_job(fresh))
    built = followups.build(svc, project, _spec(job))
    return _job(followups.create(svc, project, built))


# ── board ────────────────────────────────────────────────────────────────────

BOARD_TTL_SECONDS = 30.0
_BOARD_CACHE_MAX = 256
_board_cache: dict[tuple[str, str, int], tuple[float, dict[str, Any]]] = {}
_board_lock = threading.Lock()


def _cached_board(key: tuple[str, str, int]) -> dict[str, Any] | None:
    with _board_lock:
        hit = _board_cache.get(key)
        if hit and time.monotonic() - hit[0] < BOARD_TTL_SECONDS:
            return hit[1]
    return None


def _store_board(key: tuple[str, str, int], value: dict[str, Any]) -> None:
    with _board_lock:
        if len(_board_cache) >= _BOARD_CACHE_MAX:
            oldest = min(_board_cache, key=lambda k: _board_cache[k][0])
            _board_cache.pop(oldest, None)
        _board_cache[key] = (time.monotonic(), value)


@router.get("/workspaces/{workspace_id}/projects/{project_id}/board")
def project_board(
    project_id: str, scope: Scope = Depends(workspace_scope)
) -> dict[str, Any]:
    """The project's organisation board (read as Autop ATC), cached for 30 s
    per workspace and project so reloads cannot burn the org's GraphQL
    budget."""
    project = scope.store.project(project_id)
    # Keyed by workspace too: two tenants owning one org share nothing here.
    key = (scope.workspace.id, project.id, project.board_number)
    cached = _cached_board(key)
    if cached is not None:
        return {**cached, "cached": True}
    org = scope.store.org(project.account_id)
    installation = org.installations["atc"]
    if installation is None:
        raise Rejected("install the Autop ATC App on this organisation first")
    svc = scope.ctx.svc
    token = repo_auth.installation_token(svc, "atc", installation.installation_id).token
    try:
        view = boardview.read(
            svc.github,
            token,
            org.login,
            project.board_number,
            web=svc.settings.github_web_url,
        )
    except boardview.BoardViewError as exc:
        raise Rejected(str(exc)) from exc
    except GitHubError as exc:
        if exc.status == 200:  # GraphQL NOT_FOUND / FORBIDDEN
            raise Rejected(
                f"board #{project.board_number} of {org.login} is not visible to "
                "Autop ATC"
            ) from exc
        raise
    value = {"number": project.board_number, "org": org.login, **view}
    _store_board(key, value)
    return {**value, "cached": False}
