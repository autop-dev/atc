"""`/api/v1` — the console's REST API: tenant, workspace, org, repo, project.

Every route sits behind `authenticated` (router dependency) and every
workspace-nested route resolves its workspace through `workspace_scope`, which
answers 404 for a workspace the tenant cannot access and centrally restricts
Viewers to dashboard reads. Nested ids are looked up through the resulting
`WorkspaceStore`, so a foreign project/org id is a `NotFound` too; the app's
exception handler turns that into the same 404 and audit-logs the probe.

Repos are read-only here: they enter only through App installations (FR-003)
and join a project through the project's `repo_ids`.
"""

from __future__ import annotations

import logging
from typing import Any

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query
from fastapi.responses import Response
from pydantic import BaseModel, Field

from atc import projectconfig, routing, scheduler
from atc.api.deps import Ctx, Scope, authenticated, is_platform_admin, workspace_scope
from atc.auth.sessions import delete_cookie_kwargs, session_cookie_name
from atc.db import Rejected
from atc.flows import audit, pending_queue, prepare
from atc.github import queries, repos
from atc.github.client import GitHubError
from atc.projectconfig.resolve import DISPATCHED_FLOWS
from atc.projectconfig.starter import new_config, with_default_cadence
from atc.store import circuits, pr_snapshots, runners, sweeps
from atc.store.records import (
    APPS,
    Installation,
    Org,
    Project,
    Repo,
    Workspace,
    WorkspaceAccess,
)
from atc.store.workspace_access import WorkspaceAccessStore
from atc.tenancy import (
    live_org_installations,
    record_role,
    refresh_linked_org,
    sync_org_installations,
    verified_role,
)

router = APIRouter(prefix="/api/v1", dependencies=[Depends(authenticated)])
log = logging.getLogger(__name__)

# Project config (FR-006) is versioned JSONB validated by `atc.projectconfig`
# (projects.json schema v2, D43): bounded, no credential-shaped keys, and no
# value the core would have ignored with a warning.


# ── serialisers ──────────────────────────────────────────────────────────────


def _workspace(ws: Workspace, role: str) -> dict[str, Any]:
    return {
        "id": ws.id,
        "name": ws.name,
        "is_default": ws.is_default,
        "role": role,
    }


def _workspace_access(access: WorkspaceAccess) -> dict[str, Any]:
    return _workspace(access.workspace, access.role)


def _installation(inst: Installation | None) -> dict[str, Any] | None:
    if inst is None:
        return None
    return {
        "installation_id": inst.installation_id,
        "status": inst.status,
        "status_reason": inst.status_reason,
        "repository_selection": inst.repository_selection,
    }


def _org(ctx: Ctx, org: Org) -> dict[str, Any]:
    slugs = {name: s.slug for name, s in ctx.svc.settings.apps.items()}
    web = ctx.svc.settings.github_web_url
    atc = org.installations["atc"]
    return {
        "id": org.account_id,
        "login": org.login,
        "role": org.role,
        "verified_at": org.verified_at.isoformat(),
        "installations": {app: _installation(org.installations[app]) for app in APPS},
        "install_urls": {
            app: f"{web}/apps/{slug}/installations/new/permissions?target_id="
            f"{org.account_id}"
            for app, slug in slugs.items()
        },
        # The stored permissions alone decide it; they are never serialised.
        "can_create_control_repo": atc is not None
        and atc.status == "active"
        and atc.permissions.get("administration") == "write",
    }


def _repo(repo: Repo) -> dict[str, Any]:
    return {
        "id": repo.id,
        "full_name": repo.full_name,
        "private": repo.private,
        "archived": repo.archived,
        "coverage": repo.coverage,
        "covered": repo.covered,
    }


def _project(p: Project) -> dict[str, Any]:
    cfg = projectconfig.for_project(p)
    return {
        "id": p.id,
        "name": p.name,
        "slug": p.slug,
        "org": {"id": p.account_id, "login": p.org_login},
        "status": p.status,
        "paused_reason": p.paused_reason,
        "board": {"number": p.board_number, "node_id": p.board_node_id},
        "control_repo_id": p.control_repo_id,
        "repo_ids": list(p.repo_ids),
        "config": p.config,
        "config_version": p.config_version,
        "scheduler": {
            "poll_minutes": cfg.poll_minutes,
            "max_agents": cfg.max_agents,
        },
        "limits": dict(cfg.limits),
        "feedback": projectconfig.schema.deep_copy(cfg.review_feedback),
        "created_at": p.created_at.isoformat(),
        "updated_at": p.updated_at.isoformat(),
    }


