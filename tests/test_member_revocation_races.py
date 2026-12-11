"""Spec 097 FR-006/FR-008: requests crossing platform revocation."""

from __future__ import annotations

import concurrent.futures
import contextlib
import threading
import time

import pytest

from atc.auth import oauth, sessions
from atc.db import NotFound, Rejected
from atc.store import IdentityStore
from atc.store.admissions import AdmissionStore
from atc.store.platform_members import PlatformMemberStore
from atc.store.project_members import ProjectMemberStore
from atc.store.project_runners import ProjectRunnerStore
from atc.store.records import PROTECTED_ADMIN_GITHUB_USER_ID
from atc.store.runners import RunnerStore
from atc.store.workspace_access import WorkspaceAccessStore
from tests.conftest import requires_db
from tests.test_access_levels import _callback
from tests.test_admin_members import MEMBERS, _admin, _owned_project, _pending, _user
from tests.test_project_runners import _runner

pytestmark = requires_db


def _world(api):
    admin = _admin(api)
    target = _user(api, "target", 801)
    _pending(api, 801, "target")
    assert admin.post(f"{MEMBERS}/pending/801/approve").status_code == 200
    project = _owned_project(api, admin, 810)
    return admin, target, project


@pytest.mark.parametrize(
    "invalidate", ["revoke", "remove-admission", "change-admitter"]
)
def test_legacy_grant_rechecks_stale_candidates(api, monkeypatch, invalidate):
    admin, target, project = _world(api)
    actor_id = admin.me["tenant"]["id"]
    target_id = target.me["tenant"]["id"]
    candidates = ProjectMemberStore.candidates

    def stale_candidates(store, owner_id, project_id):
        rows = candidates(store, owner_id, project_id)
        assert [row["tenant_id"] for row in rows] == [target_id]
        if invalidate == "revoke":
            PlatformMemberStore(api.db).revoke(target_id, actor_tenant_id=actor_id)
        elif invalidate == "remove-admission":
            api.db.execute(
                "DELETE FROM waitlist_admissions WHERE tenant_id = %s", (target_id,)
            )
        else:
            api.db.execute(
                "UPDATE waitlist_admissions SET admitted_by = %s WHERE tenant_id = %s",
                (target_id, target_id),
            )
        return rows

    monkeypatch.setattr(ProjectMemberStore, "candidates", stale_candidates)
    path = f"/api/v1/workspaces/{admin.workspace_id}/projects/{project.id}/members"
    assert admin.post(path, json={"github_user_id": 801}).status_code == 404
    if invalidate == "revoke":
        assert admin.post(f"{MEMBERS}/pending/801/approve").status_code == 200
    assert ProjectMemberStore(api.db, admin.workspace_id).members(project.id) == []
    with api.db.transaction() as conn:
        assert (
            conn.execute(
                "SELECT 1 FROM audit_log WHERE action = 'project.member.granted'"
            ).fetchone()
            is None
        )


