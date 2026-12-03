"""Project-scoped runner listing and attachment changes."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic import BaseModel, Field, StrictInt

from atc.api.deps import Scope, authenticated, workspace_scope
from atc.db import Conflict, NotFound, Rejected
from atc.store.project_runners import ProjectRunnerStore, Serving

router = APIRouter(prefix="/api/v1", dependencies=[Depends(authenticated)])

_BASE = "/workspaces/{workspace_id}/projects/{project_id}/runners"


class AttachBody(BaseModel):
    workspace_id: str
    runner_id: str


class LimitBody(BaseModel):
    project_max_jobs: StrictInt | None = Field(..., ge=1, le=16)


def _serving(item: Serving) -> dict[str, Any]:
    return {
        "runner_id": item.runner_id,
        "name": item.name,
        "status": item.status,
        "runtimes": list(item.runtimes),
        "tools": list(item.tools),
        "last_seen_at": item.last_seen_at.isoformat() if item.last_seen_at else None,
        "attached": item.attached,
        "mine": item.mine,
        "project_max_jobs": item.project_max_jobs,
        "runner_max_jobs": item.runner_max_jobs,
        "owner": {
            "login": item.owner.login,
            "avatar_url": item.owner.avatar_url,
        },
    }


def _store(scope: Scope) -> ProjectRunnerStore:
    return ProjectRunnerStore(scope.ctx.svc.database(), scope.workspace.id)


def _window(scope: Scope) -> int:
    return 2 * scope.ctx.svc.settings.runner_claim_wait_seconds + 15


def _list(project_id: str, scope: Scope) -> list[Serving]:
    scope.require_project(project_id)
    return _store(scope).serving(
        project_id,
        viewer_tenant_id=scope.ctx.tenant.id,
        online_window=_window(scope),
    )


@router.get(_BASE)
def project_runners(
    project_id: str, scope: Scope = Depends(workspace_scope)
) -> list[dict[str, Any]]:
    return [_serving(item) for item in _list(project_id, scope)]


@router.post(_BASE, status_code=201, responses={200: {"description": "Unchanged"}})
def attach_project_runner(
    project_id: str,
    body: AttachBody,
    response: Response,
    scope: Scope = Depends(workspace_scope),
) -> dict[str, Any]:
    scope.require_project(project_id)
    store = _store(scope)
    try:
        attached = store.attach(
            project_id,
            body.workspace_id,
            body.runner_id,
            actor_tenant_id=scope.ctx.tenant.id,
        )
    except Rejected as exc:
        raise Conflict(str(exc)) from exc
    response.status_code = 201 if attached.created else 200
    item = next(
        (
            item
            for item in store.serving(
                project_id,
                viewer_tenant_id=scope.ctx.tenant.id,
                online_window=_window(scope),
            )
            if item.attached and item.runner_id == body.runner_id
        ),
        None,
    )
    if item is None:
        raise NotFound("project or runner does not exist")
    return _serving(item)


@router.delete(_BASE + "/{runner_id}", status_code=204)
def detach_project_runner(
    project_id: str,
    runner_id: str,
    scope: Scope = Depends(workspace_scope),
) -> Response:
    scope.require_project(project_id)
    _store(scope).detach(
        project_id,
        runner_id,
        actor_tenant_id=scope.ctx.tenant.id,
    )
    return Response(status_code=204)


@router.patch(_BASE + "/{runner_id}")
def set_project_runner_limit(
    project_id: str,
    runner_id: str,
    body: LimitBody,
    scope: Scope = Depends(workspace_scope),
) -> dict[str, Any]:
    scope.require_project(project_id)
    if scope.role != "owner":
        raise HTTPException(403, "workspace Owner role required")
    item = _store(scope).set_limit(
        project_id,
        runner_id,
        body.project_max_jobs,
        actor_tenant_id=scope.ctx.tenant.id,
        online_window=_window(scope),
    )
    return _serving(item)
