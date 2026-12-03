"""Control spec 061 US10: project runner console routes."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from types import SimpleNamespace

from atc.api.workspace_permissions import MEMBER_ROUTES
from atc.store.project_members import ProjectMemberStore
from atc.store.project_runners import ProjectRunnerStore
from atc.store.runners import RunnerStore
from atc.store.workspace_access import WorkspaceAccessStore
from tests import factories
from tests.conftest import requires_db
from tests.harness import CONSOLE

pytestmark = requires_db


def _runner(
    api,
    workspace_id: str,
    name: str,
    *,
    policy: dict | None = None,
    repos: tuple[str, ...] = (),
    runtimes: tuple[str, ...] = ("codex",),
):
    store = RunnerStore(api.db, workspace_id)
    runner = store.create(
        name,
        policy=policy or {},
        max_concurrent_jobs=2,
        enrollment_hash=hashlib.sha256(f"{workspace_id}:{name}".encode()).hexdigest(),
    )
    store.register(
        runner.id,
        os="linux",
        arch="arm64",
        protocol=18,
        build_tag="v-test",
        labels=["self-hosted"],
        max_concurrent_jobs=2,
        repos_ready=repos,
        runtimes_ready=runtimes,
        execution="native",
        helper=True,
    )
    return store.runner(runner.id)


def _base(state, project_id: str | None = None) -> str:
    return (
        f"/api/v1/workspaces/{state.owner.workspace_id}/projects/"
        f"{project_id or state.project_a.id}/runners"
    )


def _runner_audits(api):
    with api.db.transaction() as conn:
        return conn.execute(
            "SELECT action, tenant_id, detail FROM audit_log "
            "WHERE action LIKE 'project.runner.%%' ORDER BY id"
        ).fetchall()


def _attachment_counts(api, workspace_id: str) -> tuple[int, int]:
    with api.db.transaction() as conn:
        attachments = conn.execute(
            "SELECT count(*) AS n FROM project_runners WHERE workspace_id = %s",
            (workspace_id,),
        ).fetchone()["n"]
        shadows = conn.execute(
            "SELECT count(*) AS n FROM runners WHERE workspace_id = %s "
            "AND source_runner_id IS NOT NULL",
            (workspace_id,),
        ).fetchone()["n"]
    return attachments, shadows


def _state(api):
    for login, github_user_id in (
        ("example-user", 7),
        ("carol", 8),
        ("dave", 9),
        ("viewer", 10),
    ):
        api.fake.add_user(login, github_user_id)
    owner = api.sign_in("example-user", link_orgs=False)
    carol = api.sign_in("carol", link_orgs=False)
    dave = api.sign_in("dave", link_orgs=False)
    viewer = api.sign_in("viewer", link_orgs=False)

    repo_a = factories.repo(7401, "acme/a")
    repo_b = factories.repo(7402, "acme/b")
    control = factories.repo(7403, "acme/control")
    factories.linked_org(
        api.db,
        owner.workspace_id,
        7400,
        "acme",
        [repo_a, repo_b, control],
    )
    project_a = factories.project(
        api.db,
        owner.workspace_id,
        7400,
        [repo_a["id"]],
        slug="a",
        control_repo_id=control["id"],
    )
    project_b = factories.project(
        api.db,
        owner.workspace_id,
        7400,
        [repo_b["id"]],
        slug="b",
        control_repo_id=control["id"],
    )
    owner_tenant_id = owner.me["tenant"]["id"]
    carol_tenant_id = carol.me["tenant"]["id"]
    assert ProjectMemberStore(api.db, owner.workspace_id).grant(
        project_a.id,
        carol_tenant_id,
        actor_tenant_id=owner_tenant_id,
    )
    assert WorkspaceAccessStore(api.db).grant_viewer(
        owner.workspace_id,
        viewer.me["tenant"]["id"],
        owner_github_user_id=7,
        operator="acceptance-test",
        reason="read only",
    )

    studio = _runner(
        api,
        owner.workspace_id,
        "studio",
        policy={"repo_ids": [repo_a["id"]]},
        repos=(repo_a["full_name"],),
        runtimes=("claude", "codex"),
    )
    _runner(
        api,
        owner.workspace_id,
        "lab",
        policy={"repo_ids": [repo_b["id"]]},
        repos=(repo_b["full_name"],),
    )
    macmini = _runner(api, carol.workspace_id, "macmini")
    laptop = _runner(api, carol.workspace_id, "laptop", runtimes=("claude",))
    stranger = _runner(api, dave.workspace_id, "stranger")
    return SimpleNamespace(
        api=api,
        owner=owner,
        carol=carol,
        dave=dave,
        viewer=viewer,
        owner_tenant_id=owner_tenant_id,
        carol_tenant_id=carol_tenant_id,
        project_a=project_a,
        project_b=project_b,
        studio=studio,
        macmini=macmini,
        laptop=laptop,
        stranger=stranger,
    )


def test_serving_runners_listing_fields_and_roles(api):
    state = _state(api)
    ProjectRunnerStore(api.db, state.owner.workspace_id).attach(
        state.project_a.id,
        state.carol.workspace_id,
        state.macmini.id,
        actor_tenant_id=state.carol_tenant_id,
    )

    owner_response = state.owner.get(_base(state))
    member_response = state.carol.get(_base(state))
    assert owner_response.status_code == member_response.status_code == 200
    owner_body = owner_response.json()
    member_body = member_response.json()
    assert [row["name"] for row in owner_body] == ["studio", "carol/macmini"]
    assert owner_body == [
        {**owner_body[0], "mine": True},
        {**owner_body[1], "mine": False},
    ]
    assert member_body == [
        {**owner_body[0], "mine": False},
        {**owner_body[1], "mine": True},
    ]
    fields = {
        "runner_id",
        "name",
        "status",
        "runtimes",
        "tools",
        "last_seen_at",
        "attached",
        "mine",
        "project_max_jobs",
        "runner_max_jobs",
        "owner",
    }
    assert all(set(row) == fields for row in owner_body)
    assert all(set(row["owner"]) == {"login", "avatar_url"} for row in owner_body)
    assert owner_body[0]["runner_id"] == state.studio.id
    assert owner_body[0]["owner"]["login"] == "example-user"
    assert owner_body[0]["attached"] is False
    assert owner_body[0]["runtimes"] == ["claude", "codex"]
    assert owner_body[0]["project_max_jobs"] is None
    assert owner_body[0]["runner_max_jobs"] == 2
    assert owner_body[1]["runner_id"] == state.macmini.id
    assert owner_body[1]["owner"]["login"] == "carol"
    assert owner_body[1]["attached"] is True
    assert owner_body[1]["project_max_jobs"] is None
    assert owner_body[1]["runner_max_jobs"] == 2
    assert state.viewer.get(_base(state)).status_code == 403
    assert state.carol.get(_base(state, state.project_b.id)).status_code == 404


def test_attach_created_unchanged_and_refusals(api):
    state = _state(api)
    path = _base(state)
    macmini = {
        "workspace_id": state.carol.workspace_id,
        "runner_id": state.macmini.id,
    }

    created = state.carol.post(path, json=macmini)
    assert created.status_code == 201
    assert created.json()["runner_id"] == state.macmini.id
    assert created.json()["attached"] is created.json()["mine"] is True
    unchanged = state.carol.post(path, json=macmini)
    assert unchanged.status_code == 200
    assert unchanged.json() == created.json()
    second = state.carol.post(
        path,
        json={
            "workspace_id": state.carol.workspace_id,
            "runner_id": state.laptop.id,
        },
    )
    assert second.status_code == 201

    before = (_attachment_counts(api, state.owner.workspace_id), _runner_audits(api))
    refused = state.dave.post(
        path,
        json={
            "workspace_id": state.dave.workspace_id,
            "runner_id": state.stranger.id,
        },
    )
    assert refused.status_code == 404
    own_runner = state.owner.post(
        path,
        json={
            "workspace_id": state.owner.workspace_id,
            "runner_id": state.studio.id,
        },
    )
    assert own_runner.status_code == 409
    assert own_runner.json() == {
        "detail": "your runners serve this project through their policy"
    }
    assert (
        _attachment_counts(api, state.owner.workspace_id),
        _runner_audits(api),
    ) == before
    assert [row["action"] for row in _runner_audits(api)] == [
        "project.runner.attached",
        "project.runner.attached",
    ]


def test_detach_by_owner_and_runner_owner_idempotent(api):
    state = _state(api)
    store = ProjectRunnerStore(api.db, state.owner.workspace_id)
    for runner in (state.macmini, state.laptop):
        store.attach(
            state.project_a.id,
            state.carol.workspace_id,
            runner.id,
            actor_tenant_id=state.carol_tenant_id,
        )
    initial_audits = len(_runner_audits(api))

    assert state.owner.delete(f"{_base(state)}/{state.macmini.id}").status_code == 204
    assert state.carol.delete(f"{_base(state)}/{state.laptop.id}").status_code == 204
    assert state.dave.delete(f"{_base(state)}/{state.macmini.id}").status_code == 404
    assert state.owner.delete(f"{_base(state)}/{state.macmini.id}").status_code == 204
    assert state.owner.delete(f"{_base(state)}/not-a-uuid").status_code == 404
    detached = _runner_audits(api)[initial_audits:]
    assert [row["action"] for row in detached] == [
        "project.runner.detached",
        "project.runner.detached",
    ]
    assert [str(row["tenant_id"]) for row in detached] == [
        state.owner_tenant_id,
        state.carol_tenant_id,
    ]
    assert _attachment_counts(api, state.owner.workspace_id) == (0, 0)
    body = state.carol.get(_base(state)).json()
    assert all(not row["attached"] for row in body)
    assert all(row["owner"]["login"] != "carol" for row in body)


def test_owner_sets_limit_and_list_shows_it_with_audit(api):
    state = _state(api)
    path = f"{_base(state)}/{state.studio.id}"

    response = state.owner.patch(path, json={"project_max_jobs": 1})
    assert response.status_code == 200
    assert response.json()["project_max_jobs"] == 1
    assert response.json()["runner_max_jobs"] == 2
    listed = state.owner.get(_base(state)).json()
    assert listed[0]["project_max_jobs"] == 1

    # Repeating the same value is still an audited set request.
    assert state.owner.patch(path, json={"project_max_jobs": 1}).status_code == 200
    audits = _runner_audits(api)
    assert [row["action"] for row in audits] == [
        "project.runner.limit_set",
        "project.runner.limit_set",
    ]
    assert all(str(row["tenant_id"]) == state.owner_tenant_id for row in audits)
    assert audits[0]["detail"] == {
        "project_id": state.project_a.id,
        "runner_workspace_id": state.owner.workspace_id,
        "runner_id": state.studio.id,
        "old": None,
        "new": 1,
    }
    assert audits[1]["detail"] == {**audits[0]["detail"], "old": 1}


def test_null_clears_limit(api):
    state = _state(api)
    path = f"{_base(state)}/{state.studio.id}"
    assert state.owner.patch(path, json={"project_max_jobs": 2}).status_code == 200

    cleared = state.owner.patch(path, json={"project_max_jobs": None})
    assert cleared.status_code == 200
    assert cleared.json()["project_max_jobs"] is None
    cleared_again = state.owner.patch(path, json={"project_max_jobs": None})
    assert cleared_again.status_code == 200
    assert cleared_again.json()["project_max_jobs"] is None
    assert state.owner.get(_base(state)).json()[0]["project_max_jobs"] is None
    audits = _runner_audits(api)
    assert [row["detail"]["old"] for row in audits] == [None, 2, None]
    assert [row["detail"]["new"] for row in audits] == [2, None, None]


def test_invalid_limit_is_422_without_state_or_audit_change(api):
    state = _state(api)
    path = f"{_base(state)}/{state.studio.id}"
    assert state.owner.patch(path, json={"project_max_jobs": 2}).status_code == 200
    audits_before = _runner_audits(api)

    for value in (0, 17, 1.5, True, "1"):
        assert (
            state.owner.patch(path, json={"project_max_jobs": value}).status_code == 422
        )
    assert state.owner.get(_base(state)).json()[0]["project_max_jobs"] == 2
    assert _runner_audits(api) == audits_before


def test_member_and_viewer_get_403(api):
    state = _state(api)
    path = f"{_base(state)}/{state.studio.id}"

    assert state.carol.patch(path, json={"project_max_jobs": 1}).status_code == 403
    assert state.viewer.patch(path, json={"project_max_jobs": 1}).status_code == 403
    assert _runner_audits(api) == []


def test_foreign_or_unserving_runner_is_404(api):
    state = _state(api)

    assert (
        state.owner.patch(
            f"{_base(state)}/{state.stranger.id}", json={"project_max_jobs": 1}
        ).status_code
        == 404
    )
    assert (
        state.owner.patch(
            f"{_base(state, state.project_b.id)}/{state.studio.id}",
            json={"project_max_jobs": 1},
        ).status_code
        == 404
    )
    assert _runner_audits(api) == []


def test_reattach_starts_unlimited(api):
    state = _state(api)
    body = {
        "workspace_id": state.carol.workspace_id,
        "runner_id": state.macmini.id,
    }
    assert state.carol.post(_base(state), json=body).status_code == 201
    path = f"{_base(state)}/{state.macmini.id}"
    assert state.owner.patch(path, json={"project_max_jobs": 1}).status_code == 200
    assert state.owner.delete(path).status_code == 204

    reattached = state.carol.post(_base(state), json=body)
    assert reattached.status_code == 201
    assert reattached.json()["project_max_jobs"] is None
    assert reattached.json()["runner_max_jobs"] == 2


def test_project_runners_routes_policy_csrf_and_snapshot(api):
    state = _state(api)
    base = _base(state)
    template = "/api/v1/workspaces/{workspace_id}/projects/{project_id}/runners"
    assert {
        ("GET", template),
        ("POST", template),
        ("DELETE", template + "/{runner_id}"),
    } <= MEMBER_ROUTES

    body = {
        "workspace_id": state.carol.workspace_id,
        "runner_id": state.macmini.id,
    }
    before = (
        _attachment_counts(api, state.owner.workspace_id),
        _runner_audits(api),
    )
    assert state.carol.client.post(base, json=body).status_code == 403
    assert (
        state.carol.client.request(
            "DELETE",
            f"{base}/{state.macmini.id}",
            headers={"Origin": CONSOLE},
        ).status_code
        == 403
    )
    bad_origin = {
        "Origin": "https://evil.example",
        "X-CSRF-Token": state.carol.csrf,
    }
    assert (
        state.carol.client.post(base, json=body, headers=bad_origin).status_code == 403
    )
    assert (
        state.carol.client.request(
            "DELETE",
            f"{base}/{state.macmini.id}",
            headers=bad_origin,
        ).status_code
        == 403
    )
    assert (
        _attachment_counts(api, state.owner.workspace_id),
        _runner_audits(api),
    ) == before
    for method, path in (
        (state.viewer.get, base),
        (state.viewer.post, base),
        (state.viewer.delete, f"{base}/{state.macmini.id}"),
    ):
        kwargs = {"json": body} if method == state.viewer.post else {}
        assert method(path, **kwargs).status_code == 403

    paths = json.loads(
        (Path(__file__).resolve().parents[1] / "openapi.json").read_text()
    )["paths"]
    assert set(paths[template]) == {"get", "post"}
    assert set(paths[template + "/{runner_id}"]) == {"delete", "patch"}