# ── tenant ───────────────────────────────────────────────────────────────────


@router.get("/me")
def me(ctx: Ctx = Depends(authenticated)) -> dict[str, Any]:
    t = ctx.tenant
    workspaces = WorkspaceAccessStore(ctx.svc.database()).workspaces(t.id)
    return {
        "tenant": {
            "id": t.id,
            "login": t.login,
            "name": t.name,
            "avatar_url": t.avatar_url,
        },
        "workspaces": [_workspace_access(access) for access in workspaces],
        "platform_admin": is_platform_admin(t),
        "csrf_token": ctx.csrf,
    }


class DeleteTenant(BaseModel):
    confirm_login: str


@router.delete("/me", status_code=204)
def delete_me(body: DeleteTenant, ctx: Ctx = Depends(authenticated)) -> Response:
    """Delete the tenant and everything under it (workspaces, projects, jobs).
    GitHub installations are untouched; the tenant uninstalls those on GitHub."""
    if body.confirm_login != ctx.tenant.login:
        raise Rejected("confirm_login must equal your GitHub login")
    ctx.svc.identity.delete_tenant(ctx.tenant.id)
    return Response(status_code=204)


@router.post("/session/logout", status_code=204)
def logout(ctx: Ctx = Depends(authenticated)) -> Response:
    ctx.svc.identity.revoke_session(ctx.session_hash)
    response = Response(status_code=204)
    kwargs = delete_cookie_kwargs(ctx.svc.settings)
    response.delete_cookie(session_cookie_name(ctx.svc.settings), **kwargs)
    return response


# ── workspaces ───────────────────────────────────────────────────────────────


@router.get("/workspaces")
def list_workspaces(ctx: Ctx = Depends(authenticated)) -> list[dict[str, Any]]:
    accesses = WorkspaceAccessStore(ctx.svc.database()).workspaces(ctx.tenant.id)
    return [_workspace_access(access) for access in accesses]


@router.get("/workspaces/{workspace_id}")
def get_workspace(scope: Scope = Depends(workspace_scope)) -> dict[str, Any]:
    return _workspace(scope.workspace, scope.role)


class WorkspacePatch(BaseModel):
    name: str = Field(min_length=1, max_length=100)


@router.patch("/workspaces/{workspace_id}")
def patch_workspace(
    body: WorkspacePatch, scope: Scope = Depends(workspace_scope)
) -> dict[str, Any]:
    return _workspace(scope.store.rename(body.name), scope.role)


# ── organisations and repos ──────────────────────────────────────────────────


@router.get("/workspaces/{workspace_id}/orgs")
def list_orgs(scope: Scope = Depends(workspace_scope)) -> list[dict[str, Any]]:
    return [_org(scope.ctx, o) for o in scope.store.orgs()]


@router.get("/workspaces/{workspace_id}/org-candidates")
def org_candidates(scope: Scope = Depends(workspace_scope)) -> list[dict[str, Any]]:
    """Show the organisations GitHub confirmed this user owns at sign-in."""
    ctx = scope.ctx
    linked = {org.account_id for org in scope.store.orgs()}
    candidates = ctx.svc.identity.session_org_candidates(
        ctx.session_hash, ctx.tenant.id
    )
    return [
        {
            "id": candidate["id"],
            "login": candidate["login"],
            "role": "admin",
            "linked": candidate["id"] in linked,
        }
        for candidate in candidates
    ]


