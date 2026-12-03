"""Control spec 061 US8: runner attachments and shadow rows."""

from __future__ import annotations

import concurrent.futures
import hashlib
import threading
import time
import uuid

import pytest

from atc.db import NotFound, Rejected
from atc.store import JobStore, WorkspaceStore
from atc.store.project_members import ProjectMemberStore
from atc.store.project_runners import ProjectRunnerStore
from atc.store.runners import RunnerStore, status
from atc.store.workspace_access import WorkspaceAccessStore
from tests import factories
from tests.conftest import requires_db

pytestmark = requires_db


def _setup(db):
    owner, workspace = factories.tenant(db, "example-user", 801)
    member, member_workspace = factories.tenant(db, "carol", 802)
    repo_a = factories.repo(8011, "acme/a")
    repo_b = factories.repo(8012, "acme/b")
    control = factories.repo(8013, "acme/control")
    factories.linked_org(db, workspace.id, 8010, "acme", [repo_a, repo_b, control])
    project_a = factories.project(
        db,
        workspace.id,
        8010,
        [repo_a["id"]],
        slug="a",
        control_repo_id=control["id"],
    )
    project_b = factories.project(
        db,
        workspace.id,
        8010,
        [repo_b["id"]],
        slug="b",
        control_repo_id=control["id"],
    )
    members = ProjectMemberStore(db, workspace.id)
    assert members.grant(project_a.id, member.id, actor_tenant_id=owner.id)
    return (
        owner,
        workspace,
        member,
        member_workspace,
        project_a,
        project_b,
        repo_a,
        repo_b,
        control,
    )


def _runner(
    db,
    workspace_id,
    name,
    *,
    policy=None,
    repos=(),
    runtimes=("codex",),
    registered=True,
):
    store = RunnerStore(db, workspace_id)
    runner = store.create(
        name,
        policy=policy or {},
        max_concurrent_jobs=2,
        enrollment_hash=hashlib.sha256(f"{workspace_id}:{name}".encode()).hexdigest(),
    )
    if registered:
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
        runner = store.runner(runner.id)
    return runner


def _runner_audits(db):
    with db.transaction() as conn:
        return conn.execute(
            "SELECT tenant_id, action, detail FROM audit_log "
            "WHERE action LIKE 'project.runner.%%' ORDER BY id"
        ).fetchall()


def _attachment_state(db, workspace_id):
    with db.transaction() as conn:
        return {
            "attachments": conn.execute(
                "SELECT count(*) AS n FROM project_runners WHERE workspace_id = %s",
                (workspace_id,),
            ).fetchone()["n"],
            "shadows": conn.execute(
                "SELECT count(*) AS n FROM runners WHERE workspace_id = %s "
                "AND source_runner_id IS NOT NULL",
                (workspace_id,),
            ).fetchone()["n"],
            "audits": len(_runner_audits(db)),
        }


def _await_lock_waiter(db) -> None:
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        with db.transaction() as conn:
            waiting = conn.execute(
                "SELECT count(*) AS n FROM pg_stat_activity "
                "WHERE datname = current_database() AND wait_event_type = 'Lock'"
            ).fetchone()["n"]
        if waiting:
            return
        time.sleep(0.02)
    raise AssertionError("attach never queued on the project lock")


