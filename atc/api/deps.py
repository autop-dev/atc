"""Request guards shared by every console-facing route.

`authenticated` is attached to the whole `/api/v1` router (and to sign-out) as
a router dependency, so a new route cannot forget it. For unsafe methods it
checks Origin and the CSRF header *before* touching the database: a denied
request makes zero state change, not even a `last_seen_at` bump (SC-005).
"""

from __future__ import annotations

import dataclasses
from typing import Literal

from fastapi import Depends, HTTPException, Request

from atc.api.workspace_permissions import (
    member_route_allowed,
    viewer_dashboard_read_allowed,
)
from atc.auth import sessions
from atc.db import NotFound
from atc.services import Services
from atc.store import WorkspaceStore
from atc.store.leases import LeaseStore
from atc.store.records import (
    PROTECTED_ADMIN_GITHUB_USER_ID as PROTECTED_ADMIN_GITHUB_USER_ID,
)
from atc.store.records import Tenant, Workspace, WorkspaceAccess
from atc.store.workspace_access import WorkspaceAccessStore


@dataclasses.dataclass(frozen=True)
class Ctx:
    svc: Services
    tenant: Tenant
    csrf: str  # derived from the session token; safe to hand to the console
    session_hash: str


def services(request: Request) -> Services:
    return request.app.state.services


def authenticated(request: Request) -> Ctx:
    svc = services(request)
    token = request.cookies.get(sessions.session_cookie_name(svc.settings))
    if request.method not in sessions.SAFE_METHODS:
        if not sessions.origin_trusted(svc.settings, request.headers.get("origin")):
            raise HTTPException(403, "untrusted origin")
        if not token or not sessions.csrf_valid(
            svc.settings, token, request.headers.get("x-csrf-token")
        ):
            raise HTTPException(403, "invalid CSRF token")
    if not token:
        raise HTTPException(401, "not signed in")
    tenant = svc.identity.session_tenant(sessions.token_hash(token))
    if tenant is None:
        raise HTTPException(401, "not signed in")
    request.state.tenant = tenant
    return Ctx(
        svc=svc,
        tenant=tenant,
        csrf=sessions.csrf_token(svc.settings, token),
        session_hash=sessions.token_hash(token),
    )


def is_platform_admin(tenant: Tenant) -> bool:
    return tenant.access_level == "admin"


def platform_admin(ctx: Ctx = Depends(authenticated)) -> Ctx:
    if not is_platform_admin(ctx.tenant):
        raise NotFound("not found")
    return ctx


@dataclasses.dataclass(frozen=True)
class Scope:
    """A request authorized for one workspace and requester-relative role."""

    ctx: Ctx
    workspace: Workspace
    role: Literal["owner", "member", "viewer"]
    owner_login: str = ""
    project_ids: frozenset[str] | None = None
    org_ids: frozenset[int] | None = None

    @property
    def store(self) -> WorkspaceStore:
        return WorkspaceStore(self.ctx.svc.database(), self.workspace.id)

    @property
    def jobs(self) -> LeaseStore:
        return LeaseStore(self.ctx.svc.database(), self.workspace.id)

    def require_project(self, project_id: str) -> None:
        """Refuse a project outside a member's grants as an unknown object."""
        if self.project_ids is not None and project_id not in self.project_ids:
            raise NotFound("project does not exist")


def current_workspace_read_access(
    ctx: Ctx, workspace_id: str
) -> WorkspaceAccess | None:
    """Re-read the live session and its access to one workspace.

    The session hash, not a serialized cookie, is enough for stream-time
    authorization.  Keep the original tenant binding explicit so a future
    session-store change cannot silently switch an open request's identity.
    """
    tenant = ctx.svc.identity.session_tenant(ctx.session_hash)
    if tenant is None or tenant.id != ctx.tenant.id:
        return None
    return WorkspaceAccessStore(ctx.svc.database()).workspace(tenant.id, workspace_id)


def workspace_scope(
    workspace_id: str, request: Request, ctx: Ctx = Depends(authenticated)
) -> Scope:
    access = current_workspace_read_access(ctx, workspace_id)
    if access is None:
        raise NotFound("workspace does not exist")
    request.state.workspace_id = access.workspace.id
    route = request.scope.get("route")
    route_template = getattr(route, "path", None)
    if access.role == "viewer" and not viewer_dashboard_read_allowed(
        request.method, route_template
    ):
        raise HTTPException(403, "workspace Owner role required")
    project_ids = None
    org_ids = None
    if access.role == "member":
        if not member_route_allowed(request.method, route_template):
            raise HTTPException(403, "workspace Owner role required")
        project_ids = frozenset(project.project_id for project in access.projects)
        org_ids = frozenset(project.account_id for project in access.projects)
        project_id = request.path_params.get("project_id")
        if project_id is not None and project_id not in project_ids:
            raise NotFound("project does not exist")
        org_id = request.path_params.get("org_id")
        try:
            org_allowed = org_id is None or int(org_id) in org_ids
        except (TypeError, ValueError):
            org_allowed = False
        if not org_allowed:
            raise NotFound("organisation does not exist")
    return Scope(
        ctx=ctx,
        workspace=access.workspace,
        role=access.role,
        owner_login=access.owner_login,
        project_ids=project_ids,
        org_ids=org_ids,
    )
