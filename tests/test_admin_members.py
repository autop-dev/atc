"""Control spec 097 US2: platform Members API."""

from __future__ import annotations

import concurrent.futures
import hashlib

import psycopg
import pytest

from atc.api.deps import PROTECTED_ADMIN_GITHUB_USER_ID
from atc.db import NotFound
from atc.store import IdentityStore, JobStore
from atc.store.admissions import AdmissionStore
from atc.store.platform_members import PlatformMemberStore
from atc.store.project_members import ProjectMemberStore
from atc.store.project_runners import ProjectRunnerStore
from atc.store.runners import RunnerStore
from atc.store.workspace_access import WorkspaceAccessStore
from tests import factories
from tests.conftest import requires_db

pytestmark = requires_db

MEMBERS = "/api/v1/admin/members"
WAITLIST = "/api/v1/admin/waitlist"


def _user(api, login: str, github_user_id: int):
    api.fake.add_user(login, github_user_id)
    return api.sign_in(login, link_orgs=False)


def _admin(api):
    return _user(api, "givip", PROTECTED_ADMIN_GITHUB_USER_ID)


def _pending(api, github_user_id: int, login: str) -> None:
    IdentityStore(api.db).waitlist(
        github_user_id=github_user_id,
        login=login,
        name=login.title(),
        avatar_url=f"https://avatars.example/{github_user_id}",
    )


def _put(who, path: str, body: dict):
    return who.client.put(path, headers=who.headers, json=body)


def _access_audits(api):
    with api.db.transaction() as conn:
        return conn.execute(
            "SELECT tenant_id, action, detail FROM audit_log "
            "WHERE action LIKE 'platform.access.%%' ORDER BY id"
        ).fetchall()


def test_members_lists_pending_and_approved_and_hides_routes(api):
    admin = _admin(api)
    admitted = _user(api, "admitted", 101)
    allowed = _user(api, "Allowed", 102)
    other_admin = _user(api, "z-admin", 103)
    ordinary = _user(api, "ordinary", 104)
    _put(
        admin,
        f"{MEMBERS}/{other_admin.me['tenant']['id']}/level",
        {"access_level": "admin"},
    )
    _pending(api, 101, "admitted")
    assert admin.post(f"{MEMBERS}/pending/101/approve").status_code == 200
    _pending(api, 201, "first")
    _pending(api, 202, "second")
    api.db.execute(
        "UPDATE waitlist SET first_seen_at = first_seen_at - INTERVAL '1 day' "
        "WHERE github_user_id = 201"
    )
    assert admin.post(f"{MEMBERS}/{admitted.me['tenant']['id']}/revoke").json() == {
        "changed": True
    }

    response = admin.get(MEMBERS)
    assert response.status_code == 200
    body = response.json()
    assert [row["github_user_id"] for row in body["pending"]] == [201, 202, 101]
    assert body["pending"][-1]["previously_approved"] is True
    assert set(body["pending"][0]) == {
        "github_user_id",
        "login",
        "name",
        "avatar_url",
        "attempts",
        "first_seen_at",
        "last_seen_at",
        "previously_approved",
    }
    assert [row["login"] for row in body["approved"]] == [
        "Allowed",
        "givip",
        "ordinary",
        "z-admin",
    ]
    by_login = {row["login"]: row for row in body["approved"]}
    assert by_login["givip"]["protected"] is True
    assert all(
        not row["protected"] for login, row in by_login.items() if login != "givip"
    )
    assert by_login["Allowed"]["approved_at"] is None
    assert by_login["Allowed"]["approved_by_login"] is None
    assert by_login["z-admin"]["access_level"] == "admin"
    assert by_login["ordinary"]["registered_at"]

    target = other_admin.me["tenant"]["id"]
    for response in (
        ordinary.get(MEMBERS),
        ordinary.post(f"{MEMBERS}/pending/999/approve"),
        _put(ordinary, f"{MEMBERS}/{target}/level", {"access_level": "member"}),
        ordinary.post(f"{MEMBERS}/{target}/revoke"),
    ):
        assert response.status_code == 404
        assert response.json() == {"detail": "not found"}

    assert allowed.me["tenant"]["id"] in {row["tenant_id"] for row in body["approved"]}


