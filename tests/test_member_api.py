"""Control spec 061 US3: project members are confined to their projects."""

from __future__ import annotations

import asyncio
import datetime as dt
import uuid
from types import SimpleNamespace

import pytest
from psycopg.types.json import Jsonb

from atc import scheduler, tenancy
from atc.api import v1_console
from atc.api.deps import Ctx, Scope
from atc.api.workspace_permissions import MEMBER_ROUTES, member_route_allowed
from atc.auth import sessions
from atc.store.project_members import ProjectMemberStore
from atc.store.workspace_access import WorkspaceAccessStore
from tests import factories
from tests.conftest import requires_db
from tests.harness import CONSOLE
from tests.world import ACME, APP, CONTROL, World

pytestmark = requires_db

EXTRA = {
    "id": 8803,
    "full_name": "acme/other",
    "private": True,
    "node_id": "R_other",
}
FOREIGN_ORG_ID = 990
FOREIGN_REPO = {
    "id": 9901,
    "full_name": "otherco/app",
    "private": True,
    "node_id": "R_otherco_app",
}


def _path(state, suffix: str = "") -> str:
    return f"/api/v1/workspaces/{state.world.workspace_id}{suffix}"


def _job(state, project_id: str) -> tuple[dict, dict]:
    repo_id = APP["id"] if project_id == state.project_a else EXTRA["id"]
    created = state.owner.post(
        _path(state, f"/projects/{project_id}/jobs"),
        json={"kind": "noop", "repo_id": repo_id},
    )
    assert created.status_code == 201, created.text
    lease = state.world.runner.claim().json()["job"]
    assert lease["job_id"] == created.json()["id"]
    assert (
        state.world.runner.lease(
            lease,
            "events",
            events=[
                {
                    "sequence": 1,
                    "kind": "log",
                    "detail": {"line": f"event for {project_id}"},
                }
            ],
        ).status_code
        == 200
    )
    assert state.world.runner.lease(lease, "complete", outcome={}).status_code == 200
    return created.json(), lease


def _seed_records(state) -> None:
    now = dt.datetime(2026, 11, 9, 12, 0, tzinfo=dt.UTC)
    with state.api.db.transaction() as conn:
        for offset, project_id in enumerate((state.project_a, state.project_b)):
            conn.execute(
                "INSERT INTO sweep_runs "
                "(id, workspace_id, project_id, payload, started_at, finished_at) "
                "VALUES (%s, %s, %s, %s, %s, %s)",
                (
                    str(uuid.uuid4()),
                    state.world.workspace_id,
                    project_id,
                    Jsonb({"state": "succeeded", "project_id": project_id}),
                    now + dt.timedelta(minutes=offset),
                    now + dt.timedelta(minutes=offset, seconds=10),
                ),
            )
            conn.execute(
                "INSERT INTO escalations "
                "(workspace_id, project_id, scope, reason, evidence) "
                "VALUES (%s, %s, %s, %s, %s)",
                (
                    state.world.workspace_id,
                    project_id,
                    f"issue:{offset + 1}",
                    f"reason-{offset + 1}",
                    Jsonb({"reason": f"project {project_id}"}),
                ),
            )


@pytest.fixture
def member_state(api):
    world = World(api, extra_repos=(EXTRA,))
    owner = world.who
    second = owner.post(
        owner.ws("/projects"),
        json={
            "name": "Other",
            "slug": "other",
            "org_id": ACME["id"],
            "board_number": 1,
            "control_repo_id": CONTROL["id"],
            "repo_ids": [EXTRA["id"]],
            "config": {},
        },
    )
    assert second.status_code == 201, second.text
    for job in owner.get(owner.ws("/jobs")).json():
        if job["kind"] == "project_audit":
            cancelled = owner.post(owner.ws(f"/jobs/{job['id']}/cancel"))
            assert cancelled.status_code == 200, cancelled.text
    factories.linked_org(
        api.db, world.workspace_id, FOREIGN_ORG_ID, "otherco", [FOREIGN_REPO]
    )
    api.fake.add_user("carol", 43)
    member = api.sign_in("carol")
    members = ProjectMemberStore(api.db, world.workspace_id)
    assert members.grant(
        world.project,
        member.me["tenant"]["id"],
        actor_tenant_id=owner.me["tenant"]["id"],
    )
    state = SimpleNamespace(
        api=api,
        world=world,
        owner=owner,
        member=member,
        members=members,
        project_a=world.project,
        project_b=second.json()["id"],
    )
    state.job_a, state.lease_a = _job(state, state.project_a)
    state.job_b, state.lease_b = _job(state, state.project_b)
    _seed_records(state)
    return state


