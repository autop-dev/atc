"""Per-project limits on one source runner and all of its shadows."""

from __future__ import annotations

import uuid

from atc.protocol import PROTOCOL_MAX
from atc.store import JobStore, WorkspaceStore
from atc.store.leases import LeaseStore
from atc.store.project_members import ProjectMemberStore
from atc.store.project_runners import ProjectRunnerStore
from atc.store.records import JobRecord
from tests import factories
from tests.conftest import requires_db
from tests.runnerworld import API_REPO, CTL_REPO, _noop, _runner

pytestmark = requires_db

READY = ("acme/api", "acme/control")


def _owner_id(api, workspace_id: str) -> str:
    with api.db.transaction() as conn:
        return str(
            conn.execute(
                "SELECT tenant_id FROM workspaces WHERE id = %s", (workspace_id,)
            ).fetchone()["tenant_id"]
        )


def _project_b(api, owner) -> str:
    return factories.project(
        api.db,
        owner.workspace_id,
        820,
        [API_REPO["id"]],
        slug=f"b-{uuid.uuid4().hex[:8]}",
        control_repo_id=CTL_REPO["id"],
    ).id


def _enroll(api, owner, name: str, cap: int):
    info, client = _runner(api, owner, name, max_concurrent_jobs=cap)
    response = client.register(
        repos_ready=list(READY),
        runtimes_ready=["claude"],
        max_concurrent_jobs=cap,
    )
    assert response.status_code == 200, response.text
    return info, client


def _set_limit(api, owner, project_id: str, runner_id: str, limit: int | None):
    return ProjectRunnerStore(api.db, owner.workspace_id).set_limit(
        project_id,
        runner_id,
        limit,
        actor_tenant_id=_owner_id(api, owner.workspace_id),
        online_window=300,
    )


def _job(
    project_id: str, kind: str = "noop", *, repo_id: int | None = None, packet=None
):
    return JobRecord(
        id=str(uuid.uuid4()),
        idempotency_key=str(uuid.uuid4()),
        project_id=project_id,
        kind=kind,
        target="acme/api",
        priority="P1",
        state="queued",
        packet=packet or {},
        repo_id=repo_id,
        runtime=None,
        mutating=False,
    )


def _claim(store: LeaseStore, runner_id: str, cap: int, *, kinds=None):
    return store.claim_next(
        runner_id,
        lease_seconds=300,
        repo_ids=[API_REPO["id"], CTL_REPO["id"]],
        runtimes=["claude"],
        online_window=300,
        max_concurrent_jobs=cap,
        protocol=PROTOCOL_MAX,
        runner_tag="autop-runner/test",
        plane_tag="atc/test",
        request_id=None,
        kinds=kinds,
    )


def _live_projects(api) -> list[str]:
    with api.db.transaction() as conn:
        return [
            str(row["project_id"])
            for row in conn.execute(
                "SELECT j.project_id FROM leases l JOIN jobs j "
                "ON j.workspace_id = l.workspace_id AND j.id = l.job_id "
                "WHERE l.expires_at > CURRENT_TIMESTAMP ORDER BY j.created_at"
            ).fetchall()
        ]


def test_limit_one_caps_project_and_fills_other_slots(runner_world):
    api, owner, project_a = runner_world
    project_b = _project_b(api, owner)
    info, _client = _enroll(api, owner, "wide", 5)
    _set_limit(api, owner, project_a, info["id"], 1)
    jobs = JobStore(api.db, owner.workspace_id)
    project_a_jobs = [jobs.create_job(_job(project_a)) for _ in range(3)]
    for _ in range(2):
        jobs.create_job(_job(project_b))
    leases = LeaseStore(api.db, owner.workspace_id)

    claimed = [_claim(leases, info["id"], 5) for _ in range(5)]

    assert [result is not None for result in claimed] == [
        True,
        True,
        True,
        False,
        False,
    ]
    assert _live_projects(api).count(project_a) == 1
    assert _live_projects(api).count(project_b) == 2
    assert [jobs.get_job(job.id).state for job in project_a_jobs].count("queued") == 2