def test_attach_creates_attachment_shadow_and_audit(db):
    (
        _owner,
        workspace,
        member,
        member_workspace,
        project_a,
        _project_b,
        repo_a,
        _repo_b,
        control,
    ) = _setup(db)
    source = _runner(db, member_workspace.id, "macmini")
    store = ProjectRunnerStore(db, workspace.id)

    attached = store.attach(
        project_a.id,
        member_workspace.id,
        source.id,
        actor_tenant_id=member.id,
    )
    assert attached.created
    with db.transaction() as conn:
        relation = conn.execute(
            "SELECT * FROM project_runners WHERE workspace_id = %s",
            (workspace.id,),
        ).fetchone()
        shadow = conn.execute(
            "SELECT * FROM runners WHERE workspace_id = %s AND id = %s",
            (workspace.id, attached.shadow_id),
        ).fetchone()
        capability = conn.execute(
            "SELECT inventory FROM runner_capabilities WHERE runner_id = %s",
            (attached.shadow_id,),
        ).fetchone()
        credential = conn.execute(
            "SELECT 1 FROM runner_credentials WHERE runner_id = %s",
            (attached.shadow_id,),
        ).fetchone()
        enrollment = conn.execute(
            "SELECT 1 FROM runner_enrollments WHERE runner_id = %s",
            (attached.shadow_id,),
        ).fetchone()
    assert str(relation["attached_by"]) == member.id
    assert relation["runner_workspace_id"] == uuid.UUID(member_workspace.id)
    assert relation["runner_id"] == uuid.UUID(source.id)
    assert shadow["name"] == "carol/macmini"
    assert str(shadow["source_workspace_id"]) == member_workspace.id
    assert str(shadow["source_runner_id"]) == source.id
    assert shadow["policy"] == {
        "repo_ids": sorted([repo_a["id"], control["id"]]),
        "runtimes": None,
    }
    for field in (
        "build_tag",
        "last_seen_at",
        "os",
        "arch",
        "protocol",
        "max_concurrent_jobs",
        "registered_at",
        "execution",
        "helper",
    ):
        assert shadow[field] == getattr(source, field, shadow[field])
    assert shadow["status"] == "online"
    assert tuple(shadow["labels"]) == source.labels
    assert capability["inventory"] == {}
    assert credential is enrollment is None

    unchanged = store.attach(
        project_a.id,
        member_workspace.id,
        source.id,
        actor_tenant_id=member.id,
    )
    assert unchanged == type(attached)(False, attached.shadow_id)
    audits = _runner_audits(db)
    assert [row["action"] for row in audits] == ["project.runner.attached"]
    assert str(audits[0]["tenant_id"]) == member.id
    assert audits[0]["detail"] == {
        "project_id": project_a.id,
        "runner_workspace_id": member_workspace.id,
        "runner_id": source.id,
        "shadow_runner_id": attached.shadow_id,
        "runner_owner_tenant_id": member.id,
    }


def test_union_policy_recompute_and_shadow_deletion(db):
    (
        owner,
        workspace,
        member,
        member_workspace,
        project_a,
        project_b,
        repo_a,
        repo_b,
        control,
    ) = _setup(db)
    members = ProjectMemberStore(db, workspace.id)
    assert members.grant(project_b.id, member.id, actor_tenant_id=owner.id)
    source = _runner(db, member_workspace.id, "macmini")
    store = ProjectRunnerStore(db, workspace.id)
    first = store.attach(
        project_a.id,
        member_workspace.id,
        source.id,
        actor_tenant_id=member.id,
    )
    second = store.attach(
        project_b.id,
        member_workspace.id,
        source.id,
        actor_tenant_id=member.id,
    )
    assert second.shadow_id == first.shadow_id
    assert RunnerStore(db, workspace.id).runner(first.shadow_id).policy["repo_ids"] == [
        repo_a["id"],
        repo_b["id"],
        control["id"],
    ]

    assert store.detach(project_a.id, source.id, actor_tenant_id=member.id)
    assert RunnerStore(db, workspace.id).runner(first.shadow_id).policy["repo_ids"] == [
        repo_b["id"],
        control["id"],
    ]
    job = factories.job(project_b.id)
    JobStore(db, workspace.id).create_job(job)
    attempt_id = str(uuid.uuid4())
    with db.transaction() as conn:
        conn.execute(
            "UPDATE jobs SET state = 'leased' WHERE workspace_id = %s AND id = %s",
            (workspace.id, job.id),
        )
        conn.execute(
            "INSERT INTO attempts (id, workspace_id, job_id, ordinal, runner_id, state) "
            "VALUES (%s, %s, %s, 1, %s, 'leased')",
            (attempt_id, workspace.id, job.id, first.shadow_id),
        )
        conn.execute(
            "INSERT INTO leases (job_id, workspace_id, attempt_id, runner_id, "
            "epoch, expires_at) VALUES (%s, %s, %s, %s, 1, "
            "CURRENT_TIMESTAMP + INTERVAL '5 minutes')",
            (job.id, workspace.id, attempt_id, first.shadow_id),
        )

    assert store.detach(project_b.id, source.id, actor_tenant_id=member.id)
    with pytest.raises(NotFound):
        RunnerStore(db, workspace.id).runner(first.shadow_id)
    with db.transaction() as conn:
        lease = conn.execute(
            "SELECT runner_id FROM leases WHERE workspace_id = %s AND job_id = %s",
            (workspace.id, job.id),
        ).fetchone()
    assert lease["runner_id"] == first.shadow_id
    assert not store.detach(project_b.id, source.id, actor_tenant_id=member.id)
    assert [row["action"] for row in _runner_audits(db)] == [
        "project.runner.attached",
        "project.runner.attached",
        "project.runner.detached",
        "project.runner.detached",
    ]


