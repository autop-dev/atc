"""`/api/v1` authoring sessions for the console (control spec 042 US11,
`contracts/authoring-api.md`).

* `GET|POST …/projects/{id}/authoring` — the project's sessions newest first
  with the `issue_authoring` route view; create one `open` (no turn, S11.1).
* `GET …/authoring/{sid}` — one session: messages, live-turn view, pinned
  runner, spec pin with its GitHub URL, proposal and filing result (S11.2).
* `POST …/authoring/{sid}/messages` — a person message and its turn (S11.3).
* `POST …/authoring/{sid}/retry|cancel|close|confirm|discard` (S11.4, S4.2,
  S4.3); every wrong state answers 409.

Same guard as the rest of `/api/v1` (session; CSRF and Origin on mutations),
same workspace resolution: every read goes through `AuthoringStore` of the
resolved workspace, and a session of another project answers the standard
404. Nothing here carries a token: the session's fields, its messages (what
people and the redacted turn results wrote) and logins and runner names.
"""

from __future__ import annotations

from typing import Any, Literal
from urllib.parse import quote

from fastapi import APIRouter, BackgroundTasks, Depends
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, Field

from atc import actions, projectconfig
from atc.api.deps import Scope, authenticated, workspace_scope
from atc.db import Conflict, NotFound, Rejected
from atc.flows import (
    authoring,
    authoring_assignees,
    authoring_filing,
    authoring_models,
    outcomes,
    setup_plan,
)
from atc.projectconfig.resolve import purpose_config
from atc.store.authoring import MESSAGE_MAX, AuthoringStore, Message, Session
from atc.store.records import Project

router = APIRouter(prefix="/api/v1", dependencies=[Depends(authenticated)])

_BASE = "/workspaces/{workspace_id}/projects/{project_id}/authoring"
_ONE = _BASE + "/{session_id}"
_HISTORY = "/workspaces/{workspace_id}/authoring"


class MessageIn(BaseModel):
    content: str
    model: str | None = Field(default=None, min_length=1, max_length=64)


class SessionCreate(BaseModel):
    kind: Literal["authoring", "setup"] = "authoring"


_DEFAULT_SESSION_CREATE = SessionCreate()


# ── serializers ──────────────────────────────────────────────────────────────


def _logins(conn: Any, ids: set[str]) -> dict[str, str]:
    if not ids:
        return {}
    rows = conn.execute(
        "SELECT id, login FROM tenants WHERE id = ANY(%s::uuid[])", (sorted(ids),)
    ).fetchall()
    return {str(r["id"]): str(r["login"]) for r in rows}


def _who(logins: dict[str, str], account: str | None) -> dict[str, str] | None:
    login = logins.get(str(account)) if account else None
    return {"login": login} if login else None


def _filed(proposal: dict | None, filing: dict | None) -> dict[str, Any] | None:
    """`{epic, issues}` from the filing result: the first filed epic, every
    other filed issue in proposal order; None until an issue is filed."""
    entries = (filing or {}).get("items") or {}
    items = (proposal or {}).get("items") or []
    epic, issues = None, []
    for index in sorted(entries, key=int):
        issue = entries[index].get("issue")
        if not issue:
            continue
        i = int(index)
        if (
            i < len(items)
            and isinstance(items[i], dict)
            and items[i].get("kind") == "epic"
            and epic is None
        ):
            epic = issue
        else:
            issues.append(issue)
    if epic is None and not issues:
        return None
    return {"epic": epic, "issues": issues}


def _issue_url(web: str, ref: str) -> str | None:
    repo, _, number = ref.rpartition("#")
    return f"{web}/{repo}/issues/{number}" if repo and number.isdigit() else None


def _summary(row: Any, logins: dict[str, str], filed: Any = None) -> dict[str, Any]:
    return {
        "id": row.id,
        "kind": row.kind,
        "title": row.title,
        "state": row.state,
        "created_by": _who(logins, row.created_by),
        "created_at": row.created_at.isoformat(),
        "updated_at": row.updated_at.isoformat(),
        "filed": filed,
    }


def _workspace_summary(row: Any) -> dict[str, Any]:
    return {
        "id": row.id,
        "project_id": row.project_id,
        "project_name": row.project_name,
        "title": row.title,
        "state": row.state,
        "created_at": row.created_at.isoformat(),
        "updated_at": row.updated_at.isoformat(),
    }