@router.get("/workspaces/{workspace_id}/org-candidates/{org_id}/installations")
def candidate_installations(
    org_id: int, scope: Scope = Depends(workspace_scope)
) -> dict[str, dict[str, Any] | None]:
    """Check all three grants directly with GitHub, even before webhooks arrive."""
    ctx = scope.ctx
    candidates = ctx.svc.identity.session_org_candidates(
        ctx.session_hash, ctx.tenant.id
    )
    account = next((item for item in candidates if item["id"] == org_id), None)
    if account is None:
        raise HTTPException(404, "organisation is not available to this session")
    records = live_org_installations(ctx.svc, org_id, account["login"])
    return {
        app: {
            "installation_id": int(record["id"]),
            "status": "suspended" if record.get("suspended_at") else "active",
            "status_reason": "suspended by GitHub"
            if record.get("suspended_at")
            else None,
            "repository_selection": record.get("repository_selection"),
        }
        if record is not None
        else None
        for app, record in records.items()
    }


@router.post("/workspaces/{workspace_id}/orgs/{org_id}/link", status_code=201)
def link_org(org_id: int, scope: Scope = Depends(workspace_scope)) -> dict[str, Any]:
    """A deliberate console choice, followed by a live GitHub owner check."""
    ctx = scope.ctx
    candidates = ctx.svc.identity.session_org_candidates(
        ctx.session_hash, ctx.tenant.id
    )
    account = next((item for item in candidates if item["id"] == org_id), None)
    if account is None:
        raise HTTPException(404, "organisation is not available to this session")
    records = live_org_installations(ctx.svc, org_id, account["login"])
    if any(record is None or record.get("suspended_at") for record in records.values()):
        raise Rejected(
            "install and activate all three Autop Apps before adding this organisation"
        )
    role = queries.org_role(
        ctx.svc.apps,
        ctx.svc.github,
        int(records["atc"]["id"]),
        account["login"],
        ctx.tenant.login,
    )
    if role != "admin":
        raise Rejected(f"you must be an owner of {account['login']}")
    sync_org_installations(ctx.svc, org_id, records)
    org = scope.store.link_org(org_id, role)
    ctx.svc.identity.audit(
        "link_org",
        tenant_id=ctx.tenant.id,
        workspace_id=scope.workspace.id,
        detail={"org_id": org_id},
    )
    return _org(ctx, org)


@router.get("/workspaces/{workspace_id}/orgs/{org_id}")
def get_org(org_id: int, scope: Scope = Depends(workspace_scope)) -> dict[str, Any]:
    return _org(scope.ctx, scope.store.org(org_id))


@router.post("/workspaces/{workspace_id}/orgs/{org_id}/verify")
def verify_org(org_id: int, scope: Scope = Depends(workspace_scope)) -> dict[str, Any]:
    """Re-check ownership now; a lost ownership pauses the org's projects."""
    refresh_linked_org(scope.ctx.svc, scope.store, org_id, scope.ctx.tenant.login)
    return _org(scope.ctx, scope.store.org(org_id))


@router.delete("/workspaces/{workspace_id}/orgs/{org_id}", status_code=204)
def unlink_org(org_id: int, scope: Scope = Depends(workspace_scope)) -> Response:
    scope.store.unlink_org(org_id)
    return Response(status_code=204)


@router.get("/workspaces/{workspace_id}/orgs/{org_id}/repos")
def list_repos(
    org_id: int, scope: Scope = Depends(workspace_scope)
) -> list[dict[str, Any]]:
    return [_repo(r) for r in scope.store.org_repos(org_id)]


# Re-reads of the installation's repository list after a creation, each
# superseded only by an installation change committed while it was read.
COVERAGE_REREADS = 3


class ControlRepoCreate(BaseModel):
    slug: str = Field(min_length=1, max_length=63, pattern=r"^[a-z0-9][a-z0-9-]{0,62}$")