@pytest.mark.parametrize("selector", ["id", "login"])
@pytest.mark.parametrize("first", ["grant", "revoke"])
def test_grant_and_revoke_serialize_tenant_before_project(
    api, monkeypatch, selector, first
):
    admin, target, project = _world(api)
    actor_id = admin.me["tenant"]["id"]
    target_id = target.me["tenant"]["id"]
    members = ProjectMemberStore(api.db, admin.workspace_id)
    # Give revoke a project lock to take, including when it wins the race.
    assert members.grant(project.id, target_id, actor_tenant_id=actor_id)
    transaction = api.db.transaction
    local = threading.local()
    locked, second_started, release = (threading.Event() for _ in range(3))
    pids = {}

    class PausedConnection:
        def __init__(self, conn):
            self.conn = conn

        def __getattr__(self, name):
            # Store code also uses transaction() (savepoints) and info; only
            # execute() is intercepted to pause at the lock under test.
            return getattr(self.conn, name)

        def execute(self, query, params=None):
            result = self.conn.execute(query, params)
            if (
                getattr(local, "role", None) == "first"
                and "FROM tenants" in query
                and "FOR NO KEY UPDATE" in query
                and not locked.is_set()
            ):
                locked.set()
                assert release.wait(10), "first transaction was not released"
            return result

    @contextlib.contextmanager
    def controlled_transaction(**kwargs):
        with transaction(**kwargs) as conn:
            role = getattr(local, "role", None)
            if role:
                pids[role] = conn.info.backend_pid
                if role == "second":
                    second_started.set()
            yield PausedConnection(conn)

    def run(role, operation):
        local.role = role
        if operation == "revoke":
            return PlatformMemberStore(api.db).revoke(
                target_id, actor_tenant_id=actor_id
            )
        try:
            if selector == "login":
                return members.grant_login(
                    project.id, "target", actor_tenant_id=actor_id
                )[1]
            return members.grant(
                project.id,
                target_id,
                actor_tenant_id=actor_id,
                require_admission=True,
            )
        except NotFound:
            return "not-found"

    monkeypatch.setattr(api.db, "transaction", controlled_transaction)
    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        first_result = pool.submit(run, "first", first)
        try:
            assert locked.wait(5), "first operation did not lock the tenant"
            second_result = pool.submit(
                run, "second", "revoke" if first == "grant" else "grant"
            )
            assert second_started.wait(5)
            deadline = time.monotonic() + 5
            while True:
                with transaction() as conn:
                    blockers = conn.execute(
                        "SELECT pg_blocking_pids(%s) AS pids", (pids["second"],)
                    ).fetchone()["pids"]
                if pids["first"] in blockers:
                    break
                assert time.monotonic() < deadline, "second operation did not wait"
                time.sleep(0.01)
        finally:
            release.set()
        results = (first_result.result(timeout=10), second_result.result(timeout=10))

    assert results == ((False, True) if first == "grant" else (True, "not-found"))
    assert IdentityStore(api.db).tenant(target_id).access_level == "pending"
    assert members.members(project.id) == []
    AdmissionStore(api.db).admit(801, admin_tenant_id=actor_id)
    assert members.members(project.id) == []