def _message(m: Message) -> dict[str, Any]:
    return {
        "seq": m.seq,
        "role": m.role,
        "content": m.content,
        "choices": list(m.choices) if m.choices else None,
        "job_id": m.job_id,
        "created_at": m.created_at.isoformat(),
    }


def _merge(
    filing: dict, state: str, spec: dict | None, row: dict | None = None
) -> str | None:
    merge = filing.get("merge")
    if not isinstance(merge, dict):
        # Only a pinned spec's branch is merged (US13): none, nothing pending.
        # A session is `filed` before its last step, the merge, has run; a
        # merge row that failed for good or was skipped never records one.
        if row is not None and row["state"] in ("failed", "skipped"):
            return f"refused: {row['last_error'] or row['state']}"
        return "pending" if state in ("filing", "filed") and spec else None
    # `refused: <reason>` as recorded; every other outcome (a fast-forward, a
    # merge commit, already merged, nothing left to merge) is `merged`.
    outcome = str(merge.get("outcome") or "")
    return outcome if outcome.startswith("refused") else "merged"


def _session(
    session: Session,
    *,
    live_turn: dict[str, Any] | None,
    route_view: dict[str, Any] | None = None,
    web: str = "https://github.com",
    logins: dict[str, str] | None = None,
    pinned: dict[str, str] | None = None,
    merge_row: dict | None = None,
    cfg: projectconfig.ProjectConfig | None = None,
    requester_login: str | None = None,
) -> dict[str, Any]:
    """The contract's `Session`: the summary, messages, live turn, pin, spec
    (with its GitHub URL from the control repository and sha), proposal and
    filing result; `merge_row` is the merge action's state and last error."""
    logins = logins or {}
    filed = (
        None if session.kind == "setup" else _filed(session.proposal, session.filing)
    )
    out = _summary(session, logins, filed)
    spec = None
    if session.spec:
        repo, sha, path = (str(session.spec[k]) for k in ("repo", "sha", "path"))
        spec = {
            "repo": repo,
            "sha": sha,
            "path": path,
            "url": f"{web}/{repo}/blob/{sha}/{quote(path)}",
        }
    entries = (session.filing or {}).get("items") or {}
    proposal = None
    plan = None
    if session.proposal and session.kind == "setup":
        plan = {
            "plan": session.proposal.get("plan", 1),
            "writes": list(session.proposal.get("writes") or ()),
            "discarded": bool(session.proposal.get("discarded")),
            "validation": list(
                session.validation or session.proposal.get("validation") or ()
            ),
        }
    elif session.proposal:
        cfg = cfg or projectconfig.ProjectConfig()
        who = logins.get(str(session.created_by)) if session.created_by else None
        if who is None and session.confirmed_by:
            who = logins.get(str(session.confirmed_by))
        if who is None:
            who = requester_login
        items = []
        for index, item in enumerate(session.proposal.get("items") or []):
            issue = (entries.get(str(index)) or {}).get("issue")
            url = _issue_url(web, issue) if issue else None
            items.append(
                {
                    **item,
                    "url": url,
                    "assignees": authoring_assignees.for_item(
                        item, cfg.issue_assignees, who
                    ),
                }
                if isinstance(item, dict)
                else item
            )
        proposal = {
            "items": items,
            "discarded": bool(session.proposal.get("discarded")),
            "validation": list(session.validation or ()),
        }
    filing = None
    if session.kind == "setup" and (
        session.filing or session.state in ("filing", "filed")
    ):
        repos = {
            str(key): dict(value)
            for key, value in ((session.filing or {}).get("repos") or {}).items()
        }
        # The store keeps successful steps alongside errors for retry planning.
        # Expose each error in the step slot the write-plan card consumes.
        for repo_id, errors in (
            (session.filing or {}).get("repo_step_errors") or {}
        ).items():
            entry = repos.setdefault(str(repo_id), {})
            for step in ("labels", "pr"):
                if errors.get(step):
                    entry[step] = {"error": errors[step]}
        filing = {"repos": repos, "confirmed_by": _who(logins, session.confirmed_by)}
    elif session.filing or session.state in ("filing", "filed"):
        rendered: dict[str, Any] = {}
        for index, entry in sorted(entries.items(), key=lambda kv: int(kv[0])):
            one = dict(entry)
            if one.get("issue"):
                one["url"] = _issue_url(web, one["issue"])
            rendered[index] = one
        filing = {
            "items": rendered,
            "merge": _merge(
                session.filing or {}, session.state, session.spec, merge_row
            ),
            "confirmed_by": _who(logins, session.confirmed_by),
        }
    if live_turn is not None:
        name, runner_id = live_turn.get("runner_name"), live_turn.get("runner_id")
        live_turn = {
            "job_id": live_turn["job_id"],
            "state": live_turn["state"],
            "runner": {"id": runner_id, "name": name} if runner_id else None,
            "runner_available": bool(live_turn["runner_available"]),
        }
    out.update(
        model=session.model,
        messages=[_message(m) for m in session.messages],
        live_turn=live_turn,
        pinned_runner=pinned,
        spec=spec,
        authoring_branch=None if session.kind == "setup" else session.branch or None,
        filing=filing,
    )
    out["plan" if session.kind == "setup" else "proposal"] = (
        plan if session.kind == "setup" else proposal
    )
    if route_view is not None:
        out["route"] = route_view
    return out