def test_approve_new_and_revoked_accounts_and_keep_waitlist_contract(api):
    admin = _admin(api)
    _pending(api, 301, "new-account")
    old_list = admin.get(WAITLIST)
    assert old_list.status_code == 200
    assert set(old_list.json()[0]) == {
        "github_user_id",
        "login",
        "name",
        "avatar_url",
        "attempts",
        "first_seen_at",
        "last_seen_at",
    }
    old_grant = admin.post(f"{WAITLIST}/301/grant")
    assert old_grant.status_code == 200
    assert set(old_grant.json()) == {"tenant_id", "github_user_id", "login", "created"}

    _pending(api, 302, "new-members-route")
    created = admin.post(f"{MEMBERS}/pending/302/approve")
    assert created.status_code == 200
    created_body = created.json()
    assert created_body["created"] is True
    created_row = next(
        row
        for row in admin.get(MEMBERS).json()["approved"]
        if row["github_user_id"] == 302
    )
    assert created_row["approved_at"]
    assert created_row["approved_by_login"] == "givip"
    restored = _user(api, "restored", 303)
    own_workspace = restored.workspace_id
    _pending(api, 303, "restored")
    assert admin.post(f"{WAITLIST}/303/grant").status_code == 200
    assert admin.post(f"{MEMBERS}/{restored.me['tenant']['id']}/revoke").json() == {
        "changed": True
    }

    approved = admin.post(f"{MEMBERS}/pending/303/approve")
    assert approved.status_code == 200
    assert approved.json() == {
        "tenant_id": restored.me["tenant"]["id"],
        "github_user_id": 303,
        "login": "restored",
        "created": False,
    }
    assert (
        IdentityStore(api.db).workspaces(restored.me["tenant"]["id"])[0].id
        == own_workspace
    )
    assert admin.post(f"{MEMBERS}/pending/303/approve").status_code == 404

    with api.db.transaction() as conn:
        tenant = conn.execute(
            "SELECT access_level FROM tenants WHERE id = %s",
            (restored.me["tenant"]["id"],),
        ).fetchone()
        admission = conn.execute(
            "SELECT admitted_by FROM waitlist_admissions WHERE tenant_id = %s",
            (restored.me["tenant"]["id"],),
        ).fetchone()
        waiting = conn.execute(
            "SELECT 1 FROM waitlist WHERE github_user_id = 303"
        ).fetchone()
        created_audits = conn.execute(
            "SELECT detail FROM audit_log WHERE action = 'waitlist.admitted' "
            "AND tenant_id = %s ORDER BY id",
            (created_body["tenant_id"],),
        ).fetchall()
        restored_audits = conn.execute(
            "SELECT detail FROM audit_log WHERE action = 'waitlist.admitted' "
            "AND tenant_id = %s ORDER BY id",
            (restored.me["tenant"]["id"],),
        ).fetchall()
    assert tenant["access_level"] == "member"
    assert str(admission["admitted_by"]) == admin.me["tenant"]["id"]
    assert waiting is None
    assert len(created_audits) == 1
    assert created_audits[0]["detail"] == {
        "actor": admin.me["tenant"]["id"],
        "target": created_body["tenant_id"],
        "from": "pending",
        "to": "member",
        "github_user_id": 302,
        "login": "new-members-route",
        "admitted_by_tenant_id": admin.me["tenant"]["id"],
        "created": True,
    }
    assert len(restored_audits) == 1
    assert restored_audits[0]["detail"] == {
        "actor": admin.me["tenant"]["id"],
        "target": restored.me["tenant"]["id"],
        "from": "pending",
        "to": "member",
        "github_user_id": 303,
        "login": "restored",
        "admitted_by_tenant_id": admin.me["tenant"]["id"],
        "created": False,
        "restored": True,
    }