def _without_clock(body: dict) -> dict:
    body = dict(body)
    body["timing"] = dict(body["timing"])
    body["timing"].pop("as_of", None)
    return body


def _without_read_at(body: dict) -> dict:
    body = dict(body)
    read_at = dt.datetime.fromisoformat(body.pop("read_at"))
    assert read_at.tzinfo is not None and read_at.utcoffset() is not None
    return body


def _operational_state(api) -> tuple[str, ...]:
    tables = (
        "workspaces",
        "workspace_orgs",
        "projects",
        "project_repos",
        "project_runtime_state",
        "runners",
        "jobs",
        "attempts",
        "leases",
        "authoring_sessions",
        "authoring_messages",
        "plane_actions",
        "sweep_runs",
        "escalations",
    )
    with api.db.transaction() as conn:
        return tuple(
            str(conn.execute(f"SELECT * FROM {table} ORDER BY 1").fetchall())
            for table in tables
        )


def _scope(state) -> Scope:
    svc = state.api.app.state.services
    cookie = state.member.client.cookies.get(sessions.session_cookie_name(svc.settings))
    assert cookie is not None
    session_hash = sessions.token_hash(cookie)
    tenant = svc.identity.session_tenant(session_hash)
    assert tenant is not None
    access = WorkspaceAccessStore(state.api.db).workspace(
        tenant.id, state.world.workspace_id
    )
    assert access is not None and access.role == "member"
    return Scope(
        ctx=Ctx(
            svc=svc,
            tenant=tenant,
            csrf=state.member.csrf,
            session_hash=session_hash,
        ),
        workspace=access.workspace,
        role=access.role,
        owner_login=access.owner_login,
        project_ids=frozenset(project.project_id for project in access.projects),
        org_ids=frozenset(project.account_id for project in access.projects),
    )


def test_member_reads_only_their_projects(member_state):
    state = member_state
    me = state.member.get("/api/v1/me").json()
    shared = next(w for w in me["workspaces"] if w["id"] == state.world.workspace_id)
    assert shared["role"] == "member" and shared["is_default"] is False

    owner_workspace = state.owner.get(_path(state)).json()
    member_workspace = state.member.get(_path(state)).json()
    assert member_workspace == owner_workspace | {"role": "member", "is_default": False}

    owner_projects = state.owner.get(_path(state, "/projects")).json()
    member_projects = state.member.get(_path(state, "/projects")).json()
    assert member_projects == [
        project for project in owner_projects if project["id"] == state.project_a
    ]

    member_jobs = state.member.get(_path(state, "/jobs")).json()
    owner_a_jobs = state.owner.get(
        _path(state, "/jobs"), params={"project_id": state.project_a}
    ).json()
    assert member_jobs == owner_a_jobs
    assert {job["project_id"] for job in member_jobs} == {state.project_a}
    filter_queries = (
        [("state", "succeeded")],
        [("state", "succeeded"), ("state", "failed")],
        [("kind", "noop")],
        [("exclude_kind", "retro")],
        [("state", "succeeded"), ("kind", "noop")],
        [("kind", "noop"), ("exclude_kind", "retro")],
    )
    for query in filter_queries:
        member_rows = state.member.get(_path(state, "/jobs"), params=query).json()
        owner_rows = state.owner.get(
            _path(state, "/jobs"), params=[*query, ("project_id", state.project_a)]
        ).json()
        assert member_rows == owner_rows, query
        assert all(row["project_id"] == state.project_a for row in member_rows)

    member_escalations = state.member.get(_path(state, "/escalations")).json()
    owner_escalations = state.owner.get(
        _path(state, "/escalations"), params={"project_id": state.project_a}
    ).json()
    assert member_escalations == owner_escalations
    assert {row["project_id"] for row in member_escalations} == {state.project_a}
    assert state.member.get(_path(state, "/sweeps")).status_code == 403
    assert (
        state.member.get(
            _path(state, "/sweeps"), params={"project_id": state.project_a}
        ).json()
        == state.owner.get(
            _path(state, "/sweeps"), params={"project_id": state.project_a}
        ).json()
    )

    project_reads = (
        "",
        "/routing",
        "/queue",
        "/pulls",
        "/board",
        "/board/health",
        "/setup-facts",
        "/authoring",
        "/sweeps",
    )
    state.owner.get(_path(state, f"/projects/{state.project_a}/board"))
    for suffix in project_reads:
        path = _path(state, f"/projects/{state.project_a}{suffix}")
        owner = state.owner.get(path)
        member = state.member.get(path)
        assert member.status_code == owner.status_code == 200, (suffix, member.text)
        if suffix == "/setup-facts":
            assert _without_read_at(member.json()) == _without_read_at(owner.json())
        else:
            assert member.content == owner.content, suffix

    detail_path = _path(state, f"/jobs/{state.job_a['id']}")
    owner_detail = state.owner.get(detail_path)
    member_detail = state.member.get(detail_path)
    assert member_detail.status_code == owner_detail.status_code == 200
    assert _without_clock(member_detail.json()) == _without_clock(owner_detail.json())
    for suffix in ("/events", "/events/stream"):
        owner = state.owner.get(detail_path + suffix)
        member = state.member.get(detail_path + suffix)
        assert member.status_code == owner.status_code == 200
        assert member.content == owner.content

    for suffix in (f"/orgs/{ACME['id']}", f"/orgs/{ACME['id']}/repos"):
        owner = state.owner.get(_path(state, suffix))
        member = state.member.get(_path(state, suffix))
        assert member.status_code == owner.status_code == 200
        assert member.content == owner.content

    before = _operational_state(state.api)
    for suffix in project_reads:
        response = state.member.get(
            _path(state, f"/projects/{state.project_b}{suffix}")
        )
        assert response.status_code == 404, (suffix, response.text)
    b_job = _path(state, f"/jobs/{state.job_b['id']}")
    for suffix in ("", "/events", "/events/stream"):
        response = state.member.get(b_job + suffix)
        assert response.status_code == 404, (suffix, response.text)
        if suffix == "/events/stream":
            assert "x-accel-buffering" not in response.headers
    for suffix in ("/rerun", "/cancel"):
        assert state.member.post(b_job + suffix).status_code == 404
    for resource in ("jobs", "escalations", "sweeps"):
        response = state.member.get(
            _path(state, f"/{resource}"), params={"project_id": state.project_b}
        )
        assert response.status_code == 404, (resource, response.text)
    for suffix in (
        f"/orgs/{FOREIGN_ORG_ID}",
        f"/orgs/{FOREIGN_ORG_ID}/repos",
    ):
        assert state.owner.get(_path(state, suffix)).status_code == 200
        assert state.member.get(_path(state, suffix)).status_code == 404
    # A non-numeric organisation id can never match a granted one: the
    # member scope answers 404 before the handler validates the path.
    for suffix in ("/orgs/not-an-org", "/orgs/not-an-org/repos"):
        response = state.member.get(_path(state, suffix))
        assert response.status_code == 404, (suffix, response.text)
    assert _operational_state(state.api) == before