def _route_view(
    project: Project,
    model: str | None = None,
    cfg: projectconfig.ProjectConfig | None = None,
) -> dict[str, Any]:
    """The project's `issue_authoring` route or why there is none (US2)."""
    cfg = cfg or projectconfig.for_project(project)
    if model:
        try:
            full = authoring_models.route(cfg, model)["full"]
        except Rejected as exc:
            return {
                "ok": False,
                "provider": None,
                "model": None,
                "reason": str(exc),
            }
        return {
            "ok": True,
            "provider": full["provider"],
            "model": full["model"],
            "reason": None,
        }
    full, reason = purpose_config(cfg, "issue_authoring")
    if full is None:
        return {"ok": False, "provider": None, "model": None, "reason": reason}
    return {"ok": True, "provider": full.provider, "model": full.model, "reason": None}


# ── helpers ──────────────────────────────────────────────────────────────────


def _ws(scope: Scope) -> AuthoringStore:
    return AuthoringStore(scope.ctx.svc.database(), scope.workspace.id)


def _mine(session: Session, project: Project) -> Session:
    if session.project_id != project.id:
        raise NotFound("session does not exist")
    return session


def _load(scope: Scope, project_id: str, session_id: str) -> tuple[Project, Session]:
    """The workspace's project and its session; another project's is a 404."""
    project = scope.store.project(project_id)
    return project, _mine(_ws(scope).get(session_id), project)


def _read(scope: Scope, project: Project, session_id: str) -> dict[str, Any]:
    """The session's full view, read in one transaction."""
    svc = scope.ctx.svc
    with svc.database().transaction() as conn:
        session = _mine(_ws(scope).get(session_id, conn=conn), project)
        live = authoring.live_turn(conn, session)
        logins = _logins(
            conn, {a for a in (session.created_by, session.confirmed_by) if a}
        )
        pinned = None
        if session.runner_id:
            row = conn.execute(
                "SELECT id, name FROM runners WHERE workspace_id = %s AND id = %s",
                (scope.workspace.id, session.runner_id),
            ).fetchone()
            if row is not None:
                pinned = {"id": str(row["id"]), "name": str(row["name"])}
        merge_row = conn.execute(
            "SELECT state, last_error FROM plane_actions "
            "WHERE workspace_id = %s AND project_id = %s AND dedup_key = %s",
            (scope.workspace.id, project.id, f"authoring:{session.id}:merge"),
        ).fetchone()
    return _session(
        session,
        live_turn=live,
        web=svc.settings.github_web_url,
        logins=logins,
        pinned=pinned,
        merge_row=merge_row,
        cfg=projectconfig.for_project(project),
        requester_login=scope.ctx.tenant.login,
    )


def _conflict(scope: Scope, session_id: str, exc: Conflict) -> JSONResponse:
    """409 naming the live turn when there is one, else the session's state."""
    with scope.ctx.svc.database().transaction() as conn:
        current = _ws(scope).get(session_id, conn=conn)
        live = authoring.live_turn(conn, current)
    if live is not None:
        body = {"error": "turn_live", "job_id": live["job_id"], "detail": str(exc)}
    else:
        body = {"error": "state", "state": current.state, "detail": str(exc)}
    return JSONResponse(body, status_code=409)


