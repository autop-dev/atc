"""US3: Viewer dashboard authorization without workspace owner authority."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from atc import scheduler
from atc.api.workspace_permissions import (
    VIEWER_DASHBOARD_GET_ROUTES,
    viewer_dashboard_read_allowed,
)
from atc.store.workspace_access import WorkspaceAccessStore
from tests.conftest import requires_db
from tests.harness import CANARIES, CONSOLE
from tests.world import ACME, APP, CONTROL, World

pytestmark = requires_db


@pytest.fixture
def shared(api):
    world = World(api)
    api.fake.add_user("bob", 43)
    api.fake.add_user("mallory", 66)
    viewer = api.sign_in("bob")
    unrelated = api.sign_in("mallory")
    access = WorkspaceAccessStore(api.db)
    assert access.grant_viewer(
        world.workspace_id,
        viewer.me["tenant"]["id"],
        owner_github_user_id=42,
        operator="acceptance-test",
        reason="US3 dashboard authorization",
    )
    created = world.create("noop")
    assert (
        world.who.post(world.who.ws(f"/jobs/{created['id']}/cancel")).status_code == 200
    )
    runner_id = world.who.get(world.who.ws("/runners")).json()[0]["id"]
    return SimpleNamespace(
        api=api,
        world=world,
        owner=world.who,
        viewer=viewer,
        unrelated=unrelated,
        access=access,
        job_id=created["id"],
        runner_id=runner_id,
    )


def _shared_path(state, suffix: str = "") -> str:
    return f"/api/v1/workspaces/{state.world.workspace_id}{suffix}"


def _operational_state(api) -> tuple[str, ...]:
    tables = (
        "workspaces",
        "workspace_orgs",
        "projects",
        "project_runtime_state",
        "runners",
        "jobs",
        "authoring_sessions",
    )
    with api.db.transaction() as conn:
        return tuple(
            str(conn.execute(f"SELECT * FROM {table} ORDER BY 1").fetchall())
            for table in tables
        )


def _route_url(state, template: str) -> str:
    return template.format(
        workspace_id=state.world.workspace_id,
        org_id=ACME["id"],
        project_id=state.world.project,
        runner_id=state.runner_id,
        job_id=state.job_id,
        session_id="00000000-0000-4000-8000-000000000000",
        tenant_id=state.viewer.me["tenant"]["id"],
    )


def test_dashboard_route_matrix_and_workspace_roles(shared):
    state = shared
    owner_me = state.owner.get("/api/v1/me").json()
    viewer_me = state.viewer.get("/api/v1/me").json()
    unrelated_me = state.unrelated.get("/api/v1/me").json()

    assert [(w["role"], w["is_default"]) for w in owner_me["workspaces"]] == [
        ("owner", True)
    ]
    assert [(w["role"], w["is_default"]) for w in viewer_me["workspaces"]] == [
        ("owner", True),
        ("viewer", False),
    ]
    assert [(w["role"], w["is_default"]) for w in unrelated_me["workspaces"]] == [
        ("owner", True)
    ]
    assert state.owner.get("/api/v1/workspaces").json() == owner_me["workspaces"]
    assert state.viewer.get("/api/v1/workspaces").json() == viewer_me["workspaces"]
    assert (
        state.unrelated.get("/api/v1/workspaces").json() == unrelated_me["workspaces"]
    )

    renamed = state.owner.patch(
        _shared_path(state), json={"name": "Alice control plane"}
    )
    assert renamed.status_code == 200
    assert renamed.json()["role"] == "owner"
    assert renamed.json()["is_default"] is True
    viewer_workspace = state.viewer.get(_shared_path(state))
    assert viewer_workspace.status_code == 200
    assert viewer_workspace.json() == {
        "id": state.world.workspace_id,
        "name": "Alice control plane",
        "is_default": False,
        "role": "viewer",
    }

    suffixes = (
        "/orgs",
        f"/orgs/{ACME['id']}",
        f"/orgs/{ACME['id']}/repos",
        "/projects",
        f"/projects/{state.world.project}",
        f"/projects/{state.world.project}/routing",
        f"/projects/{state.world.project}/board",
        f"/projects/{state.world.project}/board/health",
        f"/projects/{state.world.project}/queue",
        f"/projects/{state.world.project}/pulls",
        f"/projects/{state.world.project}/sweeps",
        "/runners",
        f"/runners/{state.runner_id}",
        "/jobs",
        f"/jobs/{state.job_id}",
        f"/jobs/{state.job_id}/events",
        f"/jobs/{state.job_id}/events/stream",
        "/sweeps",
        "/escalations",
    )
    # Both comparisons should observe the same cache state.
    assert (
        state.owner.get(
            _shared_path(state, f"/projects/{state.world.project}/board")
        ).status_code
        == 200
    )
    for suffix in suffixes:
        path = _shared_path(state, suffix)
        owner = state.owner.get(path)
        viewer = state.viewer.get(path)
        assert viewer.status_code == owner.status_code == 200, (suffix, viewer.text)
        if suffix == f"/jobs/{state.job_id}":
            owner_body, viewer_body = owner.json(), viewer.json()
            owner_body["timing"].pop("as_of")
            viewer_body["timing"].pop("as_of")
            assert viewer_body == owner_body
        else:
            assert viewer.content == owner.content, suffix
        assert not any(value.encode() in viewer.content for value in CANARIES.values())

    assert state.unrelated.get(_shared_path(state, "/projects")).status_code == 404
    assert (
        state.viewer.get(
            state.viewer.ws(f"/projects/{state.world.project}")
        ).status_code
        == 404
    )


def test_every_write_and_unlisted_read_denied(shared):
    state = shared
    prefix = "/api/v1/workspaces/{workspace_id}"
    mounted = []
    for route in state.api.app.routes:
        included = getattr(route, "original_router", None)
        mounted.extend(included.routes if included is not None else [route])
    routes = [
        route for route in mounted if getattr(route, "path", "").startswith(prefix)
    ]
    mounted_gets = {
        route.path for route in routes if "GET" in (getattr(route, "methods", set()))
    }
    assert mounted_gets >= VIEWER_DASHBOARD_GET_ROUTES
    assert mounted_gets - VIEWER_DASHBOARD_GET_ROUTES == {
        f"{prefix}/authoring",
        f"{prefix}/org-candidates",
        f"{prefix}/org-candidates/{{org_id}}/installations",
        f"{prefix}/runners/{{runner_id}}/load",
        f"{prefix}/projects/{{project_id}}/members",
        f"{prefix}/projects/{{project_id}}/runners",
        f"{prefix}/projects/{{project_id}}/setup-facts",
        f"{prefix}/projects/{{project_id}}/authoring",
        f"{prefix}/projects/{{project_id}}/authoring/{{session_id}}",
    }
    assert not viewer_dashboard_read_allowed("PUT", f"{prefix}/projects")

    before = _operational_state(state.api)
    writes_before = list(state.api.fake.writes)
    graphql_before = list(state.api.fake.graphql_writes)
    unsafe = {
        (method, route.path)
        for route in routes
        for method in getattr(route, "methods", set())
        if method in {"POST", "PATCH", "PUT", "DELETE"}
    }
    assert unsafe
    for method, template in sorted(unsafe):
        response = state.viewer.client.request(
            method,
            _route_url(state, template),
            headers=state.viewer.headers,
            json={},
        )
        assert response.status_code == 403, (method, template, response.text)

    for template in sorted(mounted_gets - VIEWER_DASHBOARD_GET_ROUTES):
        response = state.viewer.get(_route_url(state, template))
        assert response.status_code == 403, (template, response.text)

    # Existing request guards run before workspace authorization and handlers.
    sample = _shared_path(state, "/projects")
    assert state.api.anon.get(sample).status_code == 401
    assert (
        state.api.anon.post(sample, headers={"Origin": CONSOLE}, json={}).status_code
        == 403
    )
    assert state.viewer.client.post(sample, json={}).status_code == 403
    bad_origin = {"Origin": "https://evil.example", "X-CSRF-Token": state.viewer.csrf}
    assert (
        state.viewer.client.post(sample, headers=bad_origin, json={}).status_code == 403
    )

    assert _operational_state(state.api) == before
    assert state.api.fake.writes == writes_before
    assert state.api.fake.graphql_writes == graphql_before


def test_owner_oauth_webhooks_and_sweeps_unchanged(shared):
    state = shared
    with state.api.db.transaction() as conn:
        owner_org = dict(
            conn.execute(
                "SELECT w.tenant_id, o.role FROM workspace_orgs o "
                "JOIN workspaces w ON w.id = o.workspace_id "
                "WHERE o.workspace_id = %s AND o.account_id = %s",
                (state.world.workspace_id, ACME["id"]),
            ).fetchone()
        )

    # Viewer OAuth operates on Bob's owned default workspace, never Alice's.
    again = state.api.sign_in("bob")
    assert [w["role"] for w in again.me["workspaces"]] == ["owner", "viewer"]
    owner_again = state.api.sign_in("alice")
    assert [w["role"] for w in owner_again.me["workspaces"]] == ["owner"]
    webhook = state.api.install(
        "coder",
        8811,
        ACME,
        [APP, CONTROL],
        sender=state.api.fake.users["bob"],
    )
    assert webhook.status_code == 200

    verified = state.owner.post(_shared_path(state, f"/orgs/{ACME['id']}/verify"))
    assert verified.status_code == 200
    assert verified.json()["role"] == "admin"
    assert (
        state.owner.post(
            _shared_path(state, f"/projects/{state.world.project}/sweep")
        ).status_code
        == 202
    )
    assert (
        scheduler._owner_login(state.api.app.state.services, state.world.workspace_id)
        == "alice"
    )

    with state.api.db.transaction() as conn:
        after = dict(
            conn.execute(
                "SELECT w.tenant_id, o.role FROM workspace_orgs o "
                "JOIN workspaces w ON w.id = o.workspace_id "
                "WHERE o.workspace_id = %s AND o.account_id = %s",
                (state.world.workspace_id, ACME["id"]),
            ).fetchone()
        )
        viewer_links = conn.execute(
            "SELECT count(*) AS n FROM workspace_orgs o "
            "JOIN workspaces w ON w.id = o.workspace_id "
            "JOIN tenants t ON t.id = w.tenant_id WHERE t.login = 'bob'"
        ).fetchone()["n"]
    assert after == owner_org
    assert viewer_links == 0


def test_revocation_logout_and_own_account_deletion(shared):
    state = shared
    viewer_id = state.viewer.me["tenant"]["id"]
    viewer_workspace_id = state.viewer.workspace_id
    assert state.access.revoke_viewer(
        state.world.workspace_id,
        viewer_id,
        owner_github_user_id=42,
        operator="acceptance-test",
        reason="S3.4 immediate revocation",
    )
    assert state.viewer.get(_shared_path(state)).status_code == 404
    assert [w["id"] for w in state.viewer.get("/api/v1/me").json()["workspaces"]] == [
        viewer_workspace_id
    ]
    assert state.viewer.post("/api/v1/session/logout").status_code == 204
    assert state.viewer.get("/api/v1/me").status_code == 401

    viewer = state.api.sign_in("bob")
    assert state.access.grant_viewer(
        state.world.workspace_id,
        viewer.me["tenant"]["id"],
        owner_github_user_id=42,
        operator="acceptance-test",
        reason="S3.4 account deletion",
    )
    assert viewer.delete("/api/v1/me", json={"confirm_login": "bob"}).status_code == 204

    with state.api.db.transaction() as conn:
        owner_workspace = conn.execute(
            "SELECT tenant_id FROM workspaces WHERE id = %s",
            (state.world.workspace_id,),
        ).fetchone()
        viewer_workspace = conn.execute(
            "SELECT 1 FROM workspaces WHERE id = %s", (viewer_workspace_id,)
        ).fetchone()
        grant = conn.execute(
            "SELECT 1 FROM workspace_viewers WHERE workspace_id = %s",
            (state.world.workspace_id,),
        ).fetchone()
    assert str(owner_workspace["tenant_id"]) == state.owner.me["tenant"]["id"]
    assert viewer_workspace is None
    assert grant is None
    assert state.owner.get(_shared_path(state)).status_code == 200