@pytest.mark.parametrize("operation", ["attach", "detach"])
@pytest.mark.parametrize("revocation", ["project", "platform"])
def test_runner_change_first_then_revocation_completes(
    api, monkeypatch, revocation, operation
):
    """A runner attach or detach holds the project lock, then inserts rows
    (attached_by, audit) whose foreign key share-locks the member's tenant.
    Revocation holds that tenant and waits for the project: with a tenant
    lock that conflicted with KEY SHARE, PostgreSQL aborted one of them."""
    admin, target, project = _world(api)
    actor_id = admin.me["tenant"]["id"]
    target_id = target.me["tenant"]["id"]
    members = ProjectMemberStore(api.db, admin.workspace_id)
    assert members.grant(project.id, target_id, actor_tenant_id=actor_id)
    source = _runner(api.db, target.workspace_id, "member-runner", registered=False)
    runners = ProjectRunnerStore(api.db, admin.workspace_id)
    attached = None
    if operation == "detach":
        attached = runners.attach(
            project.id, target.workspace_id, source.id, actor_tenant_id=target_id
        )
    transaction = api.db.transaction
    local = threading.local()
    locked, revoke_started, release = (threading.Event() for _ in range(3))
    pids = {}

    class PausedConnection:
        def __init__(self, conn):
            self.conn = conn

        def __getattr__(self, name):
            # Store code also uses transaction() (savepoints) and info; only
            # execute() is intercepted to pause at the lock under test.
            return getattr(self.conn, name)

        def execute(self, query, params=None):
            result = self.conn.execute(query, params)
            if (
                getattr(local, "role", None) == "change"
                and "FROM projects" in query
                and "FOR UPDATE" in query
                and not locked.is_set()
            ):
                locked.set()
                assert release.wait(10), "runner change was not released"
            return result

    @contextlib.contextmanager
    def controlled_transaction(**kwargs):
        with transaction(**kwargs) as conn:
            role = getattr(local, "role", None)
            if role:
                conn.execute("SET LOCAL statement_timeout = '10s'")
                pids[role] = conn.info.backend_pid
                if role == "revoke":
                    revoke_started.set()
            yield PausedConnection(conn)

    def change():
        local.role = "change"
        if operation == "detach":
            return runners.detach(project.id, source.id, actor_tenant_id=target_id)
        return runners.attach(
            project.id, target.workspace_id, source.id, actor_tenant_id=target_id
        )

    def revoke():
        local.role = "revoke"
        if revocation == "platform":
            return PlatformMemberStore(api.db).revoke(
                target_id, actor_tenant_id=actor_id
            )
        return members.revoke(project.id, target_id, actor_tenant_id=actor_id)

    monkeypatch.setattr(api.db, "transaction", controlled_transaction)
    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        runner_change = pool.submit(change)
        try:
            assert locked.wait(5), "runner change did not lock the project"
            revocation_result = pool.submit(revoke)
            assert revoke_started.wait(5)
            deadline = time.monotonic() + 5
            while True:
                with transaction() as conn:
                    blockers = conn.execute(
                        "SELECT pg_blocking_pids(%s) AS pids", (pids["revoke"],)
                    ).fetchone()["pids"]
                if pids["change"] in blockers:
                    break
                assert time.monotonic() < deadline, "revocation did not wait"
                time.sleep(0.01)
        finally:
            release.set()
        changed = runner_change.result(timeout=10)
        if operation == "attach":
            attached = changed
            assert attached.created
        else:
            assert changed is True
        assert revocation_result.result(timeout=10)

    assert members.members(project.id) == []
    with pytest.raises(NotFound):
        RunnerStore(api.db, admin.workspace_id).runner(attached.shadow_id)
    assert RunnerStore(api.db, target.workspace_id).runner(source.id)
    expected_level = "pending" if revocation == "platform" else "member"
    assert IdentityStore(api.db).tenant(target_id).access_level == expected_level
    with transaction() as conn:
        assert conn.execute("SELECT 1 FROM project_runners").fetchone() is None
        audits = conn.execute(
            "SELECT action FROM audit_log "
            "WHERE action IN ('project.runner.attached', 'project.runner.detached', "
            "'project.member.revoked') ORDER BY id"
        ).fetchall()
    assert [row["action"] for row in audits] == [
        "project.runner.attached",
        "project.runner.detached",
        "project.member.revoked",
    ]