def _state(session: Session, allowed: tuple[str, ...]) -> JSONResponse | None:
    if session.state in allowed:
        return None
    detail = f"session is {session.state}"
    return JSONResponse(
        {"error": "state", "state": session.state, "detail": detail}, status_code=409
    )


def _content_problem(content: str) -> str | None:
    """`empty`, `oversized` or `invalid` (a NUL or an unpaired surrogate)."""
    try:
        size = len(content.encode("utf-8"))
    except UnicodeEncodeError:
        return "invalid"
    if size == 0:
        return "empty"
    if size > MESSAGE_MAX:
        return "oversized"
    return "invalid" if "\x00" in content else None


# ── routes ───────────────────────────────────────────────────────────────────


@router.get(_HISTORY)
def list_workspace_sessions(scope: Scope = Depends(workspace_scope)) -> Any:
    """Every conversation in the workspace, newest activity first."""
    return {
        "sessions": [_workspace_summary(row) for row in _ws(scope).list_workspace()]
    }


@router.get(_BASE)
def list_sessions(
    project_id: str,
    kind: Literal["authoring", "setup"] = "authoring",
    scope: Scope = Depends(workspace_scope),
) -> Any:
    """The project's sessions, newest activity first, and its route view."""
    project = scope.store.project(project_id)
    cfg = projectconfig.for_project(project)
    ws = _ws(scope)
    rows = ws.list(project.id, kind=kind)
    with scope.ctx.svc.database().transaction() as conn:
        logins = _logins(conn, {r.created_by for r in rows if r.created_by})
        filings = {
            str(r["id"]): (r["proposal"], r["filing"])
            for r in conn.execute(
                "SELECT id, proposal, filing FROM authoring_sessions "
                "WHERE workspace_id = %s AND project_id = %s AND filing IS NOT NULL",
                (scope.workspace.id, project.id),
            ).fetchall()
        }
    return {
        "sessions": [
            _summary(r, logins, _filed(*filings.get(r.id, (None, None)))) for r in rows
        ],
        "route": {
            **_route_view(project, cfg=cfg),
            "choices": authoring_models.choices(cfg),
        },
    }


@router.post(_BASE, status_code=201)
def create_session(
    project_id: str,
    body: SessionCreate = _DEFAULT_SESSION_CREATE,
    scope: Scope = Depends(workspace_scope),
) -> Any:
    """A session in state `open`; no turn is queued (F042-10)."""
    project = scope.store.project(project_id)
    session = _ws(scope).create(project.id, scope.ctx.tenant.id, kind=body.kind)
    return _read(scope, project, session.id)


@router.get(_ONE)
def get_session(
    project_id: str, session_id: str, scope: Scope = Depends(workspace_scope)
) -> Any:
    return _read(scope, scope.store.project(project_id), session_id)


@router.delete(_ONE, status_code=204)
def delete_session(
    project_id: str, session_id: str, scope: Scope = Depends(workspace_scope)
) -> Response:
    """Delete one idle conversation without changing its operational work."""
    project = scope.store.project(project_id)
    try:
        _ws(scope).delete(project.id, session_id, scope.ctx.tenant.id)
    except Conflict as exc:
        return JSONResponse({"error": "busy", "detail": str(exc)}, status_code=409)
    return Response(status_code=204)


@router.post(_ONE + "/messages", status_code=201)
def post_message(
    project_id: str,
    session_id: str,
    body: MessageIn,
    scope: Scope = Depends(workspace_scope),
) -> Any:
    """Store a person message and queue its turn (S11.3, FR-012, FR-013)."""
    project, session = _load(scope, project_id, session_id)
    # A live turn or a wrong state is the answer whatever the content.
    with scope.ctx.svc.database().transaction() as conn:
        live = authoring.live_turn(conn, session)
    if live is not None:
        return _conflict(scope, session.id, Conflict(f"turn {live['job_id']} is live"))
    if session.state not in ("open", "failed", "turn_queued", "turn_running"):
        return _conflict(scope, session.id, Conflict(f"session is {session.state}"))
    problem = _content_problem(body.content)
    if problem is not None:
        detail = f"content must be 1 to {MESSAGE_MAX} bytes of text without NUL"
        return JSONResponse(
            {"error": "content", "problem": problem, "detail": detail},
            status_code=422,
        )
    route = _route_view(project, body.model or session.model)
    if not route["ok"]:
        return JSONResponse(
            {"error": "route", "reason": route["reason"]}, status_code=422
        )
    try:
        message, job = authoring.send_message(
            scope.ctx.svc,
            _ws(scope),
            session,
            project,
            body.content,
            account_id=scope.ctx.tenant.id,
            model=body.model,
        )
    except Conflict as exc:
        return _conflict(scope, session.id, exc)
    return {"message": _message(message), "job_id": job.id}


