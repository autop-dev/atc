"""Control spec 061 US2: platform-administrator waitlist admission."""

from __future__ import annotations

import concurrent.futures
import dataclasses
from pathlib import Path

import psycopg
import pytest

from atc.api.deps import PROTECTED_ADMIN_GITHUB_USER_ID
from atc.db import NotFound
from atc.store import IdentityStore
from atc.store.admissions import AdmissionStore
from atc.store.project_members import ProjectMemberStore
from atc.store.workspace_access import WorkspaceAccessStore
from tests import factories
from tests.conftest import requires_db

pytestmark = requires_db

ADMIN = "/api/v1/admin/waitlist"
ADMIN_LOGIN = "givip"


def _restrict(api, *logins: str) -> None:
    svc = api.app.state.services
    svc.settings = dataclasses.replace(svc.settings, signup_allowlist=frozenset(logins))


def _seed_waitlist(api, github_user_id: int, login: str) -> None:
    IdentityStore(api.db).waitlist(
        github_user_id=github_user_id,
        login=login,
        name=login.title(),
        avatar_url=f"https://avatars.example/{github_user_id}",
    )


def _admission_state(db) -> dict[str, list[dict]]:
    with db.transaction() as conn:
        return {
            "tenants": conn.execute(
                "SELECT id, github_user_id, login FROM tenants ORDER BY github_user_id"
            ).fetchall(),
            "workspaces": conn.execute(
                "SELECT id, tenant_id, name, is_default FROM workspaces ORDER BY id"
            ).fetchall(),
            "waitlist": conn.execute(
                "SELECT * FROM waitlist ORDER BY github_user_id"
            ).fetchall(),
            "admissions": conn.execute(
                "SELECT * FROM waitlist_admissions ORDER BY github_user_id"
            ).fetchall(),
        }


def test_admin_follows_user_id_not_login(api):
    api.fake.add_user("renamed-operator", PROTECTED_ADMIN_GITHUB_USER_ID)
    admin = api.sign_in("renamed-operator", link_orgs=False)
    _seed_waitlist(api, 101, "new-user")

    response = admin.get(ADMIN)

    assert response.status_code == 200
    assert [row["github_user_id"] for row in response.json()] == [101]
    assert admin.get("/api/v1/me").json()["platform_admin"] is True


def test_operator_login_on_another_id_is_not_admin(api):
    api.fake.add_user(ADMIN_LOGIN, PROTECTED_ADMIN_GITHUB_USER_ID + 1)
    impostor = api.sign_in(ADMIN_LOGIN, link_orgs=False)

    response = impostor.get(ADMIN)

    assert response.status_code == 404
    assert response.json() == {"detail": "not found"}
    assert impostor.get("/api/v1/me").json()["platform_admin"] is False


def test_waitlist_listing_is_admin_only(api):
    for login, user_id in (
        (ADMIN_LOGIN.swapcase(), PROTECTED_ADMIN_GITHUB_USER_ID),
        ("owner", 8),
        ("viewer", 9),
        ("member", 10),
        ("example-user", 11),
    ):
        api.fake.add_user(login, user_id)
    admin = api.sign_in(ADMIN_LOGIN.swapcase(), link_orgs=False)
    owner = api.sign_in("owner", link_orgs=False)
    viewer = api.sign_in("viewer", link_orgs=False)
    member = api.sign_in("member", link_orgs=False)
    placeholder = api.sign_in("example-user", link_orgs=False)

    WorkspaceAccessStore(api.db).grant_viewer(
        owner.workspace_id,
        viewer.me["tenant"]["id"],
        owner_github_user_id=8,
        operator="acceptance-test",
        reason="read only",
    )
    repo = factories.repo(800, "owned/app")
    factories.linked_org(api.db, owner.workspace_id, 800, "owned", [repo])
    project = factories.project(api.db, owner.workspace_id, 800, [repo["id"]])
    ProjectMemberStore(api.db, owner.workspace_id).grant(
        project.id,
        member.me["tenant"]["id"],
        actor_tenant_id=owner.me["tenant"]["id"],
    )

    _seed_waitlist(api, 101, "newer")
    _seed_waitlist(api, 100, "older")
    api.db.execute(
        "UPDATE waitlist SET first_seen_at = first_seen_at - INTERVAL '1 day' "
        "WHERE github_user_id = 100"
    )
    before = _admission_state(api.db)["waitlist"]

    response = admin.get(ADMIN)
    assert response.status_code == 200
    assert [row["github_user_id"] for row in response.json()] == [100, 101]
    assert set(response.json()[0]) == {
        "github_user_id",
        "login",
        "name",
        "avatar_url",
        "attempts",
        "first_seen_at",
        "last_seen_at",
    }
    for denied in (owner, viewer, member, placeholder):
        response = denied.get(ADMIN)
        assert response.status_code == 404
        assert response.json() == {"detail": "not found"}
    assert _admission_state(api.db)["waitlist"] == before
    assert admin.get("/api/v1/me").json()["platform_admin"] is True
    assert all(
        session.get("/api/v1/me").json()["platform_admin"] is False
        for session in (owner, viewer, member, placeholder)
    )


