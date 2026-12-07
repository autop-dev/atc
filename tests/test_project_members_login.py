"""Control spec 076 US1: any project owner adds an admitted account by login."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from atc.api.deps import PROTECTED_ADMIN_GITHUB_USER_ID
from atc.db import NotFound
from atc.store import IdentityStore
from atc.store.project_members import ProjectMemberStore
from atc.store.workspace_access import WorkspaceAccessStore
from tests.conftest import requires_db
from tests.test_project_members_api import _admit, _base, _member_audits, _project

pytestmark = requires_db
ADMIN_LOGIN = "givip"


def _world(api):
    """The platform admin admits carol; `other` admitted nobody."""
    for login, github_user_id in (
        (ADMIN_LOGIN, PROTECTED_ADMIN_GITHUB_USER_ID),
        ("other", 8),
        ("viewer", 9),
    ):
        api.fake.add_user(login, github_user_id)
    admin = api.sign_in(ADMIN_LOGIN, link_orgs=False)
    other = api.sign_in("other", link_orgs=False)
    viewer = api.sign_in("viewer", link_orgs=False)
    project = _project(api, other, 800, "other")
    carol = _admit(api, admin, "carol", 71)
    return admin, other, viewer, project, carol


def test_a_non_admin_owner_adds_an_account_someone_else_admitted(api):
    _, other, _, project, carol = _world(api)
    path = _base(other.workspace_id, project.id)
    # The legacy list stays owner-admitted only: `other` admitted nobody.
    assert other.get(path).json()["candidates"] == []
    assert other.post(path, json={"github_user_id": 71}).status_code == 404

    created = other.post(path, json={"login": "  CaRoL "})
    assert created.status_code == 201
    assert created.json()["tenant_id"] == carol.id
    assert created.json()["unchanged"] is False
    again = other.post(path, json={"login": "carol"})
    assert again.status_code == 200
    assert again.json() == {**created.json(), "unchanged": True}

    audits = _member_audits(api)
    assert [row["action"] for row in audits] == ["project.member.granted"]
    assert audits[0]["detail"] == {
        "project_id": project.id,
        "target_tenant_id": carol.id,
        "target_github_user_id": 71,
        "actor_tenant_id": other.me["tenant"]["id"],
    }
    carol_session = api.sign_in("carol", link_orgs=False)
    assert (
        carol_session.get(
            f"/api/v1/workspaces/{other.workspace_id}/projects/{project.id}"
        ).status_code
        == 200
    )


def test_unknown_unadmitted_and_ambiguous_names_refuse_alike(api):
    admin, other, _, project, _ = _world(api)
    api.fake.add_user("stranger", 10)
    api.sign_in("stranger", link_orgs=False)  # an allowlist-style tenant
    IdentityStore(api.db).waitlist(
        github_user_id=11, login="waiting", name=None, avatar_url=None
    )
    # Two tenants that last recorded the same name (one renamed on GitHub):
    # ambiguity fails even though one of them is admitted.
    _admit(api, admin, "twin", 12)
    _admit(api, admin, "Twin-b", 13)
    with api.db.transaction() as conn:
        conn.execute("UPDATE tenants SET login = 'TWIN' WHERE github_user_id = 13")
    path = _base(other.workspace_id, project.id)

    for login in ("nobody", "stranger", "waiting", "twin", "caro"):
        refused = other.post(path, json={"login": login})
        assert refused.status_code == 404, login
        assert refused.json() == {"detail": "not found"}
    assert _member_audits(api) == []
    assert ProjectMemberStore(api.db, other.workspace_id).members(project.id) == []
    # The admitted, unambiguous account is still addable.
    assert other.post(path, json={"login": "carol"}).status_code == 201


def test_owner_and_viewer_targets_keep_their_refusals(api):
    admin, other, viewer, project, _ = _world(api)
    _admit(api, admin, "viewer", 9)
    assert WorkspaceAccessStore(api.db).grant_viewer(
        other.workspace_id,
        viewer.me["tenant"]["id"],
        owner_github_user_id=8,
        operator="acceptance-test",
        reason="read only",
    )
    _admit(api, admin, "other", 8)
    path = _base(other.workspace_id, project.id)

    for login, detail in (
        ("viewer", "remove Viewer access first"),
        ("Other", "the workspace owner is always a member"),
    ):
        refused = other.post(path, json={"login": login})
        assert refused.status_code == 409
        assert refused.json() == {"detail": detail}
    assert _member_audits(api) == []


def test_selector_and_login_shape_are_validated(api):
    _, other, _, project, _ = _world(api)
    path = _base(other.workspace_id, project.id)
    for body in (
        {},
        {"login": None},
        {"github_user_id": None},
        {"login": "carol", "github_user_id": 71},
        {"login": "carol", "github_user_id": None},
        {"login": "   "},
        {"login": "@carol"},
        {"login": "carol/x"},
        {"login": "-carol"},
        {"login": "carol-"},
        {"login": "ca rol"},
        {"login": "https://github.com/carol"},
        {"login": "c*"},
        {"login": "a" * 40},
        {"login": 71},
        {"github_user_id": 0},
    ):
        assert other.post(path, json=body).status_code == 422, body
    assert _member_audits(api) == []


def test_members_and_strangers_cannot_add_by_login(api):
    admin, other, _, project, _ = _world(api)
    api.fake.add_user("mallory", 20)
    mallory = api.sign_in("mallory", link_orgs=False)
    _project(api, mallory, 900, "mallory")
    path = _base(other.workspace_id, project.id)
    assert other.post(path, json={"login": "carol"}).status_code == 201
    carol_session = api.sign_in("carol", link_orgs=False)
    _admit(api, admin, "dave", 72)

    assert carol_session.post(path, json={"login": "dave"}).status_code == 403
    assert mallory.post(path, json={"login": "dave"}).status_code == 404
    # A foreign project id under the actor's own workspace is not found either.
    own = _base(mallory.workspace_id, project.id)
    assert mallory.post(own, json={"login": "dave"}).status_code == 404
    assert [row["action"] for row in _member_audits(api)] == ["project.member.granted"]
    # No waitlist administration comes with project ownership.
    assert other.get("/api/v1/admin/waitlist").status_code in (403, 404)
    # The CSRF/Origin guard still covers the login form of the request.
    assert other.client.post(path, json={"login": "dave"}).status_code == 403


def test_store_grant_login_is_project_scoped(api):
    admin, other, _, project, carol = _world(api)
    store = ProjectMemberStore(api.db, admin.workspace_id)
    actor = admin.me["tenant"]["id"]
    with pytest.raises(NotFound):  # another workspace's project
        store.grant_login(project.id, "carol", actor_tenant_id=actor)
    tenant_id, changed = ProjectMemberStore(api.db, other.workspace_id).grant_login(
        project.id, "carol", actor_tenant_id=other.me["tenant"]["id"]
    )
    assert (tenant_id, changed) == (carol.id, True)


def test_openapi_member_add_schema_matches_the_contract(api):
    schemas = json.loads(
        (Path(__file__).resolve().parents[1] / "openapi.json").read_text()
    )["components"]["schemas"]
    assert schemas["MemberAdd"]["properties"]["login"]["anyOf"][0] == {
        "maxLength": 39,
        "minLength": 1,
        "type": "string",
    }
    assert "required" not in schemas["MemberAdd"]