@pytest.mark.parametrize("first", ["detach", "revoke"])
def test_member_detach_and_platform_revocation_complete(api, monkeypatch, first):
    admin, target, project = _world(api)
    actor_id = admin.me["tenant"]["id"]
    target_id = target.me["tenant"]["id"]
    members = ProjectMemberStore(api.db, admin.workspace_id)
    assert members.grant(project.id, target_id, actor_tenant_id=actor_id)
    source = _runner(api.db, target.workspace_id, "member-runner", registered=False)
    runners = ProjectRunnerStore(api.db, admin.workspace_id)
    attached = runners.attach(
        project.id, target.workspace_id, source.id, actor_tenant_id=target_id
    )
    transaction = api.db.transaction
    local = threading.local()
    locked, second_started, release = (threading.Event() for _ in range(3))
    pids = {}

    class PausedConnection:
        def __init__(self, conn):
            self.conn = conn

        def __getattr__(self, name):
            return getattr(self.conn, name)

        def execute(self, query, params=None):
            result = self.conn.execute(query, params)
            # Pause detach with its project locked, or revoke with its tenant
            # locked. With FOR UPDATE on the tenant either order deadlocked.
            table, mode = (
                ("projects", "FOR UPDATE")
                if first == "detach"
                else ("tenants", "FOR NO KEY UPDATE")
            )
            if (
                getattr(local, "role", None) == "first"
                and f"FROM {table}" in query
                and mode in query
                and not locked.is_set()
            ):
                locked.set()
                assert release.wait(10), "first transaction was not released"
            return result

    @contextlib.contextmanager
    def controlled_transaction(**kwargs):
        with transaction(**kwargs) as conn:
            role = getattr(local, "role", None)
            if role:
                conn.execute("SET LOCAL statement_timeout = '10s'")
                pids[role] = conn.info.backend_pid
                if role == "second":
                    second_started.set()
            yield PausedConnection(conn)

    def run(role, operation):
        local.role = role
        if operation == "revoke":
            return PlatformMemberStore(api.db).revoke(
                target_id, actor_tenant_id=actor_id
            )
        return runners.detach(project.id, source.id, actor_tenant_id=target_id)

    monkeypatch.setattr(api.db, "transaction", controlled_transaction)
    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        first_result = pool.submit(run, "first", first)
        try:
            assert locked.wait(5), "first operation did not acquire its lock"
            second_result = pool.submit(
                run, "second", "revoke" if first == "detach" else "detach"
            )
            assert second_started.wait(5)
            if first == "revoke":
                # Detach's foreign-key share lock never waits on revocation's
                # NO KEY UPDATE: it commits while revocation still holds the
                # tenant, and revocation then has nothing left to detach.
                assert second_result.result(timeout=5) is True
                return_early = True
            else:
                return_early = False
            deadline = time.monotonic() + 5
            while True:
                with transaction() as conn:
                    blockers = conn.execute(
                        "SELECT pg_blocking_pids(%s) AS pids", (pids["second"],)
                    ).fetchone()["pids"]
                if return_early or pids["first"] in blockers:
                    break
                assert time.monotonic() < deadline, "second operation did not wait"
                time.sleep(0.01)
        finally:
            release.set()
        results = (first_result.result(timeout=10), second_result.result(timeout=10))

    assert results == (True, True)
    assert IdentityStore(api.db).tenant(target_id).access_level == "pending"
    assert members.members(project.id) == []
    with pytest.raises(NotFound):
        RunnerStore(api.db, admin.workspace_id).runner(attached.shadow_id)
    assert RunnerStore(api.db, target.workspace_id).runner(source.id)
    with transaction() as conn:
        assert conn.execute("SELECT 1 FROM project_runners").fetchone() is None
        audits = conn.execute(
            "SELECT action, tenant_id FROM audit_log "
            "WHERE action IN ('project.runner.detached', 'project.member.revoked', "
            "'platform.access.revoked') ORDER BY id"
        ).fetchall()
    assert [row["action"] for row in audits] == [
        "project.runner.detached",
        "project.member.revoked",
        "platform.access.revoked",
    ]
    # The member's own detach always ran, so it is the detach audit's actor.
    assert str(audits[0]["tenant_id"]) == target_id
    AdmissionStore(api.db).admit(801, admin_tenant_id=actor_id)
    assert members.members(project.id) == []
    assert (
        runners.serving(project.id, viewer_tenant_id=actor_id, online_window=60) == []
    )


def test_two_admins_revoking_each_other_both_complete(api, monkeypatch):
    """Each revocation locks its own target, then writes an audit row whose
    foreign key share-locks its actor: the other revocation's target. With a
    tenant lock that conflicted with KEY SHARE, that cycle deadlocked."""
    admin, target, _ = _world(api)
    root_id = admin.me["tenant"]["id"]
    other = _user(api, "other", 802)
    _pending(api, 802, "other")
    assert admin.post(f"{MEMBERS}/pending/802/approve").status_code == 200
    first_id = target.me["tenant"]["id"]
    second_id = other.me["tenant"]["id"]
    platform = PlatformMemberStore(api.db)
    for tenant_id in (first_id, second_id):
        assert platform.set_level(tenant_id, "admin", actor_tenant_id=root_id)
    transaction = api.db.transaction
    local = threading.local()
    both_locked = threading.Barrier(2, timeout=5)

    class PausedConnection:
        def __init__(self, conn):
            self.conn = conn

        def __getattr__(self, name):
            return getattr(self.conn, name)

        def execute(self, query, params=None):
            result = self.conn.execute(query, params)
            if (
                getattr(local, "paused", None) is False
                and "FROM tenants" in query
                and "FOR NO KEY UPDATE" in query
            ):
                # Both revocations hold their own target before either
                # writes the audit row that references the other's.
                local.paused = True
                both_locked.wait()
            return result

    @contextlib.contextmanager
    def controlled_transaction(**kwargs):
        with transaction(**kwargs) as conn:
            if getattr(local, "paused", None) is False:
                conn.execute("SET LOCAL statement_timeout = '10s'")
            yield PausedConnection(conn)

    def revoke(target_id, actor_id):
        local.paused = False
        return platform.revoke(target_id, actor_tenant_id=actor_id)

    monkeypatch.setattr(api.db, "transaction", controlled_transaction)
    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        results = [
            pool.submit(revoke, first_id, second_id),
            pool.submit(revoke, second_id, first_id),
        ]
        assert [result.result(timeout=15) for result in results] == [True, True]

    identity = IdentityStore(api.db)
    assert identity.tenant(first_id).access_level == "pending"
    assert identity.tenant(second_id).access_level == "pending"
    with transaction() as conn:
        audits = conn.execute(
            "SELECT tenant_id FROM audit_log WHERE action = 'platform.access.revoked'"
        ).fetchall()
    assert sorted(str(row["tenant_id"]) for row in audits) == sorted(
        [first_id, second_id]
    )


