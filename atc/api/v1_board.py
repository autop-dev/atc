"""`/api/v1` board provisioning (spec 033, contracts/board-api.md).

* `POST …/orgs/{org_id}/boards` — create a Projects board on an organisation
  the tenant owns, as Autop ATC, with the Status options and the Priority
  field Autop needs (`atc.github.boardadmin`).
* `GET …/projects/{project_id}/board/health` — the project's board: closed,
  ready, and per field present and the required option names it lacks.
* `POST …/projects/{project_id}/board/repair` — add what health reports
  missing (`boardadmin.plan_repair`): nothing renamed, deleted or reordered,
  no field but Status and Priority touched, nothing when the board is ready.

Same guard as the rest of `/api/v1` (router dependency: session, CSRF and
Origin on mutations) and workspace resolution, so a foreign workspace or org
is the standard audited 404. The owner and installation checks are
`_owned_board`'s, with its messages, before any mutation. The board is
created first; a failed field mutation after it is reported in `error`, not
raised, so the caller keeps the board's number (the health check and repair
complete it). One `board.create` audit row names the organisation, the board
and what was written — never a token (F033-8).

Health is read with the organisation's ATC installation: the project is the
workspace's. Repair writes to the organisation's board, so it re-verifies
the workspace owner's ownership live with `_owner_installation`, as creation
does (D-B): an owner who lost ownership (its project paused) cannot write to
the board. A board
that installation cannot see answers `_owned_board`'s message.
Repair plans from one read and never reads back its own writes; a repair
that wrote something leaves one `board.repair` audit row, and a failed step
is refused after it with what was added.

`updateProjectV2Field` replaces the whole option list, so a repair planned
from a read without another repair's new options would resend the list
without their ids and clear the values cards hold. One advisory lock per
board holds each repair from its read to its audit row, and a read that
does not yet show the options a repair of the board added in the last
`SETTLE_SECONDS` (its audit rows' `options`) is refused before any write:
Projects reads lag writes (spike finding).
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field

from atc.api.deps import Scope, authenticated, workspace_scope
from atc.api.v1 import _owner_installation
from atc.db import Rejected
from atc.github import boardadmin, repo_auth
from atc.github.board import BoardError
from atc.github.client import GitHubError
from atc.store.records import Project

SETTLE_SECONDS = 600

router = APIRouter(prefix="/api/v1", dependencies=[Depends(authenticated)])


class BoardCreate(BaseModel):
    title: str = Field(min_length=1, max_length=100, pattern=r"\S")


@router.post("/workspaces/{workspace_id}/orgs/{org_id}/boards", status_code=201)
def create_board(
    org_id: int, body: BoardCreate, scope: Scope = Depends(workspace_scope)
) -> dict[str, Any]:
    svc = scope.ctx.svc
    org, installation = _owner_installation(scope, org_id)
    token = repo_auth.installation_token(svc, "atc", installation.installation_id).token
    try:
        owner_id = boardadmin.org_node_id(svc.github, token, org.login)
        board = boardadmin.create_board(svc.github, token, owner_id, body.title)
    except BoardError as exc:  # an unreadable answer; names the org, no token
        raise Rejected(str(exc)) from exc
    added: list[str] = []
    error: str | None = None
    try:
        added = boardadmin.ensure_fields(svc.github, token, org.login, board["number"])
    except (GitHubError, BoardError) as exc:
        added = list(getattr(exc, "added", []))
        error = str(exc)
    svc.identity.audit(
        "board.create",
        tenant_id=scope.ctx.tenant.id,
        workspace_id=scope.workspace.id,
        detail={
            "org": org.login,
            "number": board["number"],
            "added": added,
            "error": error,
        },
    )
    return {
        "number": board["number"],
        "node_id": board["id"],
        "url": board["url"],
        "title": board["title"],
        "added": added,
        "error": error,
    }


def _project_board(
    scope: Scope, project_id: str, *, owner: bool = False
) -> tuple[Project, str, dict]:
    """The project, an ATC token of its organisation, and its board's fields;
    `owner` (a write) re-verifies the workspace owner's ownership live first
    (D-B)."""
    svc = scope.ctx.svc
    project = scope.store.project(project_id)
    if owner:
        _org, installation = _owner_installation(scope, project.account_id)
    else:
        installation = scope.store.org(project.account_id).installations["atc"]
    if installation is None or installation.status != "active":
        raise Rejected("install the Autop ATC App on this organisation first")
    token = repo_auth.installation_token(svc, "atc", installation.installation_id).token
    number, org = project.board_number, project.org_login
    try:
        f = boardadmin.fields(svc.github, token, org, number)
    except GitHubError as exc:
        if exc.status != 200:  # GraphQL NOT_FOUND / FORBIDDEN is a 200
            raise
        raise Rejected(
            f"board #{number} is not a Projects board of {org} that Autop ATC "
            "can access"
        ) from exc
    except BoardError as exc:  # an unreadable answer; names the board, no token
        raise Rejected(str(exc)) from exc
    if f["project_id"] != project.board_node_id:  # never another board's fields
        raise Rejected(f"board #{number} of {org} is not this project's board")
    return project, token, f


@router.get("/workspaces/{workspace_id}/projects/{project_id}/board/health")
def board_health(
    project_id: str, scope: Scope = Depends(workspace_scope)
) -> dict[str, Any]:
    project, _token, f = _project_board(scope, project_id)
    return boardadmin.health(f) | {
        "number": project.board_number,
        "title": f["title"],
        "url": f["url"],
    }


def lock_board(conn: Any, board_node_id: str) -> None:
    """Serialise repairs of one board (every workspace's) until commit."""
    conn.execute(
        "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
        (f"board-repair:{board_node_id}",),
    )


def _unseen(conn: Any, f: dict) -> str:
    """The options a recent repair of the board (in any workspace: the board
    is the organisation's) added that the read `f` lacks (`Field: a, b; …`),
    empty when none: a read from before that repair's write."""
    rows = conn.execute(
        "SELECT detail FROM audit_log WHERE action = 'board.repair' "
        "AND detail->>'board' = %s "
        "AND occurred_at > clock_timestamp() - make_interval(secs => %s) "
        "ORDER BY id",
        (f["project_id"], SETTLE_SECONDS),
    ).fetchall()
    unseen: dict[str, list[str]] = {}
    for row in rows:
        for name, names in (row["detail"].get("options") or {}).items():
            field = f.get(str(name).lower())
            have = {o["name"] for o in field["options"]} if field else set()
            lacking = unseen.setdefault(name, [])
            lacking += [n for n in names if n not in have and n not in lacking]
    return "; ".join(f"{k}: {', '.join(v)}" for k, v in unseen.items() if v)


@router.post("/workspaces/{workspace_id}/projects/{project_id}/board/repair")
def repair_board(
    project_id: str, scope: Scope = Depends(workspace_scope)
) -> dict[str, Any]:
    svc = scope.ctx.svc
    board_node_id = scope.store.project(project_id).board_node_id
    with svc.database().transaction() as conn:
        lock_board(conn, board_node_id)
        return _repair(scope, project_id, conn)


def _repair(scope: Scope, project_id: str, conn: Any) -> dict[str, Any]:
    svc = scope.ctx.svc
    project, token, f = _project_board(scope, project_id, owner=True)
    number, org = project.board_number, project.org_login
    if f["closed"]:
        raise Rejected(f"board #{number} of {org} is closed")
    unseen = _unseen(conn, f)
    if unseen:
        raise Rejected(
            f"board #{number} of {org} does not show its last repair yet "
            f"({unseen}); try again in a few minutes"
        )
    plan = boardadmin.plan_repair(f)
    if not plan:
        return {"added": [], "note": "nothing to repair"}
    error: str | None = None
    try:
        added = boardadmin.apply_repair(svc.github, token, f["project_id"], plan)
    except boardadmin.RepairError as exc:
        added, error = exc.added, str(exc)
    if added:
        options = {  # the steps written, by field
            name: names
            for name, names in boardadmin.plan_options(plan).items()
            if any(note.startswith(f"{name}:") for note in added)
        }
        detail: dict[str, Any] = {
            "org": org,
            "number": number,
            "board": f["project_id"],
            "added": added,
            "options": options,
        }
        svc.identity.audit(
            "board.repair",
            tenant_id=scope.ctx.tenant.id,
            workspace_id=scope.workspace.id,
            detail=detail | ({"error": error} if error else {}),
        )
    if error:
        raise Rejected(f"{error}; added: {', '.join(added) or 'nothing'}")
    return {"added": added}
