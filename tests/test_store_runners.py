"""`RunnerStore.add_ready_repo`: the `prepare_repo` settler's store-level
merge (spec prepare-repo.md §Settling). Covers the "policy ∩ reported"
invariant (FR-009) and the workspace scoping every store path must honour.
"""

from __future__ import annotations

import hashlib

from atc.store.runners import RunnerStore
from tests import factories as f
from tests.conftest import requires_db

pytestmark = requires_db


def _runner(db, ws_id, name, *, policy=None):
    return RunnerStore(db, ws_id).create(
        name,
        policy=policy or {},
        max_concurrent_jobs=1,
        enrollment_hash=hashlib.sha256(
            f"add-ready-repo-{ws_id}-{name}".encode()
        ).hexdigest(),
    )


def test_merge_adds_the_repo_and_is_idempotent(db):
    ws_id, project, _jobs = f.workspace_with_project(db, "alice", 1)
    repo_id = project.repo_ids[0]
    store = RunnerStore(db, ws_id)
    runner = _runner(db, ws_id, "r")
    store.register(
        runner.id,
        os=None,
        arch=None,
        protocol=3,
        build_tag=None,
        labels=[],
        max_concurrent_jobs=1,
        repos_ready=[],
        runtimes_ready=[],
    )

    with db.transaction() as conn:
        assert store.add_ready_repo(conn, runner.id, repo_id) is True
    first = store.runner(runner.id).capabilities

    with db.transaction() as conn:
        assert store.add_ready_repo(conn, runner.id, repo_id) is True
    second = store.runner(runner.id).capabilities

    assert first["repo_ids"] == [repo_id]
    assert first["repos"] == ["alice-org/app"]
    assert second == first  # calling again changes nothing


def test_no_capabilities_row_refuses_and_writes_nothing(db):
    ws_id, project, _jobs = f.workspace_with_project(db, "alice", 1)
    repo_id = project.repo_ids[0]
    store = RunnerStore(db, ws_id)
    runner = _runner(db, ws_id, "r")  # created, never registered: no capabilities row

    with db.transaction() as conn:
        assert store.add_ready_repo(conn, runner.id, repo_id) is False

    with db.transaction() as conn:
        row = conn.execute(
            "SELECT 1 FROM runner_capabilities WHERE runner_id = %s", (runner.id,)
        ).fetchone()
    assert row is None


def test_a_repo_outside_the_runners_policy_is_refused(db):
    _tenant, workspace = f.tenant(db, "alice", 1)
    ws_id = workspace.id
    r_a = f.repo(101, "acme/api")
    r_b = f.repo(102, "acme/ctl")
    f.linked_org(db, ws_id, 900, "acme", [r_a, r_b])
    project = f.project(
        db, ws_id, 900, [r_a["id"]], control_repo_id=r_b["id"], slug="beta"
    )
    store = RunnerStore(db, ws_id)
    runner = _runner(db, ws_id, "r", policy={"repo_ids": [r_a["id"]]})
    store.register(
        runner.id,
        os=None,
        arch=None,
        protocol=3,
        build_tag=None,
        labels=[],
        max_concurrent_jobs=1,
        repos_ready=[],
        runtimes_ready=[],
    )
    before = store.runner(runner.id).capabilities

    with db.transaction() as conn:
        assert store.add_ready_repo(conn, runner.id, r_b["id"]) is False

    assert store.runner(runner.id).capabilities == before
    assert project.control_repo_id == r_b["id"]


def test_a_different_workspaces_store_cannot_touch_the_row(db):
    ws_a, project_a, _jobs_a = f.workspace_with_project(db, "alice", 1)
    _tenant_b, workspace_b = f.tenant(db, "bob", 2)
    ws_b = workspace_b.id
    repo_id = project_a.repo_ids[0]
    store_a = RunnerStore(db, ws_a)
    runner = _runner(db, ws_a, "r")
    store_a.register(
        runner.id,
        os=None,
        arch=None,
        protocol=3,
        build_tag=None,
        labels=[],
        max_concurrent_jobs=1,
        repos_ready=[],
        runtimes_ready=[],
    )
    before = store_a.runner(runner.id).capabilities

    store_b = RunnerStore(db, ws_b)
    with db.transaction() as conn:
        assert store_b.add_ready_repo(conn, runner.id, repo_id) is False

    assert store_a.runner(runner.id).capabilities == before


# ── runtime login state (spec 029 US1) ────────────────────────────────────────


def _register(store, runner_id, runtime_auth):
    store.register(
        runner_id,
        os=None,
        arch=None,
        protocol=18,
        build_tag=None,
        labels=[],
        max_concurrent_jobs=1,
        repos_ready=[],
        runtimes_ready=["claude", "codex"],
        runtime_auth=runtime_auth,
    )
    return store.runner(runner_id).capabilities


def test_register_keeps_failed_since_across_consecutive_failures(db):
    ws_id, _project, _jobs = f.workspace_with_project(db, "alice", 1)
    store = RunnerStore(db, ws_id)
    runner = _runner(db, ws_id, "r")
    failed = {"codex": {"state": "failed", "detail": "401"}}
    first = _register(store, runner.id, failed)["runtime_auth"]["codex"]
    second = _register(store, runner.id, failed)["runtime_auth"]["codex"]
    assert first["failed_since"] and second["failed_since"] == first["failed_since"]
    assert second["reported_at"] >= first["reported_at"]
    # A pass in between starts a new failure.
    ok = _register(store, runner.id, {"codex": {"state": "ok"}})["runtime_auth"]
    assert ok["codex"]["failed_since"] is None
    again = _register(store, runner.id, failed)["runtime_auth"]["codex"]
    assert again["failed_since"] > first["failed_since"]


def test_a_policy_edit_keeps_the_stored_login_state(db):
    ws_id, _project, _jobs = f.workspace_with_project(db, "alice", 1)
    store = RunnerStore(db, ws_id)
    runner = _runner(db, ws_id, "r")
    caps = _register(
        store,
        runner.id,
        {"claude": {"state": "ok"}, "codex": {"state": "failed", "detail": "401"}},
    )
    assert caps["runtimes"] == ["claude"]
    after = store.update(
        runner.id, name="renamed", policy={"runtimes": ["claude", "codex"]}
    )
    assert after.capabilities["runtime_auth"] == caps["runtime_auth"]
    # The edit recomputes from the stored report, which left codex out.
    assert after.capabilities["runtimes"] == ["claude"]