def test_member_project_actions_match_owner(member_state):
    state = member_state
    project = _path(state, f"/projects/{state.project_a}")
    current_config = state.owner.get(project).json()["config"]
    for body in (
        {"name": "Member managed"},
        {"config": current_config},
        {"repo_ids": [APP["id"]]},
        {"status": "paused", "paused_reason": "maintenance"},
        {"status": "active"},
    ):
        response = state.member.patch(project, json=body)
        assert response.status_code == 200, (body, response.text)
        assert response.json() == state.owner.get(project).json()
    assert state.member.post(project + "/sweep").status_code == 202

    running = state.member.post(
        project + "/jobs", json={"kind": "noop", "repo_id": APP["id"]}
    )
    assert running.status_code == 201, running.text
    lease = state.world.runner.claim().json()["job"]
    assert lease["job_id"] == running.json()["id"]
    cancelled = state.member.post(_path(state, f"/jobs/{running.json()['id']}/cancel"))
    assert cancelled.status_code == 200 and cancelled.json()["cancel_requested"]

    terminal = state.member.post(
        project + "/jobs", json={"kind": "noop", "repo_id": APP["id"]}
    )
    assert terminal.status_code == 201
    assert (
        state.member.post(_path(state, f"/jobs/{terminal.json()['id']}/cancel")).json()[
            "state"
        ]
        == "cancelled"
    )
    rerun = state.member.post(_path(state, f"/jobs/{terminal.json()['id']}/rerun"))
    assert rerun.status_code == 201, rerun.text
    assert rerun.json()["project_id"] == state.project_a

    session = state.member.post(project + "/authoring", json={})
    assert session.status_code == 201, session.text
    message = state.member.post(
        project + f"/authoring/{session.json()['id']}/messages",
        json={"content": "Plan the next small improvement."},
    )
    assert message.status_code == 201, message.text
    assert message.json()["message"]["role"] == "person"
    with state.api.db.transaction() as conn:
        audits = conn.execute(
            "SELECT action, tenant_id FROM audit_log "
            "WHERE workspace_id = %s AND detail->>'session_id' = %s "
            "AND action = 'authoring.turn_queued' ORDER BY id",
            (state.world.workspace_id, session.json()["id"]),
        ).fetchall()
    assert [(row["action"], str(row["tenant_id"])) for row in audits] == [
        ("authoring.turn_queued", state.member.me["tenant"]["id"])
    ]

    owner_session = state.owner.post(project + "/authoring", json={})
    assert owner_session.status_code == 201, owner_session.text
    owner_message = state.owner.post(
        project + f"/authoring/{owner_session.json()['id']}/messages",
        json={"content": "Plan an owner-requested improvement."},
    )
    assert owner_message.status_code == 201, owner_message.text
    with state.api.db.transaction() as conn:
        conn.execute(
            "UPDATE jobs SET state = 'failed' WHERE workspace_id = %s AND id = %s",
            (state.world.workspace_id, owner_message.json()["job_id"]),
        )
        conn.execute(
            "UPDATE authoring_sessions SET state = 'failed' "
            "WHERE workspace_id = %s AND id = %s",
            (state.world.workspace_id, owner_session.json()["id"]),
        )
    retry = state.member.post(
        project + f"/authoring/{owner_session.json()['id']}/retry"
    )
    assert retry.status_code == 202, retry.text
    with state.api.db.transaction() as conn:
        audits = conn.execute(
            "SELECT action, tenant_id FROM audit_log "
            "WHERE workspace_id = %s AND detail->>'session_id' = %s "
            "AND action = 'authoring.turn_queued' ORDER BY id",
            (state.world.workspace_id, owner_session.json()["id"]),
        ).fetchall()
    assert [(row["action"], str(row["tenant_id"])) for row in audits] == [
        ("authoring.turn_queued", state.owner.me["tenant"]["id"]),
        ("authoring.turn_queued", state.member.me["tenant"]["id"]),
    ]

    b_project = _path(state, f"/projects/{state.project_b}")
    b_session = state.owner.post(b_project + "/authoring", json={})
    assert b_session.status_code == 201, b_session.text
    before = _operational_state(state.api)
    writes_before = (list(state.api.fake.writes), list(state.api.fake.graphql_writes))
    probes = (
        ("PATCH", b_project, {"name": "forbidden"}),
        ("POST", b_project + "/sweep", {}),
        ("POST", b_project + "/jobs", {"kind": "noop"}),
        ("POST", b_project + "/authoring", {}),
        (
            "POST",
            b_project + f"/authoring/{b_session.json()['id']}/messages",
            {"content": "Do not accept this message."},
        ),
        (
            "POST",
            project + f"/authoring/{b_session.json()['id']}/messages",
            {"content": "Do not accept this message through project A."},
        ),
        ("POST", _path(state, f"/jobs/{state.job_b['id']}/rerun"), {}),
        ("POST", _path(state, f"/jobs/{state.job_b['id']}/cancel"), {}),
    )
    for method, path, body in probes:
        response = state.member.client.request(
            method, path, headers=state.member.headers, json=body
        )
        assert response.status_code == 404, (method, path, response.text)
    assert _operational_state(state.api) == before
    assert (state.api.fake.writes, state.api.fake.graphql_writes) == writes_before