def test_project_repository_edits_recompute_shadow_policy(db):
    (
        _owner,
        workspace,
        member,
        member_workspace,
        project_a,
        _project_b,
        repo_a,
        repo_b,
        control,
    ) = _setup(db)
    source = _runner(db, member_workspace.id, "macmini")
    attached = ProjectRunnerStore(db, workspace.id).attach(
        project_a.id,
        member_workspace.id,
        source.id,
        actor_tenant_id=member.id,
    )
    projects = WorkspaceStore(db, workspace.id)

    projects.update_project(project_a.id, repo_ids=[repo_a["id"], repo_b["id"]])
    assert RunnerStore(db, workspace.id).runner(attached.shadow_id).policy[
        "repo_ids"
    ] == [repo_a["id"], repo_b["id"], control["id"]]

    projects.update_project(
        project_a.id,
        repo_ids=[repo_b["id"]],
        control_repo_id=repo_b["id"],
    )
    assert RunnerStore(db, workspace.id).runner(attached.shadow_id).policy[
        "repo_ids"
    ] == [repo_b["id"]]


def test_concurrent_project_repository_edits_preserve_shadow_union(db, monkeypatch):
    (
        owner,
        workspace,
        member,
        member_workspace,
        project_a,
        project_b,
        repo_a,
        repo_b,
        control,
    ) = _setup(db)
    members = ProjectMemberStore(db, workspace.id)
    assert members.grant(project_b.id, member.id, actor_tenant_id=owner.id)
    source = _runner(db, member_workspace.id, "macmini")
    runners = ProjectRunnerStore(db, workspace.id)
    attached = runners.attach(
        project_a.id,
        member_workspace.id,
        source.id,
        actor_tenant_id=member.id,
    )
    runners.attach(
        project_b.id,
        member_workspace.id,
        source.id,
        actor_tenant_id=member.id,
    )

    reached = [threading.Event(), threading.Event()]
    release = [threading.Event(), threading.Event()]
    call_count = 0
    call_lock = threading.Lock()
    original = RunnerStore.runner_in

    def pause_after_union(self, conn, runner_id, **kwargs):
        nonlocal call_count
        runner = original(self, conn, runner_id, **kwargs)
        if self.workspace_id != workspace.id or runner_id != attached.shadow_id:
            return runner
        with call_lock:
            index = call_count
            call_count += 1
        reached[index].set()
        assert release[index].wait(10)
        return runner

    monkeypatch.setattr(RunnerStore, "runner_in", pause_after_union)
    projects = WorkspaceStore(db, workspace.id)
    with concurrent.futures.ThreadPoolExecutor(2) as pool:
        edit_a = pool.submit(
            projects.update_project, project_a.id, repo_ids=[repo_b["id"]]
        )
        assert reached[0].wait(10)
        edit_b = pool.submit(
            projects.update_project, project_b.id, repo_ids=[repo_a["id"]]
        )

        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            if reached[1].is_set():
                break
            with db.transaction() as conn:
                waiting = conn.execute(
                    "SELECT count(*) AS n FROM pg_stat_activity "
                    "WHERE datname = current_database() "
                    "AND wait_event_type = 'Lock'"
                ).fetchone()["n"]
            if waiting:
                break
            time.sleep(0.02)
        else:
            raise AssertionError("second repository edit did not contend")

        release[0].set()
        edit_a.result(timeout=10)
        assert reached[1].wait(10)
        release[1].set()
        edit_b.result(timeout=10)

    monkeypatch.setattr(RunnerStore, "runner_in", original)
    assert RunnerStore(db, workspace.id).runner(attached.shadow_id).policy[
        "repo_ids"
    ] == [repo_a["id"], repo_b["id"], control["id"]]