def test_level_changes_refusals_unchanged_and_audit(api):
    operator = _admin(api)
    member = _user(api, "member", 401)
    another_admin = _user(api, "another-admin", 402)
    member_id = member.me["tenant"]["id"]
    admin_id = another_admin.me["tenant"]["id"]

    promoted = _put(operator, f"{MEMBERS}/{member_id}/level", {"access_level": "admin"})
    assert promoted.json() == {"access_level": "admin", "changed": True}
    unchanged = _put(
        operator, f"{MEMBERS}/{member_id}/level", {"access_level": "admin"}
    )
    assert unchanged.json() == {"access_level": "admin", "changed": False}
    _put(operator, f"{MEMBERS}/{admin_id}/level", {"access_level": "admin"})
    demoted = _put(operator, f"{MEMBERS}/{admin_id}/level", {"access_level": "member"})
    assert demoted.json() == {"access_level": "member", "changed": True}

    audits = _access_audits(api)
    assert [row["action"] for row in audits] == [
        "platform.access.changed",
        "platform.access.changed",
        "platform.access.changed",
    ]
    assert audits[0]["detail"] == {
        "actor": operator.me["tenant"]["id"],
        "target": member_id,
        "from": "member",
        "to": "admin",
    }
    assert str(audits[0]["tenant_id"]) == operator.me["tenant"]["id"]

    protected = _put(
        member,
        f"{MEMBERS}/{operator.me['tenant']['id']}/level",
        {"access_level": "member"},
    )
    assert protected.status_code == 422
    assert "protected" in protected.json()["detail"]
    self_change = _put(
        member, f"{MEMBERS}/{member_id}/level", {"access_level": "member"}
    )
    assert self_change.status_code == 422
    assert "own access" in self_change.json()["detail"]
    self_revoke = member.post(f"{MEMBERS}/{member_id}/revoke")
    assert self_revoke.status_code == 422
    assert "own access" in self_revoke.json()["detail"]
    invalid = _put(operator, f"{MEMBERS}/{member_id}/level", {"access_level": "owner"})
    assert invalid.status_code == 422
    assert (
        _put(
            operator, f"{MEMBERS}/not-a-uuid/level", {"access_level": "member"}
        ).status_code
        == 404
    )
    assert len(_access_audits(api)) == 3


def _owned_project(api, who, org_id: int, slug: str = "alpha"):
    repo = factories.repo(org_id * 10, f"org-{org_id}/app")
    factories.linked_org(api.db, who.workspace_id, org_id, f"org-{org_id}", [repo])
    return factories.project(api.db, who.workspace_id, org_id, [repo["id"]], slug=slug)