def test_revocations_crossing_workspaces_both_complete(api, monkeypatch):
    """A is a project member in X and a Viewer in Y; B is the reverse.
    Membership cleanup used to lock X (for A) and Y (for B), then Viewer
    cleanup waited on the opposite workspace and PostgreSQL aborted one."""
    admin, first, project_x = _world(api)
    root_id = admin.me["tenant"]["id"]
    second = _user(api, "other", 802)
    _pending(api, 802, "other")
    assert admin.post(f"{MEMBERS}/pending/802/approve").status_code == 200
    owner_y = _user(api, "owner-y", 803)
    project_y = _owned_project(api, owner_y, 820)
    first_id = first.me["tenant"]["id"]
    second_id = second.me["tenant"]["id"]
    access = WorkspaceAccessStore(api.db)
    assert ProjectMemberStore(api.db, admin.workspace_id).grant(
        project_x.id, first_id, actor_tenant_id=root_id
    )
    assert ProjectMemberStore(api.db, owner_y.workspace_id).grant(
        project_y.id, second_id, actor_tenant_id=owner_y.me["tenant"]["id"]
    )
    for workspace_id, owner_github_user_id, viewer_id in (
        (owner_y.workspace_id, 803, first_id),
        (admin.workspace_id, PROTECTED_ADMIN_GITHUB_USER_ID, second_id),
    ):
        assert access.grant_viewer(
            workspace_id,
            viewer_id,
            owner_github_user_id=owner_github_user_id,
            operator="test-admin",
            reason="crossing regression",
        )
    transaction = api.db.transaction
    local = threading.local()
    both_locked = threading.Barrier(2, timeout=5)

    class PausedConnection:
        def __init__(self, conn):
            self.conn = conn

        def __getattr__(self, name):
            return getattr(self.conn, name)

        def execute(self, query, params=None):
            result = self.conn.execute(query, params)
            if (
                getattr(local, "paused", None) is False
                and "FROM projects" in query
                and "FOR UPDATE" in query
            ):
                # Each revocation holds its own member project before either
                # reaches the other's workspace.
                local.paused = True
                both_locked.wait()
            return result

    @contextlib.contextmanager
    def controlled_transaction(**kwargs):
        with transaction(**kwargs) as conn:
            if getattr(local, "paused", None) is False:
                conn.execute("SET LOCAL statement_timeout = '10s'")
            yield PausedConnection(conn)

    def revoke(target_id):
        local.paused = False
        return PlatformMemberStore(api.db).revoke(target_id, actor_tenant_id=root_id)

    monkeypatch.setattr(api.db, "transaction", controlled_transaction)
    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        results = [pool.submit(revoke, first_id), pool.submit(revoke, second_id)]
        assert [result.result(timeout=15) for result in results] == [True, True]

    with transaction() as conn:
        for table in ("project_members", "workspace_viewers"):
            assert (
                conn.execute(
                    f"SELECT 1 FROM {table} WHERE tenant_id = ANY(%s::uuid[])",
                    ([first_id, second_id],),
                ).fetchone()
                is None
            )
    assert access.workspace(first_id, owner_y.workspace_id) is None
    assert access.workspace(second_id, admin.workspace_id) is None


