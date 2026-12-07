"""Control spec 061 US4: owner-managed project membership routes."""

from __future__ import annotations

import json
from pathlib import Path

from atc.api.deps import PROTECTED_ADMIN_GITHUB_USER_ID
from atc.store import IdentityStore
from atc.store.admissions import AdmissionStore
from atc.store.project_members import ProjectMemberStore
from atc.store.workspace_access import WorkspaceAccessStore
from tests import factories
from tests.conftest import requires_db
from tests.harness import CONSOLE

pytestmark = requires_db
ADMIN_LOGIN = "givip"


def _project(api, session, account_id: int, login: str):
    repo = factories.repo(account_id, f"{login}/app")
    factories.linked_org(api.db, session.workspace_id, account_id, login, [repo])
    return factories.project(api.db, session.workspace_id, account_id, [repo["id"]])


def _admit(api, admin, login: str, github_user_id: int):
    api.fake.add_user(login, github_user_id)
    IdentityStore(api.db).waitlist(
        github_user_id=github_user_id,
        login=login,
        name=f"{login.title()} Name",
        avatar_url=f"https://avatars.example/{github_user_id}",
    )
    return (
        AdmissionStore(api.db)
        .admit(github_user_id, admin_tenant_id=admin.me["tenant"]["id"])
        .tenant
    )


def _base(workspace_id: str, project_id: str) -> str:
    return f"/api/v1/workspaces/{workspace_id}/projects/{project_id}/members"


def _member_audits(api):
    with api.db.transaction() as conn:
        return conn.execute(
            "SELECT action, tenant_id, detail FROM audit_log "
            "WHERE action LIKE 'project.member.%%' ORDER BY id"
        ).fetchall()


def test_members_and_candidates_listing(api):
    for login, github_user_id in (
        (ADMIN_LOGIN, PROTECTED_ADMIN_GITHUB_USER_ID),
        ("other", 8),
        ("viewer", 9),
    ):
        api.fake.add_user(login, github_user_id)
    owner = api.sign_in(ADMIN_LOGIN, link_orgs=False)
    other = api.sign_in("other", link_orgs=False)
    viewer = api.sign_in("viewer", link_orgs=False)
    project = _project(api, owner, 700, "acme")
    other_project = _project(api, other, 800, "other")
    carol = _admit(api, owner, "carol", 71)
    dave = _admit(api, owner, "dave", 72)
    members = ProjectMemberStore(api.db, owner.workspace_id)
    assert members.grant(project.id, carol.id, actor_tenant_id=owner.me["tenant"]["id"])
    carol_session = api.sign_in("carol", link_orgs=False)
    assert WorkspaceAccessStore(api.db).grant_viewer(
        owner.workspace_id,
        viewer.me["tenant"]["id"],
        owner_github_user_id=PROTECTED_ADMIN_GITHUB_USER_ID,
        operator="acceptance-test",
        reason="read only",
    )

    response = owner.get(_base(owner.workspace_id, project.id))
    assert response.status_code == 200
    body = response.json()
    assert body["members"] == [
        {
            "tenant_id": carol.id,
            "github_user_id": 71,
            "login": "carol",
            "name": "Carol",
            "avatar_url": None,
            "granted_at": body["members"][0]["granted_at"],
        }
    ]
    assert body["candidates"] == [
        {
            "tenant_id": carol.id,
            "github_user_id": 71,
            "login": "carol",
            "name": "Carol",
            "avatar_url": None,
            "member": True,
        },
        {
            "tenant_id": dave.id,
            "github_user_id": 72,
            "login": "dave",
            "name": "Dave Name",
            "avatar_url": "https://avatars.example/72",
            "member": False,
        },
    ]
    assert other.get(_base(other.workspace_id, other_project.id)).json() == {
        "members": [],
        "candidates": [],
    }
    for denied in (carol_session, viewer):
        response = denied.get(_base(owner.workspace_id, project.id))
        assert response.status_code == 403
    assert owner.get(_base(owner.workspace_id, other_project.id)).status_code == 404