def test_revoke_removes_access_and_preserves_owned_data(api):
    admin = _admin(api)
    target = _user(api, "target", 501)
    owner_a = _user(api, "owner-a", 502)
    owner_b = _user(api, "owner-b", 503)
    viewer_owner = _user(api, "viewer-owner", 504)
    target_id = target.me["tenant"]["id"]
    _pending(api, 501, "target")
    assert admin.post(f"{WAITLIST}/501/grant").status_code == 200

    own_project = _owned_project(api, target, 510)
    own_job = JobStore(api.db, target.workspace_id).create_job(
        factories.job(own_project.id, key="target-owned-job")
    )
    project_a = _owned_project(api, owner_a, 520)
    project_b = _owned_project(api, owner_b, 530)
    assert ProjectMemberStore(api.db, owner_a.workspace_id).grant(
        project_a.id, target_id, actor_tenant_id=owner_a.me["tenant"]["id"]
    )
    assert ProjectMemberStore(api.db, owner_b.workspace_id).grant(
        project_b.id, target_id, actor_tenant_id=owner_b.me["tenant"]["id"]
    )
    assert WorkspaceAccessStore(api.db).grant_viewer(
        viewer_owner.workspace_id,
        target_id,
        owner_github_user_id=504,
        operator="acceptance-test",
        reason="read only",
    )
    source = RunnerStore(api.db, target.workspace_id).create(
        "target-runner",
        policy={},
        max_concurrent_jobs=1,
        enrollment_hash=hashlib.sha256(b"target-runner").hexdigest(),
    )
    attached = ProjectRunnerStore(api.db, owner_a.workspace_id).attach(
        project_a.id,
        target.workspace_id,
        source.id,
        actor_tenant_id=target_id,
    )

    response = admin.post(f"{MEMBERS}/{target_id}/revoke")
    assert response.status_code == 200
    assert response.json() == {"changed": True}
    assert target.get("/api/v1/me").status_code == 401

    with api.db.transaction() as conn:
        state = {
            "level": conn.execute(
                "SELECT access_level FROM tenants WHERE id = %s", (target_id,)
            ).fetchone()["access_level"],
            "sessions": conn.execute(
                "SELECT count(*) AS n FROM sessions WHERE tenant_id = %s "
                "AND revoked_at IS NULL",
                (target_id,),
            ).fetchone()["n"],
            "memberships": conn.execute(
                "SELECT count(*) AS n FROM project_members WHERE tenant_id = %s",
                (target_id,),
            ).fetchone()["n"],
            "viewers": conn.execute(
                "SELECT count(*) AS n FROM workspace_viewers WHERE tenant_id = %s",
                (target_id,),
            ).fetchone()["n"],
            "admissions": conn.execute(
                "SELECT count(*) AS n FROM waitlist_admissions WHERE tenant_id = %s",
                (target_id,),
            ).fetchone()["n"],
            "pending": conn.execute(
                "SELECT revoked_tenant_id FROM waitlist WHERE github_user_id = 501"
            ).fetchone(),
            "own_project": conn.execute(
                "SELECT 1 FROM projects WHERE workspace_id = %s AND id = %s",
                (target.workspace_id, own_project.id),
            ).fetchone(),
            "own_runner": conn.execute(
                "SELECT 1 FROM runners WHERE workspace_id = %s AND id = %s",
                (target.workspace_id, source.id),
            ).fetchone(),
            "own_job": conn.execute(
                "SELECT 1 FROM jobs WHERE workspace_id = %s AND id = %s",
                (target.workspace_id, own_job.id),
            ).fetchone(),
            "attachment": conn.execute(
                "SELECT 1 FROM project_runners WHERE workspace_id = %s "
                "AND project_id = %s AND runner_id = %s",
                (owner_a.workspace_id, project_a.id, source.id),
            ).fetchone(),
            "shadow": conn.execute(
                "SELECT 1 FROM runners WHERE workspace_id = %s AND id = %s",
                (owner_a.workspace_id, attached.shadow_id),
            ).fetchone(),
        }
        actions = conn.execute(
            "SELECT action FROM audit_log WHERE action IN "
            "('project.member.revoked', 'workspace.viewer.revoked', "
            "'platform.access.revoked') ORDER BY id"
        ).fetchall()
    assert {
        key: state[key]
        for key in ("level", "sessions", "memberships", "viewers", "admissions")
    } == {
        "level": "pending",
        "sessions": 0,
        "memberships": 0,
        "viewers": 0,
        "admissions": 0,
    }
    assert str(state["pending"]["revoked_tenant_id"]) == target_id
    assert state["own_project"] and state["own_runner"] and state["own_job"]
    assert state["attachment"] is None and state["shadow"] is None
    assert [row["action"] for row in actions] == [
        "project.member.revoked",
        "project.member.revoked",
        "workspace.viewer.revoked",
        "platform.access.revoked",
    ]
    before = len(_access_audits(api))
    assert admin.post(f"{MEMBERS}/{target_id}/revoke").json() == {"changed": False}
    assert len(_access_audits(api)) == before
    assert admin.post(f"{MEMBERS}/{admin.me['tenant']['id']}/revoke").status_code == 422