def test_revocations_sharing_a_workspace_lock_projects_first(api, monkeypatch):
    """A is a member of two projects in W, B of the higher-id one. A per-
    membership cleanup locked (low project, W), B then held the high project
    while waiting for W, and A's next cleanup needed that project. Revocation
    now locks all its projects before any workspace."""
    admin, first, project_a = _world(api)
    root_id = admin.me["tenant"]["id"]
    project_b = _owned_project(api, admin, 811, slug="beta")
    low, high = sorted([project_a, project_b], key=lambda project: project.id)
    second = _user(api, "other", 802)
    _pending(api, 802, "other")
    assert admin.post(f"{MEMBERS}/pending/802/approve").status_code == 200
    first_id = first.me["tenant"]["id"]
    second_id = second.me["tenant"]["id"]
    members = ProjectMemberStore(api.db, admin.workspace_id)
    for project, tenant_id in ((low, first_id), (high, first_id), (high, second_id)):
        assert members.grant(project.id, tenant_id, actor_tenant_id=root_id)
    transaction = api.db.transaction
    local = threading.local()
    locked, second_started, release = (threading.Event() for _ in range(3))
    pids = {}

    class PausedConnection:
        def __init__(self, conn):
            self.conn = conn

        def __getattr__(self, name):
            return getattr(self.conn, name)

        def execute(self, query, params=None):
            result = self.conn.execute(query, params)
            if (
                getattr(local, "role", None) == "first"
                and "FROM projects" in query
                and "FOR UPDATE" in query
                and not locked.is_set()
            ):
                locked.set()
                assert release.wait(10), "first revocation was not released"
            return result

    @contextlib.contextmanager
    def controlled_transaction(**kwargs):
        with transaction(**kwargs) as conn:
            role = getattr(local, "role", None)
            if role:
                conn.execute("SET LOCAL statement_timeout = '10s'")
                pids[role] = conn.info.backend_pid
                if role == "second":
                    second_started.set()
            yield PausedConnection(conn)

    def revoke(role, target_id):
        local.role = role
        return PlatformMemberStore(api.db).revoke(target_id, actor_tenant_id=root_id)

    monkeypatch.setattr(api.db, "transaction", controlled_transaction)
    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        first_result = pool.submit(revoke, "first", first_id)
        try:
            assert locked.wait(5), "first revocation did not lock a project"
            second_result = pool.submit(revoke, "second", second_id)
            assert second_started.wait(5)
            deadline = time.monotonic() + 5
            while True:
                with transaction() as conn:
                    blockers = conn.execute(
                        "SELECT pg_blocking_pids(%s) AS pids", (pids["second"],)
                    ).fetchone()["pids"]
                if pids["first"] in blockers:
                    break
                assert time.monotonic() < deadline, "second revocation did not wait"
                time.sleep(0.01)
        finally:
            release.set()
        assert first_result.result(timeout=10) is True
        assert second_result.result(timeout=10) is True

    assert members.members(low.id) == []
    assert members.members(high.id) == []