@router.post("/workspaces/{workspace_id}/orgs/{org_id}/control-repo", status_code=201)
def create_control_repo(
    org_id: int, body: ControlRepoCreate, scope: Scope = Depends(workspace_scope)
) -> dict[str, Any]:
    """Create `<slug>-autopilot` on the org as Autop ATC, record it and the
    installation's re-read repository list, and answer with its coverage."""
    svc, tenant = scope.ctx.svc, scope.ctx.tenant
    org = scope.store.org(org_id)
    role = verified_role(svc, org_id, org.login, tenant.login)
    scope.store.set_org_role(org_id, role)
    if role != "admin":
        raise Rejected(f"you must be an owner of {org.login}")
    inst = org.installations["atc"]
    if inst is None or inst.status != "active":
        raise Rejected("install the Autop ATC App on this organisation first")
    if inst.permissions.get("administration") != "write":
        raise Rejected(f"accept Autop ATC's updated permissions on {org.login} first")
    name = f"{body.slug}-autopilot"
    created = repos.create_org_repo(
        svc.apps, svc.github, inst.installation_id, org.login, name
    )
    # The repository exists on GitHub now: record it first, so a failed
    # re-read below cannot leave it unrecorded (a retry would only conflict).
    seen = scope.store.record_created_repo(org_id, created, inst.installation_id)
    log.info("control repository created: %s/%s", org.login, name)
    # The repository and its audit stay recorded either way; an unconfirmed
    # coverage is said, never answered as current (FR-011).
    unconfirmed = (
        f"{org.login}/{name} was created, but GitHub did not confirm its "
        "coverage; refresh the organisation's repositories"
    )
    # A newer installation change wins over an older list, so a superseded
    # re-read is read again against the newer version (FR-011), boundedly.
    for _ in range(COVERAGE_REREADS):
        try:
            synced = queries.installation_repositories(
                svc.apps, svc.github, "atc", inst.installation_id
            )
        except GitHubError as exc:
            log.warning("coverage re-read failed: %s", exc)
            raise HTTPException(502, unconfirmed) from None
        changes = scope.store.sync_installation_repos(
            org_id, inst.installation_id, synced, seen
        )
        if changes is not None:
            break
        seen = scope.store.installation_version(org_id, inst.installation_id)
    else:
        log.warning("coverage re-read superseded by newer installation changes")
        raise HTTPException(503, unconfirmed)
    # A re-read that completed a project's control coverage resumed it, as
    # the lost delivery would have; its repos are prepared now.
    prepare.plan_resumed(svc, changes)
    return _repo(scope.store.org_repo(org_id, int(created["id"])))


# ── projects ─────────────────────────────────────────────────────────────────