def test_revoke_is_atomic_when_its_audit_fails(api):
    admin = _admin(api)
    target = _user(api, "rollback-target", 601)
    owner = _user(api, "rollback-owner", 602)
    target_id = target.me["tenant"]["id"]
    project = _owned_project(api, owner, 610)
    assert ProjectMemberStore(api.db, owner.workspace_id).grant(
        project.id, target_id, actor_tenant_id=owner.me["tenant"]["id"]
    )
    api.db.execute(
        """
        CREATE FUNCTION reject_platform_revoke() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN RAISE EXCEPTION 'forced platform revoke failure'; END $$
        """
    )
    api.db.execute(
        "CREATE TRIGGER reject_platform_revoke BEFORE INSERT ON audit_log "
        "FOR EACH ROW WHEN (NEW.action = 'platform.access.revoked') "
        "EXECUTE FUNCTION reject_platform_revoke()"
    )
    try:
        with pytest.raises(
            psycopg.errors.RaiseException, match="forced platform revoke"
        ):
            PlatformMemberStore(api.db).revoke(
                target_id, actor_tenant_id=admin.me["tenant"]["id"]
            )
    finally:
        api.db.execute("DROP TRIGGER reject_platform_revoke ON audit_log")
        api.db.execute("DROP FUNCTION reject_platform_revoke()")

    with api.db.transaction() as conn:
        assert (
            conn.execute(
                "SELECT access_level FROM tenants WHERE id = %s", (target_id,)
            ).fetchone()["access_level"]
            == "member"
        )
        assert conn.execute(
            "SELECT 1 FROM project_members WHERE tenant_id = %s", (target_id,)
        ).fetchone()
        assert conn.execute(
            "SELECT 1 FROM sessions WHERE tenant_id = %s AND revoked_at IS NULL",
            (target_id,),
        ).fetchone()
        assert (
            conn.execute("SELECT 1 FROM waitlist WHERE github_user_id = 601").fetchone()
            is None
        )


def test_concurrent_revoke_promote_and_double_approve_serialize(api):
    first_admin = _admin(api)
    second_admin = _user(api, "second-admin", 701)
    target = _user(api, "race-target", 702)
    target_id = target.me["tenant"]["id"]
    store = PlatformMemberStore(api.db)
    assert store.set_level(
        second_admin.me["tenant"]["id"],
        "admin",
        actor_tenant_id=first_admin.me["tenant"]["id"],
    )
    owner = _user(api, "race-owner", 703)
    project = _owned_project(api, owner, 710)
    assert ProjectMemberStore(api.db, owner.workspace_id).grant(
        project.id, target_id, actor_tenant_id=owner.me["tenant"]["id"]
    )

    def promote():
        try:
            return store.set_level(
                target_id,
                "admin",
                actor_tenant_id=second_admin.me["tenant"]["id"],
            )
        except NotFound:
            return "not-found"

    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = [
            pool.submit(
                store.revoke,
                target_id,
                actor_tenant_id=first_admin.me["tenant"]["id"],
            ),
            pool.submit(promote),
        ]
        results = [future.result(timeout=10) for future in outcomes]
    assert results[0] is True
    assert results[1] in (True, "not-found")
    with api.db.transaction() as conn:
        assert (
            conn.execute(
                "SELECT access_level FROM tenants WHERE id = %s", (target_id,)
            ).fetchone()["access_level"]
            == "pending"
        )
        assert (
            conn.execute(
                "SELECT 1 FROM project_members WHERE tenant_id = %s", (target_id,)
            ).fetchone()
            is None
        )

    _pending(api, 704, "double-approve")
    admissions = AdmissionStore(api.db)

    def approve():
        try:
            return admissions.admit(704, admin_tenant_id=first_admin.me["tenant"]["id"])
        except NotFound:
            return None

    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        approved = list(pool.map(lambda _: approve(), range(2)))
    assert sum(item is not None for item in approved) == 1
    with api.db.transaction() as conn:
        tenant = conn.execute(
            "SELECT id FROM tenants WHERE github_user_id = 704"
        ).fetchone()
        assert (
            conn.execute(
                "SELECT count(*) AS n FROM waitlist_admissions WHERE tenant_id = %s",
                (tenant["id"],),
            ).fetchone()["n"]
            == 1
        )