def _route_url(state, template: str) -> str:
    return template.format(
        workspace_id=state.world.workspace_id,
        org_id=ACME["id"],
        project_id=state.project_a,
        runner_id=state.owner.get(_path(state, "/runners")).json()[0]["id"],
        job_id=state.job_a["id"],
        session_id="00000000-0000-4000-8000-000000000000",
        tenant_id=state.member.me["tenant"]["id"],
    )


def test_member_denied_routes_have_no_side_effects(member_state):
    state = member_state
    prefix = "/api/v1/workspaces/{workspace_id}"
    mounted = []
    for route in state.api.app.routes:
        included = getattr(route, "original_router", None)
        mounted.extend(included.routes if included is not None else [route])
    routes = [
        route for route in mounted if getattr(route, "path", "").startswith(prefix)
    ]
    mounted_methods = {
        (method, route.path)
        for route in routes
        for method in getattr(route, "methods", set())
        if method in {"GET", "POST", "PATCH", "PUT", "DELETE"}
    }
    assert mounted_methods >= MEMBER_ROUTES
    assert not member_route_allowed("POST", f"{prefix}/projects")

    before = _operational_state(state.api)
    writes_before = (list(state.api.fake.writes), list(state.api.fake.graphql_writes))
    denied = mounted_methods - MEMBER_ROUTES
    assert denied
    for method, template in sorted(denied):
        response = state.member.client.request(
            method,
            _route_url(state, template),
            headers=state.member.headers,
            json={},
        )
        assert response.status_code == 403, (method, template, response.text)

    board = state.member.patch(
        _path(state, f"/projects/{state.project_a}"), json={"board_number": 2}
    )
    assert board.status_code == 403
    assert state.member.get(_path(state, "/sweeps")).status_code == 403

    sample = _path(state, "/projects")
    assert state.api.anon.get(sample).status_code == 401
    assert (
        state.api.anon.post(sample, headers={"Origin": CONSOLE}, json={}).status_code
        == 403
    )
    assert state.member.client.post(sample, json={}).status_code == 403
    bad_origin = {"Origin": "https://evil.example", "X-CSRF-Token": state.member.csrf}
    assert (
        state.member.client.post(sample, headers=bad_origin, json={}).status_code == 403
    )

    assert _operational_state(state.api) == before
    assert (state.api.fake.writes, state.api.fake.graphql_writes) == writes_before