def test_grant_creates_tenant_admission_and_next_sign_in(api):
    _restrict(api, ADMIN_LOGIN)
    api.fake.add_user(ADMIN_LOGIN, PROTECTED_ADMIN_GITHUB_USER_ID)
    api.fake.add_user("carol", 4242)
    admin = api.sign_in(ADMIN_LOGIN, link_orgs=False)
    _seed_waitlist(api, 4242, "carol")

    requests_before = list(api.fake.requests)
    response = admin.post(f"{ADMIN}/4242/grant")
    assert response.status_code == 200
    assert api.fake.requests == requests_before
    body = response.json()
    assert set(body) == {"tenant_id", "github_user_id", "login", "created"}
    assert body == {
        "tenant_id": body["tenant_id"],
        "github_user_id": 4242,
        "login": "carol",
        "created": True,
    }

    with api.db.transaction() as conn:
        tenant = conn.execute(
            "SELECT * FROM tenants WHERE github_user_id = 4242"
        ).fetchone()
        workspaces = conn.execute(
            "SELECT * FROM workspaces WHERE tenant_id = %s AND is_default",
            (tenant["id"],),
        ).fetchall()
        admission = conn.execute(
            "SELECT * FROM waitlist_admissions WHERE tenant_id = %s", (tenant["id"],)
        ).fetchone()
        audits = conn.execute(
            "SELECT tenant_id, workspace_id, detail FROM audit_log "
            "WHERE action = 'waitlist.admitted'"
        ).fetchall()
        waiting = conn.execute(
            "SELECT 1 FROM waitlist WHERE github_user_id = 4242"
        ).fetchone()
    assert str(tenant["id"]) == body["tenant_id"]
    assert len(workspaces) == 1 and workspaces[0]["name"] == "carol"
    assert str(admission["admitted_by"]) == admin.me["tenant"]["id"]
    assert admission["github_user_id"] == 4242
    assert waiting is None
    assert len(audits) == 1
    assert str(audits[0]["tenant_id"]) == body["tenant_id"]
    assert audits[0]["workspace_id"] is None
    assert audits[0]["detail"] == {
        "actor": admin.me["tenant"]["id"],
        "target": body["tenant_id"],
        "from": "pending",
        "to": "member",
        "github_user_id": 4242,
        "login": "carol",
        "admitted_by_tenant_id": admin.me["tenant"]["id"],
        "created": True,
    }

    carol = api.sign_in("carol", link_orgs=False)
    assert carol.me["tenant"]["id"] == body["tenant_id"]


def test_grant_missing_row_and_raced_sign_in(api):
    api.fake.add_user(ADMIN_LOGIN, PROTECTED_ADMIN_GITHUB_USER_ID)
    api.fake.add_user("carol", 4242)
    admin = api.sign_in(ADMIN_LOGIN, link_orgs=False)

    before = _admission_state(api.db)
    missing = admin.post(f"{ADMIN}/9999/grant")
    assert missing.status_code == 404
    assert missing.json() == {"detail": "not found"}
    assert _admission_state(api.db) == before

    carol = api.sign_in("carol", link_orgs=False)
    _seed_waitlist(api, 4242, "carol")
    response = admin.post(f"{ADMIN}/4242/grant")
    assert response.status_code == 200
    assert response.json() == {
        "tenant_id": carol.me["tenant"]["id"],
        "github_user_id": 4242,
        "login": "carol",
        "created": False,
    }
    with api.db.transaction() as conn:
        assert (
            conn.execute(
                "SELECT count(*) AS n FROM tenants WHERE github_user_id = 4242"
            ).fetchone()["n"]
            == 1
        )
        assert (
            conn.execute(
                "SELECT count(*) AS n FROM workspaces WHERE tenant_id = %s AND is_default",
                (carol.me["tenant"]["id"],),
            ).fetchone()["n"]
            == 1
        )
        assert (
            conn.execute(
                "SELECT count(*) AS n FROM waitlist_admissions WHERE tenant_id = %s",
                (carol.me["tenant"]["id"],),
            ).fetchone()["n"]
            == 1
        )
        assert (
            conn.execute(
                "SELECT count(*) AS n FROM audit_log WHERE action = 'waitlist.admitted'"
            ).fetchone()["n"]
            == 0
        )


