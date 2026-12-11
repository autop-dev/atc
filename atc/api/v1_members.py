"""Owner-only project member listing and changes."""

from __future__ import annotations

import re
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic import BaseModel, Field, model_validator

from atc.api.deps import Scope, authenticated, workspace_scope
from atc.db import Conflict, NotFound, Rejected
from atc.store.project_members import CANDIDATE_MISSING, ProjectMemberStore

router = APIRouter(prefix="/api/v1", dependencies=[Depends(authenticated)])


# A GitHub login's shape after trimming: 1-39 letters, digits or hyphens,
# starting and ending alphanumeric. A shape check, not an availability one.
_LOGIN = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,37}[A-Za-z0-9])?")


# Exactly one selector: the legacy candidate id, or any owner's exact login
# of a waitlist-admitted account (spec 076). A comment, not a docstring, so
# the OpenAPI schema stays as the contract states it.
class MemberAdd(BaseModel):
    github_user_id: int | None = Field(default=None, gt=0)
    login: str | None = Field(default=None, min_length=1, max_length=39)

    @model_validator(mode="before")
    @classmethod
    def _trim(cls, data: Any) -> Any:
        if isinstance(data, dict) and isinstance(data.get("login"), str):
            data = {**data, "login": data["login"].strip()}
        return data

    @model_validator(mode="after")
    def _one_selector(self) -> MemberAdd:
        given = self.model_fields_set & {"github_user_id", "login"}
        if len(given) != 1 or getattr(self, next(iter(given))) is None:
            raise ValueError("give exactly one of login or github_user_id")
        if self.login is not None and not _LOGIN.fullmatch(self.login):
            raise ValueError("login is not a GitHub username")
        return self


def _owner_scope(scope: Scope = Depends(workspace_scope)) -> Scope:
    if scope.role != "owner":
        raise HTTPException(403, "workspace Owner role required")
    return scope


def _member(row: dict[str, Any]) -> dict[str, Any]:
    return {
        **row,
        "granted_at": row["granted_at"].isoformat(),
    }


def _candidate(row: dict[str, Any]) -> dict[str, Any]:
    return dict(row)


_BASE = "/workspaces/{workspace_id}/projects/{project_id}/members"


@router.get(_BASE)
def members(
    project_id: str, scope: Scope = Depends(_owner_scope)
) -> dict[str, list[dict[str, Any]]]:
    store = ProjectMemberStore(scope.ctx.svc.database(), scope.workspace.id)
    return {
        "members": [_member(row) for row in store.members(project_id)],
        "candidates": [
            _candidate(row) for row in store.candidates(scope.ctx.tenant.id, project_id)
        ],
    }


@router.post(_BASE, status_code=201, responses={200: {"description": "Unchanged"}})
def add_member(
    project_id: str,
    body: MemberAdd,
    response: Response,
    scope: Scope = Depends(_owner_scope),
) -> dict[str, Any]:
    store = ProjectMemberStore(scope.ctx.svc.database(), scope.workspace.id)
    if body.login is not None:
        try:
            target_tenant_id, changed = store.grant_login(
                project_id, body.login, actor_tenant_id=scope.ctx.tenant.id
            )
        except Rejected as exc:
            raise Conflict(str(exc)) from exc
        return _granted(store, project_id, target_tenant_id, changed, response)
    candidates = store.candidates(scope.ctx.tenant.id, project_id)
    candidate = next(
        (row for row in candidates if row["github_user_id"] == body.github_user_id),
        None,
    )
    target_tenant_id = (
        candidate["tenant_id"]
        if candidate is not None
        else scope.ctx.tenant.id
        if body.github_user_id == scope.ctx.tenant.github_user_id
        else None
    )
    if target_tenant_id is None:
        raise NotFound(CANDIDATE_MISSING)
    try:
        changed = store.grant(
            project_id,
            target_tenant_id,
            actor_tenant_id=scope.ctx.tenant.id,
            require_admission=True,
        )
    except Rejected as exc:
        raise Conflict(str(exc)) from exc
    return _granted(store, project_id, target_tenant_id, changed, response)


def _granted(
    store: ProjectMemberStore,
    project_id: str,
    target_tenant_id: str,
    changed: bool,
    response: Response,
) -> dict[str, Any]:
    response.status_code = 201 if changed else 200
    row = next(
        (
            row
            for row in store.members(project_id)
            if row["tenant_id"] == target_tenant_id
        ),
        None,
    )
    if row is None:
        raise NotFound("project member does not exist")
    return {**_member(row), "unchanged": not changed}


@router.delete(_BASE + "/{tenant_id}", status_code=204)
def remove_member(
    project_id: str,
    tenant_id: str,
    scope: Scope = Depends(_owner_scope),
) -> Response:
    ProjectMemberStore(scope.ctx.svc.database(), scope.workspace.id).revoke(
        project_id,
        tenant_id,
        actor_tenant_id=scope.ctx.tenant.id,
    )
    return Response(status_code=204)