def test_member_never_carries_org_identity_and_revocation(member_state, monkeypatch):
    state = member_state
    project = _path(state, f"/projects/{state.project_a}")
    config = state.owner.get(project).json()["config"]
    configured = state.owner.patch(
        project,
        json={"config": config | {"scheduler": {"poll_minutes": 15}}},
    )
    assert configured.status_code == 200, configured.text
    verified = []
    recorded = []

    def verified_role(svc, account_id, org_login, user_login):
        verified.append((account_id, org_login, user_login))
        return "admin"

    def record_role(svc, store, account_id, role):
        recorded.append((store.workspace_id, account_id, role))

    monkeypatch.setattr(tenancy, "verified_role", verified_role)
    monkeypatch.setattr(tenancy, "record_role", record_role)
    assert (
        state.member.patch(project, json={"repo_ids": [APP["id"]]}).status_code == 200
    )
    widened = state.member.patch(project, json={"repo_ids": [APP["id"], EXTRA["id"]]})
    assert widened.status_code == 200, widened.text
    repaired = state.member.post(project + "/board/repair")
    assert repaired.status_code == 200, repaired.text
    assert verified == [(ACME["id"], ACME["login"], "alice")] * 2
    assert recorded == [(state.world.workspace_id, ACME["id"], "admin")] * 2
    assert (
        scheduler._owner_login(state.api.app.state.services, state.world.workspace_id)
        == "alice"
    )
    paused = state.owner.patch(
        _path(state, f"/projects/{state.project_b}"),
        json={"status": "paused", "paused_reason": "maintenance"},
    )
    assert paused.status_code == 200, paused.text
    svc = state.api.app.state.services
    scheduler.request_sweep(svc, state.world.workspace_id, state.project_a)
    swept = scheduler.sweep_due(svc)
    assert swept is not None and swept["project"] == state.project_a
    assert verified == [(ACME["id"], ACME["login"], "alice")] * 3
    assert recorded == [(state.world.workspace_id, ACME["id"], "admin")] * 3
    assert all(user_login != "carol" for _, _, user_login in verified)
    assert all(role != "member" for _, _, role in recorded)
    for job in state.owner.get(_path(state, "/jobs")).json():
        if job["kind"] == "reap_worktrees":
            cancelled = state.owner.post(_path(state, f"/jobs/{job['id']}/cancel"))
            assert cancelled.status_code == 200, cancelled.text

    live = state.member.post(
        project + "/jobs", json={"kind": "noop", "repo_id": APP["id"]}
    )
    assert live.status_code == 201, live.text
    lease = state.world.runner.claim().json()["job"]
    assert lease["job_id"] == live.json()["id"]
    scope = _scope(state)
    revoked = False

    async def revoke_on_idle(seconds: float) -> None:
        nonlocal revoked
        assert seconds == v1_console.POLL_SECONDS
        if not revoked:
            revoked = state.members.revoke(
                state.project_a,
                state.member.me["tenant"]["id"],
                actor_tenant_id=state.owner.me["tenant"]["id"],
            )

    monkeypatch.setattr(v1_console.asyncio, "sleep", revoke_on_idle)

    async def open_stream() -> list[str | bytes]:
        iterator = v1_console.job_event_stream(
            live.json()["id"], "1:0", None, scope
        ).body_iterator
        output = [await anext(iterator), await anext(iterator)]
        with pytest.raises(StopAsyncIteration):
            await anext(iterator)
        return output

    output = asyncio.run(open_stream())
    rendered = "".join(
        part.decode() if isinstance(part, bytes) else part for part in output
    )
    assert revoked
    assert "event: end" in rendered and "access_revoked" in rendered
    assert "event: job-event" not in rendered
    assert state.member.get(project).status_code == 404