def test_attached_serving_uses_current_source_state_and_revoke_removes_it(db):
    (
        owner,
        workspace,
        member,
        member_workspace,
        project_a,
        project_b,
        _repo_a,
        _repo_b,
        _control,
    ) = _setup(db)
    source_store = RunnerStore(db, member_workspace.id)
    source = _runner(db, member_workspace.id, "macmini")
    attached = ProjectRunnerStore(db, workspace.id).attach(
        project_a.id,
        member_workspace.id,
        source.id,
        actor_tenant_id=member.id,
    )
    store = ProjectRunnerStore(db, workspace.id)

    with db.transaction() as conn:
        conn.execute(
            "UPDATE runners SET last_seen_at = "
            "CURRENT_TIMESTAMP - INTERVAL '1 hour' WHERE id = ANY(%s)",
            ([source.id, attached.shadow_id],),
        )
    assert (
        store.serving(project_a.id, viewer_tenant_id=owner.id, online_window=300)[
            0
        ].status
        == "offline"
    )

    source_store.touch(source.id)
    current_source = source_store.runner(source.id)
    refreshed = store.serving(
        project_a.id, viewer_tenant_id=owner.id, online_window=300
    )[0]
    assert refreshed.status == "online"
    assert refreshed.last_seen_at == current_source.last_seen_at

    assert ProjectMemberStore(db, workspace.id).grant(
        project_b.id, member.id, actor_tenant_id=owner.id
    )
    second = store.attach(
        project_b.id,
        member_workspace.id,
        source.id,
        actor_tenant_id=member.id,
    )
    assert second.shadow_id == attached.shadow_id

    source_store.revoke(source.id)
    revoked = source_store.runner(source.id)
    assert revoked.revoked_at is not None
    assert status(revoked, 300) == "revoked"
    assert (
        store.serving(project_a.id, viewer_tenant_id=owner.id, online_window=300) == []
    )
    with db.transaction() as conn:
        assert (
            conn.execute(
                "SELECT count(*) AS n FROM project_runners "
                "WHERE runner_workspace_id = %s AND runner_id = %s",
                (member_workspace.id, source.id),
            ).fetchone()["n"]
            == 0
        )
        assert (
            conn.execute(
                "SELECT 1 FROM runners WHERE id = %s", (attached.shadow_id,)
            ).fetchone()
            is None
        )


def test_attach_waiting_behind_membership_revoke_rechecks_authorization(
    db, monkeypatch
):
    (
        owner,
        workspace,
        member,
        member_workspace,
        project_a,
        _project_b,
        _repo_a,
        _repo_b,
        _control,
    ) = _setup(db)
    source = _runner(db, member_workspace.id, "macmini")
    members = ProjectMemberStore(db, workspace.id)
    runners = ProjectRunnerStore(db, workspace.id)
    revoked = threading.Event()
    release = threading.Event()
    original = ProjectRunnerStore.detach_for_member

    def pause_after_revoke(self, conn, project_id, tenant_id, **kwargs):
        revoked.set()
        assert release.wait(10)
        return original(self, conn, project_id, tenant_id, **kwargs)

    monkeypatch.setattr(ProjectRunnerStore, "detach_for_member", pause_after_revoke)
    with concurrent.futures.ThreadPoolExecutor(2) as pool:
        revoke = pool.submit(
            members.revoke,
            project_a.id,
            member.id,
            actor_tenant_id=owner.id,
        )
        assert revoked.wait(10)
        attach = pool.submit(
            runners.attach,
            project_a.id,
            member_workspace.id,
            source.id,
            actor_tenant_id=member.id,
        )
        _await_lock_waiter(db)
        release.set()
        assert revoke.result(timeout=10)
        with pytest.raises(NotFound):
            attach.result(timeout=10)
    assert _attachment_state(db, workspace.id)["attachments"] == 0


def test_attach_refusals_write_nothing(db):
    (
        owner,
        workspace,
        member,
        member_workspace,
        project_a,
        _project_b,
        repo_a,
        _repo_b,
        _control,
    ) = _setup(db)
    dave, dave_workspace = factories.tenant(db, "dave", 803)
    viewer, viewer_workspace = factories.tenant(db, "viewer", 804)
    foreign = _runner(db, dave_workspace.id, "foreign", registered=False)
    member_runner = _runner(db, member_workspace.id, "member", registered=False)
    owner_runner = _runner(
        db,
        workspace.id,
        "owner",
        policy={"repo_ids": [repo_a["id"]]},
        registered=False,
    )
    viewer_runner = _runner(db, viewer_workspace.id, "viewer", registered=False)
    assert WorkspaceAccessStore(db).grant_viewer(
        workspace.id,
        viewer.id,
        owner_github_user_id=801,
        operator="acceptance-test",
        reason="read only",
    )
    store = ProjectRunnerStore(db, workspace.id)
    before = _attachment_state(db, workspace.id)

    with pytest.raises(NotFound):
        store.attach(
            project_a.id,
            dave_workspace.id,
            foreign.id,
            actor_tenant_id=member.id,
        )
    with pytest.raises(Rejected, match="serve this project through their policy"):
        store.attach(
            project_a.id,
            workspace.id,
            owner_runner.id,
            actor_tenant_id=owner.id,
        )
    with pytest.raises(NotFound):
        store.attach(
            project_a.id,
            dave_workspace.id,
            foreign.id,
            actor_tenant_id=dave.id,
        )
    with pytest.raises(NotFound):
        store.attach(
            project_a.id,
            viewer_workspace.id,
            viewer_runner.id,
            actor_tenant_id=viewer.id,
        )
    assert _attachment_state(db, workspace.id) == before
    assert RunnerStore(db, member_workspace.id).runner(member_runner.id)