def test_concurrent_grants_create_one_complete_admission(api):
    api.fake.add_user(ADMIN_LOGIN, PROTECTED_ADMIN_GITHUB_USER_ID)
    admin = api.sign_in(ADMIN_LOGIN, link_orgs=False)
    _seed_waitlist(api, 4242, "carol")
    admissions = AdmissionStore(api.db)

    def admit(_):
        try:
            return admissions.admit(4242, admin_tenant_id=admin.me["tenant"]["id"])
        except NotFound:
            return None

    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(admit, range(2)))

    assert sum(result is not None for result in results) == 1
    admitted = next(result for result in results if result is not None)
    assert admitted.created is True
    with api.db.transaction() as conn:
        tenant = conn.execute(
            "SELECT id FROM tenants WHERE github_user_id = 4242"
        ).fetchone()
        assert tenant is not None
        assert (
            conn.execute(
                "SELECT count(*) AS n FROM tenants WHERE github_user_id = 4242"
            ).fetchone()["n"]
            == 1
        )
        assert (
            conn.execute(
                "SELECT count(*) AS n FROM workspaces "
                "WHERE tenant_id = %s AND is_default",
                (tenant["id"],),
            ).fetchone()["n"]
            == 1
        )
        assert (
            conn.execute(
                "SELECT count(*) AS n FROM waitlist_admissions "
                "WHERE tenant_id = %s AND github_user_id = 4242",
                (tenant["id"],),
            ).fetchone()["n"]
            == 1
        )
        assert (
            conn.execute(
                "SELECT count(*) AS n FROM waitlist WHERE github_user_id = 4242"
            ).fetchone()["n"]
            == 0
        )
        audits = conn.execute(
            "SELECT detail FROM audit_log "
            "WHERE action = 'waitlist.admitted' AND tenant_id = %s",
            (tenant["id"],),
        ).fetchall()
    assert len(audits) == 1
    assert audits[0]["detail"]["created"] is True


def test_grant_rolls_back_every_write_when_audit_fails(api):
    api.fake.add_user(ADMIN_LOGIN, PROTECTED_ADMIN_GITHUB_USER_ID)
    admin = api.sign_in(ADMIN_LOGIN, link_orgs=False)
    _seed_waitlist(api, 4242, "carol")
    before = _admission_state(api.db)
    api.db.execute(
        """
        CREATE FUNCTION reject_waitlist_admission_audit()
        RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN RAISE EXCEPTION 'forced waitlist admission audit failure'; END
        $$
        """
    )
    api.db.execute(
        "CREATE TRIGGER reject_waitlist_admission_audit "
        "BEFORE INSERT ON audit_log FOR EACH ROW "
        "WHEN (NEW.action = 'waitlist.admitted') "
        "EXECUTE FUNCTION reject_waitlist_admission_audit()"
    )
    try:
        with pytest.raises(
            psycopg.errors.RaiseException, match="forced waitlist admission audit"
        ):
            AdmissionStore(api.db).admit(4242, admin_tenant_id=admin.me["tenant"]["id"])
    finally:
        api.db.execute("DROP TRIGGER reject_waitlist_admission_audit ON audit_log")
        api.db.execute("DROP FUNCTION reject_waitlist_admission_audit()")

    assert _admission_state(api.db) == before
    with api.db.transaction() as conn:
        assert (
            conn.execute(
                "SELECT count(*) AS n FROM audit_log WHERE action = 'waitlist.admitted'"
            ).fetchone()["n"]
            == 0
        )


def test_grant_guards_csrf_origin_and_non_admin(api):
    api.fake.add_user(ADMIN_LOGIN, PROTECTED_ADMIN_GITHUB_USER_ID)
    api.fake.add_user("owner", 8)
    admin = api.sign_in(ADMIN_LOGIN, link_orgs=False)
    owner = api.sign_in("owner", link_orgs=False)
    _seed_waitlist(api, 4242, "carol")
    path = f"{ADMIN}/4242/grant"
    before = _admission_state(api.db)

    assert admin.client.post(path).status_code == 403
    assert _admission_state(api.db) == before
    assert (
        admin.client.post(
            path,
            headers={
                "Origin": "https://evil.example",
                "X-CSRF-Token": admin.csrf,
            },
        ).status_code
        == 403
    )
    assert _admission_state(api.db) == before
    denied = owner.post(path)
    assert denied.status_code == 404
    assert denied.json() == {"detail": "not found"}
    assert _admission_state(api.db) == before

    runbook = (Path(__file__).parents[1] / "deploy" / "RUNBOOK.md").read_text()
    section = runbook.split("## Signup allowlist and waitlist", 1)[1]
    section = section.split("\n## ", 1)[0]
    assert "/admin/waitlist" in section
    assert "bootstrap" in section and "manual fallback" in section
