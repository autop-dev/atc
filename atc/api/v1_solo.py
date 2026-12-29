"""Solo task routes within the console API."""

from typing import Any

from fastapi import APIRouter, Depends, Request
from fastapi.exceptions import RequestValidationError
from fastapi.routing import APIRoute
from pydantic import BaseModel, Field

from atc.api.deps import Scope, authenticated, workspace_scope
from atc.db import NotFound, Rejected
from atc.solo import issues, tasks
from atc.solo.bootstrap import LOCAL_ACCOUNT_ID
from atc.store.identity import valid_uuid


class _TaskRoute(APIRoute):
    def get_route_handler(self):
        handler = super().get_route_handler()

        async def handle(request: Request):
            try:
                return await handler(request)
            except RequestValidationError:
                # The default response can echo a rejected title or body.
                raise Rejected("invalid task request") from None

        return handle


router = APIRouter(
    prefix="/api/v1/workspaces/{workspace_id}/projects/{project_id}/solo/tasks",
    dependencies=[Depends(authenticated)],
    route_class=_TaskRoute,
)


class TaskCreate(BaseModel):
    repo_id: int = Field(strict=True)
    title: str = Field(max_length=256)
    body: str


def _project_repo(
    conn: Any, scope: Scope, project_id: str, repo_id: int
) -> tuple[str, str]:
    scope.require_project(project_id)
    if not valid_uuid(project_id):
        raise NotFound("project does not exist")
    repo = conn.execute(
        """
        SELECT r.full_name, p.status FROM project_repos pr
        JOIN projects p ON p.workspace_id = pr.workspace_id AND p.id = pr.project_id
        JOIN workspace_orgs o ON o.workspace_id = p.workspace_id AND o.account_id = p.account_id
        JOIN github_repos r ON r.id = pr.repo_id AND r.account_id = p.account_id
        JOIN forge_repos f ON f.repo_id = r.id
        WHERE pr.workspace_id = %s AND pr.project_id = %s AND pr.repo_id = %s
          AND p.account_id = %s AND o.role = 'admin'
        FOR KEY SHARE OF pr
        """,
        (scope.workspace.id, project_id, repo_id, LOCAL_ACCOUNT_ID),
    ).fetchone()
    if repo is None:
        raise NotFound("repository does not exist")
    return repo["full_name"], repo["status"]


@router.post("", status_code=201)
def create_task(
    project_id: str, body: TaskCreate, scope: Scope = Depends(workspace_scope)
) -> dict[str, Any]:
    try:
        size = len(body.body.encode("utf-8"))
        body.title.encode("utf-8")
    except UnicodeEncodeError:
        raise Rejected("invalid UTF-8 task text") from None
    if size > 65_536:
        raise Rejected("task body exceeds 65,536 bytes")
    if "\0" in body.title or "\0" in body.body:
        raise Rejected("task text contains a null character")

    svc = scope.ctx.svc
    with svc.database().transaction() as conn:
        repo, status = _project_repo(conn, scope, project_id, body.repo_id)
        if status != "active":
            raise Rejected("the project is paused")
        issue = issues.create_issue_in(
            conn,
            body.repo_id,
            svc.settings.solo_user,
            body.title,
            body.body,
            ["autop", "P0"],
        )
    return {"repo": repo, "number": issue["number"]}


@router.get("/{repo_id}/{number}")
def task_state(
    project_id: str, repo_id: int, number: int, scope: Scope = Depends(workspace_scope)
) -> dict[str, Any]:
    with scope.ctx.svc.database().transaction() as conn:
        _project_repo(conn, scope, project_id, repo_id)
        return tasks.state(conn, repo_id, number)
