"""Spec 097 FR-008: concurrent cleanup of opposite workspace access kinds."""

from __future__ import annotations

import concurrent.futures
import contextlib
import threading
import time

import pytest

from atc.store import IdentityStore
from atc.store.admissions import AdmissionStore
from atc.store.platform_members import PlatformMemberStore
from atc.store.project_members import ProjectMemberStore
from atc.store.workspace_access import WorkspaceAccessStore
from tests.conftest import requires_db
from tests.test_admin_members import _admin, _owned_project, _pending, _user

pytestmark = requires_db


@pytest.mark.parametrize("first_target", [0, 1], ids=["member-first", "viewer-first"])
def test_cross_workspace_revocations_complete(api, monkeypatch, first_target):
    admin = _admin(api)
    actor_id = admin.me["tenant"]["id"]
    identity = IdentityStore(api.db)
    access = WorkspaceAccessStore(api.db)
    owners = sorted(
        [_user(api, "owner-x", 901), _user(api, "owner-y", 902)],
        key=lambda owner: owner.workspace_id,
    )
    projects = [_owned_project(api, owner, 910 + i) for i, owner in enumerate(owners)]
    targets = [_user(api, "target-a", 903), _user(api, "target-b", 904)]
    target_ids = [target.me["tenant"]["id"] for target in targets]
    for i, target_id in enumerate(target_ids):
        _pending(api, 903 + i, f"target-{'ab'[i]}")
        AdmissionStore(api.db).admit(903 + i, admin_tenant_id=actor_id)
        assert ProjectMemberStore(api.db, owners[i].workspace_id).grant(
            projects[i].id, target_id, actor_tenant_id=actor_id
        )
        viewer_owner = owners[1 - i]
        assert access.grant_viewer(
            viewer_owner.workspace_id,
            target_id,
            owner_github_user_id=identity.tenant(
                viewer_owner.me["tenant"]["id"]
            ).github_user_id,
            operator=actor_id,
            reason="cross-workspace revocation regression",
        )

    transaction = api.db.transaction
    local = threading.local()
    locked, second_started, release = (threading.Event() for _ in range(3))
    pids = {}

    def pause_after_cleanup(method):
        def cleanup(*args, **kwargs):
            result = method(*args, **kwargs)
            if getattr(local, "role", None) == "first" and not locked.is_set():
                assert result
                locked.set()
                assert release.wait(10), "first revocation was not released"
            return result

        return cleanup

    @contextlib.contextmanager
    def controlled_transaction(**kwargs):
        with transaction(**kwargs) as conn:
            role = getattr(local, "role", None)
            if role:
                conn.execute("SET LOCAL statement_timeout = '10s'")
                pids[role] = conn.info.backend_pid
                if role == "second":
                    second_started.set()
            yield conn

    def revoke(role, index):
        local.role = role
        return PlatformMemberStore(api.db).revoke(
            target_ids[index], actor_tenant_id=actor_id
        )

    monkeypatch.setattr(
        ProjectMemberStore,
        "revoke_in",
        pause_after_cleanup(ProjectMemberStore.revoke_in),
    )
    monkeypatch.setattr(
        WorkspaceAccessStore,
        "revoke_viewer_in",
        pause_after_cleanup(WorkspaceAccessStore.revoke_viewer_in),
    )
    monkeypatch.setattr(api.db, "transaction", controlled_transaction)
    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(revoke, "first", first_target)
        try:
            assert locked.wait(5), "first revocation did not clean up workspace access"
            second = pool.submit(revoke, "second", 1 - first_target)
            assert second_started.wait(5)
            assert pids["first"] != pids["second"]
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
        # With separate membership/Viewer passes each transaction now owns
        # one workspace and waits on the other, so PostgreSQL aborts one.
        assert first.result(timeout=10) is True
        assert second.result(timeout=10) is True

    for i, target_id in enumerate(target_ids):
        assert identity.tenant(target_id).access_level == "pending"
        assert identity.workspaces(target_id)[0].id == targets[i].workspace_id
        for owner in owners:
            assert access.workspace(target_id, owner.workspace_id) is None
        with transaction() as conn:
            assert (
                conn.execute(
                    "SELECT 1 FROM sessions WHERE tenant_id = %s AND revoked_at IS NULL",
                    (target_id,),
                ).fetchone()
                is None
            )
            assert (
                conn.execute(
                    "SELECT 1 FROM waitlist_admissions WHERE tenant_id = %s",
                    (target_id,),
                ).fetchone()
                is None
            )
            assert (
                conn.execute(
                    "SELECT 1 FROM waitlist WHERE revoked_tenant_id = %s", (target_id,)
                ).fetchone()
                is not None
            )
            audits = conn.execute(
                "SELECT action FROM audit_log WHERE "
                "(detail->>'target_tenant_id' = %s OR detail->>'target' = %s) "
                "AND action IN ('project.member.revoked', 'workspace.viewer.revoked', "
                "'platform.access.revoked') ORDER BY action",
                (target_id, target_id),
            ).fetchall()
        assert [row["action"] for row in audits] == [
            "platform.access.revoked",
            "project.member.revoked",
            "workspace.viewer.revoked",
        ]
        AdmissionStore(api.db).admit(903 + i, admin_tenant_id=actor_id)
        assert identity.tenant(target_id).access_level == "member"
        for owner in owners:
            assert access.workspace(target_id, owner.workspace_id) is None
    for owner, project in zip(owners, projects, strict=True):
        assert ProjectMemberStore(api.db, owner.workspace_id).members(project.id) == []