class ProjectCreate(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    slug: str = Field(min_length=1, max_length=63)
    org_id: int
    board_number: int = Field(gt=0)
    control_repo_id: int
    repo_ids: list[int] = Field(min_length=1, max_length=200)
    config: dict[str, Any] = Field(default_factory=dict)


class ProjectPatch(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=100)
    board_number: int | None = Field(default=None, gt=0)
    control_repo_id: int | None = None
    repo_ids: list[int] | None = Field(default=None, min_length=1, max_length=200)
    config: dict[str, Any] | None = None
    status: str | None = Field(default=None, pattern="^(active|paused)$")
    paused_reason: str | None = Field(default=None, max_length=200)


def _owner_installation(scope: Scope, org_id: int) -> tuple[Org, Installation]:
    """Live check that the workspace owner still owns org `org_id`, and its
    ATC installation (D-B). Members act with that owner's project authority."""
    svc = scope.ctx.svc
    org = scope.store.org(org_id)
    role = verified_role(svc, org_id, org.login, scope.owner_login)
    record_role(svc, scope.store, org_id, role)
    if role != "admin":
        raise Rejected(f"you must be an owner of {org.login}")
    installation = org.installations["atc"]
    if installation is None:  # verified_role just required it; defensive
        raise Rejected("install the Autop ATC App on this organisation first")
    return org, installation


def _owned_board(scope: Scope, org_id: int, number: int) -> str:
    """Live checks before a project binds to an org: the tenant still owns it,
    and board `number` is that organisation's own open board (D-B)."""
    svc = scope.ctx.svc
    org, installation = _owner_installation(scope, org_id)
    board = queries.org_board(
        svc.apps, svc.github, installation.installation_id, org.login, number
    )
    if board is None:
        raise Rejected(
            f"board #{number} is not a Projects board of {org.login} that Autop "
            "ATC can access"
        )
    if board.get("closed"):
        raise Rejected(f"board #{number} of {org.login} is closed")
    return board["id"]


def _project_repo_names(
    scope: Scope,
    org_id: int,
    repo_ids: list[int] | tuple[int, ...],
    control_repo_id: int,
) -> set[str]:
    wanted = {int(repo_id) for repo_id in repo_ids} | {int(control_repo_id)}
    return {
        repo.full_name for repo in scope.store.org_repos(org_id) if repo.id in wanted
    }


@router.get("/workspaces/{workspace_id}/projects")
def list_projects(scope: Scope = Depends(workspace_scope)) -> list[dict[str, Any]]:
    return [
        _project(project)
        for project in scope.store.projects()
        if scope.project_ids is None or project.id in scope.project_ids
    ]


@router.post("/workspaces/{workspace_id}/projects", status_code=201)
def create_project(
    body: ProjectCreate,
    background: BackgroundTasks,
    scope: Scope = Depends(workspace_scope),
) -> dict[str, Any]:
    org = scope.store.org(body.org_id)
    config = (
        with_default_cadence(body.config)
        if body.config
        else new_config(scope.ctx.svc.settings.apps["coder"])
    )
    projectconfig.validate(
        config,
        org_login=org.login,
        repos=_project_repo_names(
            scope, body.org_id, body.repo_ids, body.control_repo_id
        ),
    )
    board_node_id = _owned_board(scope, body.org_id, body.board_number)
    project = scope.store.create_project(
        name=body.name,
        slug=body.slug,
        account_id=body.org_id,
        board_number=body.board_number,
        board_node_id=board_node_id,
        control_repo_id=body.control_repo_id,
        repo_ids=body.repo_ids,
        config=config,
    )
    # Planning is deferred so the request's own write and response never
    # depend on it; the next trigger re-plans anything a failed run missed.
    background.add_task(prepare.plan, scope.ctx.svc, scope.workspace.id)
    background.add_task(audit.plan, scope.ctx.svc, scope.workspace.id)
    return _project(project)


@router.get("/workspaces/{workspace_id}/projects/{project_id}")
def get_project(
    project_id: str, scope: Scope = Depends(workspace_scope)
) -> dict[str, Any]:
    return _project(scope.store.project(project_id))


@router.patch("/workspaces/{workspace_id}/projects/{project_id}")
def patch_project(
    project_id: str,
    body: ProjectPatch,
    background: BackgroundTasks,
    scope: Scope = Depends(workspace_scope),
) -> dict[str, Any]:
    changes = body.model_dump(exclude_unset=True)
    if scope.role == "member" and "board_number" in changes:
        raise HTTPException(403, "workspace Owner role required")
    if any(v is None for k, v in changes.items() if k != "paused_reason"):
        raise HTTPException(422, "fields cannot be set to null")
    current = scope.store.project(project_id)
    if "config" in changes:
        projectconfig.validate(
            changes["config"],
            org_login=current.org_login,
            repos=_project_repo_names(
                scope,
                current.account_id,
                changes.get("repo_ids", current.repo_ids),
                changes.get("control_repo_id", current.control_repo_id),
            ),
        )
    # A wider repo set, or a resumed project, can newly miss ownership proof
    # and clones alike.
    widened = (
        bool({"repo_ids", "control_repo_id"} & set(changes))
        or changes.get("status") == "active"
    )
    if "board_number" in changes:
        changes["board_node_id"] = _owned_board(
            scope, current.account_id, changes["board_number"]
        )
    elif widened:
        refresh_linked_org(
            scope.ctx.svc, scope.store, current.account_id, scope.owner_login
        )
    updated = scope.store.update_project(project_id, **changes)
    identity = updated.config.get("git_identity")
    solo_identity_changed = (
        scope.ctx.svc.settings.profile == "solo"
        and "config" in changes
        and identity is not None
        and identity != current.config.get("git_identity")
    )
    if widened or solo_identity_changed:
        # Planning is deferred so the request's own write and response never
        # depend on it; the next trigger re-plans anything a failed run
        # missed.
        background.add_task(prepare.plan, scope.ctx.svc, scope.workspace.id)
    if widened:
        background.add_task(audit.plan, scope.ctx.svc, scope.workspace.id)
    return _project(updated)


@router.get("/workspaces/{workspace_id}/projects/{project_id}/routing")
def project_routing(
    project_id: str, scope: Scope = Depends(workspace_scope)
) -> dict[str, Any]:
    """Every dispatched flow's resolved route (or why it is off), the issue
    authoring chat's (spec 042 US2), and the provider circuits open for this
    project now."""
    project = scope.store.project(project_id)
    config = projectconfig.for_project(project)
    flows: dict[str, Any] = {}
    for flow in ("issue_authoring", *DISPATCHED_FLOWS):
        try:
            flows[flow] = {"route": routing.flow_route(config, flow)}
        except Rejected as exc:
            flows[flow] = {"route": None, "reason": str(exc)}
    with scope.ctx.svc.database().transaction() as conn:
        open_now = circuits.open_identities(conn, scope.workspace.id, project.id)
    return {"flows": flows, "open_circuits": open_now}


@router.post("/workspaces/{workspace_id}/projects/{project_id}/sweep", status_code=202)
def sweep_now(
    project_id: str, scope: Scope = Depends(workspace_scope)
) -> dict[str, Any]:
    """ "Sweep now": the project's sweep is due at the next scheduler tick."""
    project = scope.store.project(project_id)
    if project.status != "active":
        raise Rejected("the project is paused")
    scheduler.request_sweep(scope.ctx.svc, scope.workspace.id, project.id)
    return {"requested": True}


@router.get("/workspaces/{workspace_id}/projects/{project_id}/sweeps")
def list_sweeps(project_id: str, scope: Scope = Depends(workspace_scope)) -> list[dict]:
    """The latest sweep reports (the core's per-sweep dashboard record)."""
    project = scope.store.project(project_id)
    with scope.ctx.svc.database().transaction() as conn:
        rows = conn.execute(
            "SELECT id, payload, started_at, finished_at FROM sweep_runs "
            "WHERE workspace_id = %s AND project_id = %s "
            "ORDER BY started_at DESC LIMIT 20",
            (scope.workspace.id, project.id),
        ).fetchall()
    return [
        {
            "id": str(r["id"]),
            "report": r["payload"],
            "started_at": r["started_at"].isoformat(),
            "finished_at": r["finished_at"].isoformat() if r["finished_at"] else None,
        }
        for r in rows
    ]


@router.get("/workspaces/{workspace_id}/sweeps")
def workspace_sweeps(
    project_id: str | None = None,
    limit: int = Query(default=sweeps.DEFAULT_LIMIT, ge=1, le=sweeps.MAX_LIMIT),
    scope: Scope = Depends(workspace_scope),
) -> list[dict]:
    """The workspace's latest sweeps across its projects in one bounded read
    (control spec 024, US2); `project_id` narrows it to one of this
    workspace's projects, and a foreign or unknown one is a 404."""
    if scope.role == "member" and project_id is None:
        raise HTTPException(403, "project_id is required for a workspace member")
    if project_id is not None:
        scope.require_project(project_id)
        project_id = scope.store.project(project_id).id
    with scope.ctx.svc.database().transaction() as conn:
        return sweeps.history(
            conn, scope.workspace.id, project_id=project_id, limit=limit
        )


@router.get("/workspaces/{workspace_id}/projects/{project_id}/queue")
def project_queue(
    project_id: str, scope: Scope = Depends(workspace_scope)
) -> dict[str, Any]:
    """Everything waiting to start, in start order, with what it waits on
    (core c81652d): queued implement requests, the last sweep's board queue,
    other queued jobs, reviews held by an unhealthy runtime. Read-only."""
    project = scope.store.project(project_id)
    window = runners.online_window(scope.ctx.svc.settings)
    with scope.ctx.svc.database().transaction() as conn:
        return pending_queue.view(conn, project, online_window=window)


@router.get("/workspaces/{workspace_id}/projects/{project_id}/pulls")
def project_pulls(
    project_id: str, scope: Scope = Depends(workspace_scope)
) -> dict[str, Any]:
    """Each pull request's last merge decision and hold reasons, as the merge
    pass recorded them (control spec 037, US3). Read-only; no GitHub read."""
    project = scope.store.project(project_id)
    with scope.ctx.svc.database().transaction() as conn:
        return pr_snapshots.view(
            conn,
            scope.workspace.id,
            project.id,
            web=scope.ctx.svc.settings.github_web_url,
        )


@router.delete("/workspaces/{workspace_id}/projects/{project_id}", status_code=204)
def delete_project(
    project_id: str, scope: Scope = Depends(workspace_scope)
) -> Response:
    scope.store.delete_project(project_id)
    return Response(status_code=204)