def test_next_job_claimed_after_terminal(runner_world):
    api, owner, project = runner_world
    info, _client = _enroll(api, owner, "terminal", 5)
    _set_limit(api, owner, project, info["id"], 1)
    jobs = JobStore(api.db, owner.workspace_id)
    first = jobs.create_job(_job(project))
    second = jobs.create_job(_job(project))
    leases = LeaseStore(api.db, owner.workspace_id)

    held, _ = _claim(leases, info["id"], 5)
    assert held.job_id == first.id
    assert _claim(leases, info["id"], 5) is None
    jobs.complete_attempt(held.attempt_id)
    following, _ = _claim(leases, info["id"], 5)
    assert following.job_id == second.id


def test_no_limit_claims_as_before(runner_world):
    api, owner, project = runner_world
    info, _client = _enroll(api, owner, "unlimited", 3)
    jobs = JobStore(api.db, owner.workspace_id)
    created = [jobs.create_job(_job(project)) for _ in range(3)]
    leases = LeaseStore(api.db, owner.workspace_id)

    claimed = [_claim(leases, info["id"], 3) for _ in range(3)]
    assert [result[0].job_id for result in claimed] == [job.id for job in created]
    assert _claim(leases, info["id"], 3) is None


def test_attached_runner_counts_leases_across_group(runner_world):
    api, owner, project_a = runner_world
    api.fake.add_user("carol-limit", 9411)
    member, member_workspace = factories.tenant(api.db, "carol-limit", 9411)
    carol = api.sign_in("carol-limit")
    assert ProjectMemberStore(api.db, owner.workspace_id).grant(
        project_a, member.id, actor_tenant_id=_owner_id(api, owner.workspace_id)
    )
    source, client = _runner(api, carol, "attached", max_concurrent_jobs=3)
    ProjectRunnerStore(api.db, owner.workspace_id).attach(
        project_a,
        member_workspace.id,
        source["id"],
        actor_tenant_id=member.id,
    )
    own_repo = factories.repo(94111, "carol-limit/app")
    factories.linked_org(api.db, member_workspace.id, 94110, "carol-limit", [own_repo])
    own_project = factories.project(
        api.db, member_workspace.id, 94110, [own_repo["id"]]
    ).id
    registered = client.register(
        repos_ready=[*READY, own_repo["full_name"]], max_concurrent_jobs=3
    )
    assert registered.status_code == 200, registered.text
    _set_limit(api, owner, project_a, source["id"], 1)

    project_jobs = JobStore(api.db, owner.workspace_id)
    first = _noop(owner, project_a, repo_id=API_REPO["id"])
    packet = client.claim().json()["job"]
    assert packet["job_id"] == first["id"]
    second = _noop(owner, project_a, repo_id=API_REPO["id"])
    own = _noop(carol, own_project, repo_id=own_repo["id"])

    assert client.claim().json()["job"]["job_id"] == own["id"]
    assert client.claim().json()["job"] is None
    assert project_jobs.get_job(second["id"]).state == "queued"


def test_turns_and_maintenance_neither_counted_nor_limited(runner_world):
    api, owner, project = runner_world
    info, _client = _enroll(api, owner, "maintenance", 1)
    _set_limit(api, owner, project, info["id"], 1)
    jobs = JobStore(api.db, owner.workspace_id)
    regular = jobs.create_job(_job(project, repo_id=API_REPO["id"]))
    blocked = jobs.create_job(_job(project, repo_id=API_REPO["id"]))
    leases = LeaseStore(api.db, owner.workspace_id)
    first, _ = _claim(leases, info["id"], 1)
    assert first.job_id == regular.id
    prepare = jobs.create_job(
        _job(project, "prepare_repo", packet={"runner_id": info["id"]})
    )
    reap = jobs.create_job(_job(project, "reap_worktrees", repo_id=CTL_REPO["id"]))

    assert _claim(leases, info["id"], 1)[0].job_id == prepare.id
    assert _claim(leases, info["id"], 1)[0].job_id == reap.id
    authoring = jobs.create_job(_job(project, "authoring_turn"))
    turn, _ = _claim(leases, info["id"], 1, kinds=["authoring_turn"])
    assert turn.job_id == authoring.id
    jobs.complete_attempt(turn.attempt_id)
    setup = jobs.create_job(_job(project, "setup_turn"))
    setup_claim, _ = _claim(leases, info["id"], 1, kinds=["setup_turn"])
    assert setup_claim.job_id == setup.id
    assert jobs.get_job(blocked.id).state == "queued"