@pytest.mark.parametrize("boundary", ["registration-check", "tenant-upsert"])
def test_sign_in_past_registration_check_preserves_revocation(
    api, monkeypatch, boundary
):
    admin, target, _ = _world(api)
    target_id = target.me["tenant"]["id"]
    identity = IdentityStore(api.db)
    may_register = oauth._may_register

    def revoke_after_check(svc, github_user_id, login):
        allowed = may_register(svc, github_user_id, login)
        assert allowed
        PlatformMemberStore(api.db).revoke(
            target_id, actor_tenant_id=admin.me["tenant"]["id"]
        )
        return allowed

    upsert_tenant = IdentityStore.upsert_tenant

    def revoke_after_upsert(store, **kwargs):
        result = upsert_tenant(store, **kwargs)
        assert result[0].access_level == "member"
        PlatformMemberStore(api.db).revoke(
            target_id, actor_tenant_id=admin.me["tenant"]["id"]
        )
        return result

    with api.db.transaction() as conn:
        sign_ins_before = conn.execute(
            "SELECT count(*) AS n FROM audit_log "
            "WHERE action = 'sign_in' AND tenant_id = %s",
            (target_id,),
        ).fetchone()["n"]
    with monkeypatch.context() as patch:
        if boundary == "registration-check":
            patch.setattr(oauth, "_may_register", revoke_after_check)
        else:
            patch.setattr(IdentityStore, "upsert_tenant", revoke_after_upsert)
        client, response = _callback(api, "target")
    assert response.headers["location"].endswith("/signin?waitlist=1&login=target")
    cookie_name = sessions.session_cookie_name(api.app.state.services.settings)
    assert not any(
        cookie.startswith(f"{cookie_name}=")
        for cookie in response.headers.get_list("set-cookie")
    )
    assert client.get("/api/v1/me").status_code == 401
    with api.db.transaction() as conn:
        waiting = conn.execute(
            "SELECT revoked_tenant_id, attempts FROM waitlist WHERE github_user_id = 801"
        ).fetchone()
        assert str(waiting["revoked_tenant_id"]) == target_id
        assert waiting["attempts"] == 2
        assert (
            conn.execute(
                "SELECT 1 FROM sessions WHERE tenant_id = %s AND revoked_at IS NULL",
                (target_id,),
            ).fetchone()
            is None
        )
        assert (
            conn.execute(
                "SELECT count(*) AS n FROM audit_log "
                "WHERE action = 'sign_in' AND tenant_id = %s",
                (target_id,),
            ).fetchone()["n"]
            == sign_ins_before
        )
    _, refused = _callback(api, "target")
    assert refused.headers["location"].endswith("/signin?waitlist=1&login=target")
    assert identity.tenant(target_id).access_level == "pending"
    assert admin.post(f"{MEMBERS}/pending/801/approve").status_code == 200
    assert identity.tenant(target_id).access_level == "member"
    assert identity.workspaces(target_id)[0].id == target.workspace_id
    assert client.get("/api/v1/me").status_code == 401
    assert target.get("/api/v1/me").status_code == 401
    fresh, response = _callback(api, "target")
    assert response.status_code == 303
    assert fresh.get("/api/v1/me").status_code == 200