@router.post(_ONE + "/retry", status_code=202)
def retry_turn(
    project_id: str, session_id: str, scope: Scope = Depends(workspace_scope)
) -> Any:
    """`failed` only: a turn for the last person message (S11.4)."""
    project, session = _load(scope, project_id, session_id)
    refused = _state(session, ("failed",))
    if refused is not None:
        return refused
    route = _route_view(project, session.model)
    if not route["ok"]:
        return JSONResponse(
            {"error": "route", "reason": route["reason"]}, status_code=422
        )
    last = next((m for m in reversed(session.messages) if m.role == "person"), None)
    if last is None:
        return JSONResponse(
            {"error": "state", "state": session.state, "detail": "no person message"},
            status_code=409,
        )
    try:
        job = authoring.queue_turn(
            scope.ctx.svc,
            _ws(scope),
            session,
            project,
            last.seq,
            actor_tenant_id=scope.ctx.tenant.id,
        )
    except Conflict as exc:
        return _conflict(scope, session.id, exc)
    return {"job_id": job.id}


@router.post(_ONE + "/cancel", status_code=202)
def cancel_turn(
    project_id: str, session_id: str, scope: Scope = Depends(workspace_scope)
) -> Any:
    """Request the cancel of the live turn (the existing job cancel)."""
    _, session = _load(scope, project_id, session_id)
    with scope.ctx.svc.database().transaction() as conn:
        live = authoring.live_turn(conn, session)
    if live is None:
        return JSONResponse(
            {"error": "state", "state": session.state, "detail": "no live turn"},
            status_code=409,
        )
    scope.jobs.request_cancel(live["job_id"], on_cancel=outcomes.cancel_hook)
    return {}


@router.post(_ONE + "/close")
def close_session(
    project_id: str, session_id: str, scope: Scope = Depends(workspace_scope)
) -> Any:
    """`open | failed → closed` (S11.4)."""
    project, session = _load(scope, project_id, session_id)
    ws = _ws(scope)
    try:
        with scope.ctx.svc.database().transaction() as conn:
            ws.transition(conn, session.id, ("open", "failed"), "closed")
    except Conflict as exc:
        return _conflict(scope, session.id, exc)
    return _read(scope, project, session.id)


@router.post(_ONE + "/confirm", status_code=202)
def confirm_proposal(
    project_id: str,
    session_id: str,
    background: BackgroundTasks,
    scope: Scope = Depends(workspace_scope),
) -> Any:
    """`proposed | filing → filing`: plan the filing (S4.2, FR-022)."""
    project, session = _load(scope, project_id, session_id)
    svc = scope.ctx.svc
    try:
        if session.kind == "setup":
            setup_plan.confirm(svc, _ws(scope), session, project, scope.ctx.tenant.id)
        else:
            authoring_filing.confirm(
                svc, _ws(scope), session, project, scope.ctx.tenant.id
            )
    except Conflict as exc:
        return _conflict(scope, session.id, exc)
    background.add_task(actions.run_due, svc)
    return _read(scope, project, session.id)


@router.post(_ONE + "/discard")
def discard_proposal(
    project_id: str,
    session_id: str,
    background: BackgroundTasks,
    scope: Scope = Depends(workspace_scope),
) -> Any:
    """`proposed → open`: the proposal kept, discarded (S4.3, FR-028)."""
    project, session = _load(scope, project_id, session_id)
    svc = scope.ctx.svc
    try:
        if session.kind == "setup":
            setup_plan.discard(svc, _ws(scope), session, scope.ctx.tenant.id)
        else:
            authoring_filing.discard(svc, _ws(scope), session, scope.ctx.tenant.id)
    except Conflict as exc:
        return _conflict(scope, session.id, exc)
    if session.kind != "setup":
        background.add_task(actions.run_due, svc)  # the branch's deletion
    return _read(scope, project, session.id)