def test_runner_cap_bounds_a_larger_limit(runner_world):
    api, owner, project = runner_world
    info, _client = _enroll(api, owner, "bounded", 2)
    _set_limit(api, owner, project, info["id"], 8)
    jobs = JobStore(api.db, owner.workspace_id)
    for _ in range(3):
        jobs.create_job(_job(project))
    leases = LeaseStore(api.db, owner.workspace_id)

    assert _claim(leases, info["id"], 2) is not None
    assert _claim(leases, info["id"], 2) is not None
    assert _claim(leases, info["id"], 2) is None


def test_lowering_limit_keeps_leases_and_blocks_new(runner_world):
    api, owner, project = runner_world
    info, _client = _enroll(api, owner, "lowered", 3)
    _set_limit(api, owner, project, info["id"], 2)
    jobs = JobStore(api.db, owner.workspace_id)
    for _ in range(3):
        jobs.create_job(_job(project))
    leases = LeaseStore(api.db, owner.workspace_id)
    assert _claim(leases, info["id"], 3) is not None
    assert _claim(leases, info["id"], 3) is not None

    _set_limit(api, owner, project, info["id"], 1)
    assert len(_live_projects(api)) == 2
    assert _claim(leases, info["id"], 3) is None


def test_detach_and_delete_remove_limit(runner_world):
    api, owner, project = runner_world
    api.fake.add_user("detach-limit", 9412)
    member, member_workspace = factories.tenant(api.db, "detach-limit", 9412)
    person = api.sign_in("detach-limit")
    owner_id = _owner_id(api, owner.workspace_id)
    assert ProjectMemberStore(api.db, owner.workspace_id).grant(
        project, member.id, actor_tenant_id=owner_id
    )
    source, _client = _runner(api, person, "detachable")
    attachments = ProjectRunnerStore(api.db, owner.workspace_id)
    attachments.attach(
        project, member_workspace.id, source["id"], actor_tenant_id=member.id
    )
    _set_limit(api, owner, project, source["id"], 1)

    assert attachments.detach(project, source["id"], actor_tenant_id=owner_id)
    assert attachments.attach(
        project, member_workspace.id, source["id"], actor_tenant_id=member.id
    ).created
    serving = attachments.serving(project, viewer_tenant_id=owner_id, online_window=300)
    assert (
        next(
            item for item in serving if item.runner_id == source["id"]
        ).project_max_jobs
        is None
    )

    _set_limit(api, owner, project, source["id"], 1)
    api.db.execute(
        "DELETE FROM runners WHERE workspace_id = %s AND id = %s",
        (member_workspace.id, source["id"]),
    )
    with api.db.transaction() as conn:
        assert (
            conn.execute(
                "SELECT 1 FROM project_runner_limits WHERE runner_id = %s",
                (source["id"],),
            ).fetchone()
            is None
        )

    own, _client = _enroll(api, owner, "project-delete", 1)
    _set_limit(api, owner, project, own["id"], 1)
    WorkspaceStore(api.db, owner.workspace_id).delete_project(project)
    with api.db.transaction() as conn:
        assert (
            conn.execute(
                "SELECT 1 FROM project_runner_limits WHERE project_id = %s", (project,)
            ).fetchone()
            is None
        )