def test_serving_list_revoke_detaches_and_cascades(db):
    (
        owner,
        workspace,
        member,
        member_workspace,
        project_a,
        _project_b,
        repo_a,
        repo_b,
        _control,
    ) = _setup(db)
    with db.transaction() as conn:
        conn.execute(
            "UPDATE tenants SET avatar_url = %s WHERE id = %s",
            ("https://avatars.example/carol", member.id),
        )
    source = _runner(db, member_workspace.id, "macmini")
    studio = _runner(
        db,
        workspace.id,
        "studio",
        policy={"repo_ids": [repo_a["id"]]},
        repos=[repo_a["full_name"]],
        runtimes=("claude", "codex"),
    )
    _runner(
        db,
        workspace.id,
        "lab",
        policy={"repo_ids": [repo_b["id"]]},
        repos=[repo_b["full_name"]],
    )
    store = ProjectRunnerStore(db, workspace.id)
    attached = store.attach(
        project_a.id,
        member_workspace.id,
        source.id,
        actor_tenant_id=member.id,
    )

    owner_view = store.serving(
        project_a.id, viewer_tenant_id=owner.id, online_window=300
    )
    assert [(item.name, item.attached, item.mine) for item in owner_view] == [
        ("studio", False, True),
        ("carol/macmini", True, False),
    ]
    assert owner_view[0].runner_id == studio.id
    assert owner_view[0].owner.login == "example-user"
    assert owner_view[0].runtimes == ("claude", "codex")
    assert owner_view[1].owner.login == "carol"
    assert owner_view[1].runner_id == source.id
    assert owner_view[1].runtimes == ("codex",)
    assert owner_view[1].owner.avatar_url == "https://avatars.example/carol"
    member_view = store.serving(
        project_a.id, viewer_tenant_id=member.id, online_window=300
    )
    assert [item.mine for item in member_view] == [False, True]

    assert ProjectMemberStore(db, workspace.id).revoke(
        project_a.id, member.id, actor_tenant_id=owner.id
    )
    assert _attachment_state(db, workspace.id)["attachments"] == 0
    with pytest.raises(NotFound):
        RunnerStore(db, workspace.id).runner(attached.shadow_id)
    assert _runner_audits(db)[-1]["action"] == "project.runner.detached"
    assert str(_runner_audits(db)[-1]["tenant_id"]) == owner.id

    members = ProjectMemberStore(db, workspace.id)
    assert members.grant(project_a.id, member.id, actor_tenant_id=owner.id)
    attached = store.attach(
        project_a.id,
        member_workspace.id,
        source.id,
        actor_tenant_id=member.id,
    )
    with db.transaction() as conn:
        conn.execute(
            "DELETE FROM runners WHERE workspace_id = %s AND id = %s",
            (member_workspace.id, source.id),
        )
        assert (
            conn.execute(
                "SELECT 1 FROM project_runners WHERE runner_id = %s", (source.id,)
            ).fetchone()
            is None
        )
        assert (
            conn.execute(
                "SELECT 1 FROM runners WHERE id = %s", (attached.shadow_id,)
            ).fetchone()
            is None
        )

    replacement = _runner(db, member_workspace.id, "replacement", registered=False)
    attached = store.attach(
        project_a.id,
        member_workspace.id,
        replacement.id,
        actor_tenant_id=member.id,
    )
    WorkspaceStore(db, workspace.id).delete_project(project_a.id)
    with db.transaction() as conn:
        assert (
            conn.execute(
                "SELECT 1 FROM project_runners WHERE project_id = %s", (project_a.id,)
            ).fetchone()
            is None
        )
        assert (
            conn.execute(
                "SELECT 1 FROM runners WHERE id = %s", (attached.shadow_id,)
            ).fetchone()
            is None
        )