@pytest.mark.parametrize("write", ["session", "viewer", "existing-viewer"])
@pytest.mark.parametrize("first", ["write", "revoke"])
def test_session_and_viewer_writes_serialize_with_revocation(
    api, monkeypatch, write, first
):
    admin, target, _ = _world(api)
    actor_id = admin.me["tenant"]["id"]
    target_id = target.me["tenant"]["id"]
    identity = IdentityStore(api.db)
    access = WorkspaceAccessStore(api.db)
    token_hash = sessions.token_hash(sessions.new_token())

    def grant_viewer():
        return access.grant_viewer(
            admin.workspace_id,
            target_id,
            owner_github_user_id=PROTECTED_ADMIN_GITHUB_USER_ID,
            operator="test-admin",
            reason="review regression",
        )

    # An existing grant also makes revocation acquire the workspace lock.
    if write == "existing-viewer":
        assert grant_viewer()
    transaction = api.db.transaction
    local = threading.local()
    locked, second_started, release = (threading.Event() for _ in range(3))
    pids = {}

    class PausedConnection:
        def __init__(self, conn):
            self.conn = conn

        def __getattr__(self, name):
            return getattr(self.conn, name)

        def execute(self, query, params=None):
            result = self.conn.execute(query, params)
            if (
                getattr(local, "role", None) == "first"
                and "FROM tenants" in query
                and "FOR NO KEY UPDATE" in query
                and not locked.is_set()
            ):
                locked.set()
                assert release.wait(10), "first transaction was not released"
            return result

    @contextlib.contextmanager
    def controlled_transaction(**kwargs):
        with transaction(**kwargs) as conn:
            role = getattr(local, "role", None)
            if role:
                conn.execute("SET LOCAL statement_timeout = '10s'")
                pids[role] = conn.info.backend_pid
                if role == "second":
                    second_started.set()
            yield PausedConnection(conn)

    def run(role, operation):
        local.role = role
        if operation == "revoke":
            return PlatformMemberStore(api.db).revoke(
                target_id, actor_tenant_id=actor_id
            )
        if write == "session":
            return identity.create_session(token_hash, target_id, 3600)
        try:
            return grant_viewer()
        except Rejected:
            return "rejected"

    monkeypatch.setattr(api.db, "transaction", controlled_transaction)
    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        first_result = pool.submit(run, "first", first)
        try:
            assert locked.wait(5), "first operation did not lock the tenant"
            second_result = pool.submit(
                run, "second", "revoke" if first == "write" else "write"
            )
            assert second_started.wait(5)
            deadline = time.monotonic() + 5
            while True:
                with transaction() as conn:
                    blockers = conn.execute(
                        "SELECT pg_blocking_pids(%s) AS pids", (pids["second"],)
                    ).fetchone()["pids"]
                if pids["first"] in blockers:
                    break
                assert time.monotonic() < deadline, "second operation did not wait"
                time.sleep(0.01)
        finally:
            release.set()
        results = (first_result.result(timeout=10), second_result.result(timeout=10))

    if first == "write":
        assert results == (write != "existing-viewer", True)
    else:
        assert results == (True, False if write == "session" else "rejected")
    assert identity.tenant(target_id).access_level == "pending"
    assert identity.session_tenant(token_hash) is None
    assert access.workspace(target_id, admin.workspace_id) is None
    with transaction() as conn:
        session = conn.execute(
            "SELECT revoked_at FROM sessions WHERE token_hash = %s", (token_hash,)
        ).fetchone()
        if write == "session" and first == "write":
            assert session is not None and session["revoked_at"] is not None
        else:
            assert session is None
        audits = conn.execute(
            "SELECT action FROM audit_log "
            "WHERE action IN ('workspace.viewer.granted', 'workspace.viewer.revoked') "
            "ORDER BY id"
        ).fetchall()
    expected = (
        ["workspace.viewer.granted", "workspace.viewer.revoked"]
        if write == "existing-viewer" or (write == "viewer" and first == "write")
        else []
    )
    assert [row["action"] for row in audits] == expected
    AdmissionStore(api.db).admit(801, admin_tenant_id=actor_id)
    assert identity.tenant(target_id).access_level == "member"
    assert identity.session_tenant(token_hash) is None
    assert access.workspace(target_id, admin.workspace_id) is None


def test_approval_restores_pending_tenant_without_revocation_marker(api):
    admin, target, _ = _world(api)
    target_id = target.me["tenant"]["id"]
    assert admin.post(f"{MEMBERS}/{target_id}/revoke").status_code == 200
    # Reproduce the markerless entry left by a sign-in on an older deployment.
    api.db.execute("DELETE FROM waitlist WHERE github_user_id = 801")
    _, response = _callback(api, "target")
    assert response.headers["location"].endswith("/signin?waitlist=1&login=target")
    with api.db.transaction() as conn:
        assert (
            conn.execute(
                "SELECT revoked_tenant_id FROM waitlist WHERE github_user_id = 801"
            ).fetchone()["revoked_tenant_id"]
            is None
        )
    assert admin.post(f"{MEMBERS}/pending/801/approve").status_code == 200
    assert IdentityStore(api.db).tenant(target_id).access_level == "member"
    assert IdentityStore(api.db).workspaces(target_id)[0].id == target.workspace_id
    with api.db.transaction() as conn:
        assert (
            conn.execute("SELECT 1 FROM waitlist WHERE github_user_id = 801").fetchone()
            is None
        )
        assert (
            str(
                conn.execute(
                    "SELECT admitted_by FROM waitlist_admissions WHERE tenant_id = %s",
                    (target_id,),
                ).fetchone()["admitted_by"]
            )
            == admin.me["tenant"]["id"]
        )
        audits = conn.execute(
            "SELECT detail FROM audit_log WHERE action = 'waitlist.admitted' "
            "AND tenant_id = %s ORDER BY id",
            (target_id,),
        ).fetchall()
    assert len(audits) == 1
    assert audits[0]["detail"]["restored"] is True
    assert audits[0]["detail"]["from"] == "pending"
    assert audits[0]["detail"]["to"] == "member"
