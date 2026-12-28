"""Spec 097 US1: stored account access levels and enforcement."""

from __future__ import annotations

import dataclasses
import urllib.parse

import psycopg
import pytest

from atc.api.deps import PROTECTED_ADMIN_GITHUB_USER_ID
from atc.db.migrate import load_migrations, migrate
from atc.store import IdentityStore
from tests.conftest import requires_db
from tests.runnerworld import API_REPO, _enrolled, _noop
from tests.test_migrate import scratch_url as scratch_url

pytestmark = requires_db

ADMIN_WAITLIST = "/api/v1/admin/waitlist"


def _set_level(api, tenant_id: str, level: str) -> None:
    api.db.execute(
        "UPDATE tenants SET access_level = %s WHERE id = %s", (level, tenant_id)
    )


def _callback(api, login: str):
    client = api.client()
    start = client.get("/auth/github/start")
    state = urllib.parse.parse_qs(
        urllib.parse.urlparse(start.headers["location"]).query
    )["state"][0]
    code = api.fake.issue_code(login)
    return client, client.get(
        "/auth/github/callback", params={"code": code, "state": state}
    )


def test_upgrade_backfills_levels_and_me_uses_stored_level(api, scratch_url):
    migrations = load_migrations()
    migrate(scratch_url, migrations=migrations[:26])
    with psycopg.connect(scratch_url) as conn:
        conn.execute(
            "INSERT INTO tenants (github_user_id, login) VALUES (%s, 'operator')",
            (PROTECTED_ADMIN_GITHUB_USER_ID,),
        )
        conn.execute(
            "INSERT INTO tenants (github_user_id, login) VALUES (42, 'member')"
        )

    assert migrate(scratch_url, migrations=migrations[:27]) == [27]
    with psycopg.connect(scratch_url) as conn:
        levels = conn.execute(
            "SELECT github_user_id, access_level FROM tenants ORDER BY github_user_id"
        ).fetchall()
        revoked_column = conn.execute(
            "SELECT 1 FROM information_schema.columns "
            "WHERE table_name = 'waitlist' AND column_name = 'revoked_tenant_id'"
        ).fetchone()
    assert levels == [(42, "member"), (PROTECTED_ADMIN_GITHUB_USER_ID, "admin")]
    assert revoked_column == (1,)

    api.fake.add_user("operator", PROTECTED_ADMIN_GITHUB_USER_ID)
    api.fake.add_user("member", 42)
    assert api.sign_in("operator", link_orgs=False).me["platform_admin"] is True
    assert api.sign_in("member", link_orgs=False).me["platform_admin"] is False


def test_promoted_admin_gets_waitlist_routes_until_demoted(api):
    api.fake.add_user("second-admin", 42)
    second = api.sign_in("second-admin", link_orgs=False)
    tenant_id = second.me["tenant"]["id"]

    _set_level(api, tenant_id, "admin")
    assert second.get("/api/v1/me").json()["platform_admin"] is True
    assert second.get(ADMIN_WAITLIST).status_code == 200

    _set_level(api, tenant_id, "member")
    assert second.get("/api/v1/me").json()["platform_admin"] is False
    assert second.get(ADMIN_WAITLIST).status_code == 404


def test_pending_live_session_and_allowlisted_sign_in_are_refused(api):
    api.fake.add_user("alice", 42)
    alice = api.sign_in("alice", link_orgs=False)
    tenant_id = alice.me["tenant"]["id"]
    _set_level(api, tenant_id, "pending")
    IdentityStore(api.db).waitlist(github_user_id=42, login="alice")
    svc = api.app.state.services
    svc.settings = dataclasses.replace(
        svc.settings, signup_allowlist=frozenset({"alice"})
    )
    with api.db.transaction() as conn:
        sessions_before = conn.execute("SELECT count(*) AS n FROM sessions").fetchone()[
            "n"
        ]

    assert alice.get("/api/v1/me").status_code == 401
    client, response = _callback(api, "alice")
    assert response.status_code == 303
    assert response.headers["location"].endswith("/signin?waitlist=1&login=alice")
    assert not any(
        cookie.startswith("__Host-atc_session=")
        for cookie in response.headers.get_list("set-cookie")
    )
    assert client.get("/api/v1/me").status_code == 401
    with api.db.transaction() as conn:
        tenant = conn.execute(
            "SELECT access_level FROM tenants WHERE id = %s", (tenant_id,)
        ).fetchone()
        waiting = conn.execute(
            "SELECT attempts FROM waitlist WHERE github_user_id = 42"
        ).fetchone()
        sessions_after = conn.execute("SELECT count(*) AS n FROM sessions").fetchone()[
            "n"
        ]
    assert tenant["access_level"] == "pending"
    assert waiting["attempts"] == 2
    assert sessions_after == sessions_before


def test_pending_workspace_runner_credential_recovers_without_reenrollment(
    runner_world,
):
    api, alice, project = runner_world
    _info, runner = _enrolled(api, alice)
    _noop(alice, project, repo_id=API_REPO["id"])
    packet = runner.claim().json()["job"]
    _set_level(api, alice.me["tenant"]["id"], "pending")

    assert runner.claim().status_code == 401
    assert runner.lease(packet, "heartbeat").status_code == 401
    assert runner.lease(packet, "token").status_code == 401

    _set_level(api, alice.me["tenant"]["id"], "member")
    assert runner.claim().status_code in {200, 204}
    assert runner.lease(packet, "heartbeat").status_code == 200
    assert runner.lease(packet, "token").status_code == 200


@pytest.mark.parametrize("level", ["member", "admin"])
def test_sign_in_keeps_level_and_fresh_protected_account_is_admin(api, level):
    api.fake.add_user("person", 42)
    person = api.sign_in("person", link_orgs=False)
    tenant_id = person.me["tenant"]["id"]
    _set_level(api, tenant_id, level)

    renamed = api.fake.add_user("renamed", 42)
    renamed["name"] = "Changed Name"
    renamed["avatar_url"] = "https://avatars.example/changed"
    refreshed = api.sign_in("renamed", link_orgs=False)
    tenant = IdentityStore(api.db).tenant(tenant_id)
    assert refreshed.me["tenant"]["login"] == "renamed"
    assert tenant is not None
    assert (tenant.name, tenant.avatar_url, tenant.access_level) == (
        "Changed Name",
        "https://avatars.example/changed",
        level,
    )

    api.fake.add_user("operator", PROTECTED_ADMIN_GITHUB_USER_ID)
    operator = api.sign_in("operator", link_orgs=False)
    assert operator.me["platform_admin"] is True
    assert (
        IdentityStore(api.db).tenant(operator.me["tenant"]["id"]).access_level
        == "admin"
    )


def test_waitlist_admission_creates_fresh_protected_account_as_admin(api):
    api.fake.add_user("approver", 42)
    approver = api.sign_in("approver", link_orgs=False)
    _set_level(api, approver.me["tenant"]["id"], "admin")
    api.fake.add_user("operator", PROTECTED_ADMIN_GITHUB_USER_ID)
    IdentityStore(api.db).waitlist(
        github_user_id=PROTECTED_ADMIN_GITHUB_USER_ID,
        login="operator",
    )

    response = approver.post(f"{ADMIN_WAITLIST}/{PROTECTED_ADMIN_GITHUB_USER_ID}/grant")

    assert response.status_code == 200
    tenant_id = response.json()["tenant_id"]
    assert IdentityStore(api.db).tenant(tenant_id).access_level == "admin"
    operator = api.sign_in("operator", link_orgs=False)
    assert operator.me["tenant"]["id"] == tenant_id
    assert operator.me["platform_admin"] is True