def test_add_member_created_unchanged_and_refusals(api):
    for login, github_user_id in (
        (ADMIN_LOGIN, PROTECTED_ADMIN_GITHUB_USER_ID),
        ("viewer", 9),
        ("stranger", 10),
    ):
        api.fake.add_user(login, github_user_id)
    owner = api.sign_in(ADMIN_LOGIN, link_orgs=False)
    viewer = api.sign_in("viewer", link_orgs=False)
    api.sign_in("stranger", link_orgs=False)
    project = _project(api, owner, 700, "acme")
    dave = _admit(api, owner, "dave", 72)
    _admit(api, owner, "viewer", 9)
    assert WorkspaceAccessStore(api.db).grant_viewer(
        owner.workspace_id,
        viewer.me["tenant"]["id"],
        owner_github_user_id=PROTECTED_ADMIN_GITHUB_USER_ID,
        operator="acceptance-test",
        reason="read only",
    )
    path = _base(owner.workspace_id, project.id)

    created = owner.post(path, json={"github_user_id": 72})
    assert created.status_code == 201
    assert created.json()["tenant_id"] == dave.id
    assert set(created.json()) == {
        "tenant_id",
        "github_user_id",
        "login",
        "name",
        "avatar_url",
        "granted_at",
        "unchanged",
    }
    assert created.json()["unchanged"] is False
    unchanged = owner.post(path, json={"github_user_id": 72})
    assert unchanged.status_code == 200
    assert unchanged.json() == {**created.json(), "unchanged": True}
    assert [row["action"] for row in _member_audits(api)] == ["project.member.granted"]

    before = _member_audits(api)
    for github_user_id, status, detail in (
        (10, 404, "not found"),
        (9, 409, "remove Viewer access first"),
        (
            PROTECTED_ADMIN_GITHUB_USER_ID,
            409,
            "the workspace owner is always a member",
        ),
    ):
        refused = owner.post(path, json={"github_user_id": github_user_id})
        assert refused.status_code == status
        assert refused.json() == {"detail": detail}
        assert _member_audits(api) == before
        current = ProjectMemberStore(api.db, owner.workspace_id).members(project.id)
        assert [row["tenant_id"] for row in current] == [dave.id]


def test_remove_member_idempotent_and_access_ends(api):
    api.fake.add_user(ADMIN_LOGIN, PROTECTED_ADMIN_GITHUB_USER_ID)
    owner = api.sign_in(ADMIN_LOGIN, link_orgs=False)
    project = _project(api, owner, 700, "acme")
    dave = _admit(api, owner, "dave", 72)
    members = ProjectMemberStore(api.db, owner.workspace_id)
    assert members.grant(project.id, dave.id, actor_tenant_id=owner.me["tenant"]["id"])
    dave_session = api.sign_in("dave", link_orgs=False)
    assert any(
        row["id"] == owner.workspace_id
        for row in dave_session.get("/api/v1/me").json()["workspaces"]
    )
    path = f"{_base(owner.workspace_id, project.id)}/{dave.id}"

    assert owner.delete(path).status_code == 204
    assert owner.delete(path).status_code == 204
    assert (
        owner.delete(f"{_base(owner.workspace_id, project.id)}/not-a-uuid").status_code
        == 404
    )
    assert [row["action"] for row in _member_audits(api)] == [
        "project.member.granted",
        "project.member.revoked",
    ]
    assert (
        dave_session.get(
            f"/api/v1/workspaces/{owner.workspace_id}/projects/{project.id}"
        ).status_code
        == 404
    )
    assert all(
        row["id"] != owner.workspace_id
        for row in dave_session.get("/api/v1/me").json()["workspaces"]
    )


def test_members_routes_guards_and_snapshot(api):
    api.fake.add_user(ADMIN_LOGIN, PROTECTED_ADMIN_GITHUB_USER_ID)
    owner = api.sign_in(ADMIN_LOGIN, link_orgs=False)
    project = _project(api, owner, 700, "acme")
    dave = _admit(api, owner, "dave", 72)
    path = _base(owner.workspace_id, project.id)

    refused_post = owner.client.post(path, json={"github_user_id": 72})
    assert refused_post.status_code == 403
    refused_delete = owner.client.request(
        "DELETE",
        f"{path}/{dave.id}",
        headers={"Origin": CONSOLE},
    )
    assert refused_delete.status_code == 403
    assert ProjectMemberStore(api.db, owner.workspace_id).members(project.id) == []
    assert _member_audits(api) == []

    paths = json.loads(
        (Path(__file__).resolve().parents[1] / "openapi.json").read_text()
    )["paths"]
    template = "/api/v1/workspaces/{workspace_id}/projects/{project_id}/members"
    assert set(paths[template]) == {"get", "post"}
    assert set(paths[template + "/{tenant_id}"]) == {"delete"}
    assert "/api/v1/admin/waitlist" in paths
    assert "/api/v1/admin/waitlist/{github_user_id}/grant" in paths
