"""Control spec 061 US9: a member runner serves attached projects by shadow."""

from __future__ import annotations

import concurrent.futures
import threading
import uuid

import pytest

from atc.api import runner_v1
from atc.store.leases import LeaseStore, expire_leases
from atc.store.project_members import ProjectMemberStore
from atc.store.project_runners import ProjectRunnerStore
from tests import factories
from tests.conftest import requires_db
from tests.harness import RunnerClient
from tests.runnerworld import API_REPO, CTL_REPO, _noop, _runner

pytestmark = requires_db


def _one(api, sql, params=()):
    with api.db.transaction() as conn:
        return conn.execute(sql, params).fetchone()


def _all(api, sql, params=()):
    with api.db.transaction() as conn:
        return conn.execute(sql, params).fetchall()


def _setup(runner_world, *, repos_ready=()):
    api, owner, project_a = runner_world
    api.fake.add_user("carol", 43)
    member_tenant, member_workspace = factories.tenant(api.db, "carol", 43)
    carol = api.sign_in("carol")
    owner_tenant_id = str(
        _one(
            api, "SELECT tenant_id FROM workspaces WHERE id = %s", (owner.workspace_id,)
        )["tenant_id"]
    )
    assert ProjectMemberStore(api.db, owner.workspace_id).grant(
        project_a, member_tenant.id, actor_tenant_id=owner_tenant_id
    )
    source, runner = _runner(api, carol, "macmini")
    attached = ProjectRunnerStore(api.db, owner.workspace_id).attach(
        project_a,
        member_workspace.id,
        source["id"],
        actor_tenant_id=member_tenant.id,
    )
    registered = runner.register(
        repos_ready=list(repos_ready),
        labels=["metal"],
        build_tag="autop-runner/shadow-test",
    )
    assert registered.status_code == 200, registered.text
    return api, owner, carol, project_a, source, runner, attached.shadow_id


def _shadow(api, shadow_id):
    return _one(
        api,
        """SELECT r.*, c.inventory FROM runners r
        LEFT JOIN runner_capabilities c ON c.runner_id = r.id WHERE r.id = %s""",
        (shadow_id,),
    )


def _unrelated_lease(api):
    api.fake.add_user("dave", 44)
    _tenant, workspace = factories.tenant(api.db, "dave", 44)
    dave = api.sign_in("dave")
    repo = factories.repo(8441, "dave/app")
    factories.linked_org(api.db, workspace.id, 844, "daveco", [repo])
    project = factories.project(api.db, workspace.id, 844, [repo["id"]]).id
    _source, runner = _runner(api, dave, "unrelated")
    registered = runner.register(repos_ready=[repo["full_name"]])
    assert registered.status_code == 200, registered.text
    job = _noop(dave, project, repo_id=repo["id"])
    packet = runner.claim().json()["job"]
    assert packet["job_id"] == job["id"]
    return runner, packet


def test_shadow_register_prepare_and_read_only_token(runner_world):
    api, owner, _carol, _project, source, runner, shadow_id = _setup(runner_world)
    source_row = _one(api, "SELECT * FROM runners WHERE id = %s", (source["id"],))
    shadow = _shadow(api, shadow_id)
    for field in ("status", "protocol", "build_tag", "labels", "last_seen_at"):
        assert shadow[field] == source_row[field]

    jobs = _all(
        api,
        "SELECT * FROM jobs WHERE workspace_id = %s AND kind = 'prepare_repo' "
        "ORDER BY target",
        (owner.workspace_id,),
    )
    assert [job["target"] for job in jobs] == ["acme/api", "acme/control"]
    assert {job["packet"]["runner_id"] for job in jobs} == {shadow_id}

    packet = runner.claim().json()["job"]
    assert packet["packet"]["runner_id"] == shadow_id
    token = runner.lease(packet, "token")
    assert token.status_code == 200, token.text
    assert token.json()["repo"] == packet["repo"]["full_name"]
    assert api.fake.minted[-1]["repository_ids"] == [packet["repo"]["id"]]
    assert api.fake.minted[-1]["permissions"] == {
        "contents": "read",
        "pull_requests": "read",
        "issues": "read",
    }
    finished = runner.lease(packet, "complete", outcome={})
    assert finished.status_code == 200, finished.text
    assert packet["repo"]["id"] in _shadow(api, shadow_id)["inventory"]["repo_ids"]

    registered = runner.register(repos_ready=[packet["repo"]["full_name"]])
    assert registered.status_code == 200
    assert packet["repo"]["full_name"] not in registered.json()["ignored"]["repos"]


def test_shadow_claims_only_attached_projects_under_one_cap(runner_world):
    api, owner, carol, project_a, _source, runner, shadow_id = _setup(
        runner_world, repos_ready=("acme/api", "acme/control")
    )
    project_b = factories.project(
        api.db,
        owner.workspace_id,
        820,
        [API_REPO["id"]],
        slug="b",
        control_repo_id=CTL_REPO["id"],
    ).id
    own_repo = factories.repo(8431, "carol/app")
    factories.linked_org(api.db, carol.workspace_id, 843, "carolco", [own_repo])
    own_project = factories.project(
        api.db, carol.workspace_id, 843, [own_repo["id"]]
    ).id
    registered = runner.register(repos_ready=["acme/api", "acme/control", "carol/app"])
    assert registered.status_code == 200
    api.db.execute("DELETE FROM jobs WHERE kind = 'prepare_repo'")

    own_job = _noop(carol, own_project)
    a_job = _noop(owner, project_a, repo_id=API_REPO["id"])
    b_job = _noop(owner, project_b, repo_id=CTL_REPO["id"])
    own_packet = runner.claim().json()["job"]
    assert own_packet["job_id"] == own_job["id"]
    assert runner.claim().json()["job"] is None
    assert runner.lease(own_packet, "complete", outcome={}).status_code == 200

    packet = runner.claim().json()["job"]
    assert packet["job_id"] == a_job["id"]
    lease = _one(api, "SELECT * FROM leases WHERE job_id = %s", (a_job["id"],))
    assert str(lease["workspace_id"]) == owner.workspace_id
    assert str(lease["runner_id"]) == shadow_id
    assert runner.lease(packet, "heartbeat").status_code == 200
    assert (
        runner.lease(
            packet,
            "events",
            events=[{"sequence": 1, "kind": "progress", "detail": {"step": 1}}],
        ).status_code
        == 200
    )
    assert runner.lease(packet, "token").status_code == 200

    unrelated_runner, unrelated_packet = _unrelated_lease(api)
    refused = (
        runner.lease(unrelated_packet, "heartbeat"),
        runner.lease(
            unrelated_packet,
            "events",
            events=[{"sequence": 1, "kind": "progress", "detail": {}}],
        ),
        runner.lease(unrelated_packet, "token"),
        runner.lease(unrelated_packet, "complete", outcome={}),
        runner.lease(unrelated_packet, "fail", outcome={}),
        runner.lease(unrelated_packet, "abandon", outcome={}),
    )
    assert [response.status_code for response in refused] == [404] * len(refused)
    assert (
        unrelated_runner.lease(unrelated_packet, "complete", outcome={}).status_code
        == 200
    )

    assert runner.lease(packet, "complete", outcome={}).status_code == 200

    failed = _noop(owner, project_a, repo_id=API_REPO["id"])
    failed_packet = runner.claim().json()["job"]
    assert failed_packet["job_id"] == failed["id"]
    assert runner.lease(failed_packet, "fail", outcome={}).status_code == 200

    abandoned = _noop(owner, project_a, repo_id=API_REPO["id"])
    api.db.execute(
        "UPDATE jobs SET max_attempts = 1 WHERE workspace_id = %s AND id = %s",
        (owner.workspace_id, abandoned["id"]),
    )
    abandoned_packet = runner.claim().json()["job"]
    assert abandoned_packet["job_id"] == abandoned["id"]
    assert runner.lease(abandoned_packet, "abandon", outcome={}).status_code == 200

    assert runner.claim().json()["job"] is None
    assert owner.get(owner.ws(f"/jobs/{b_job['id']}")).json()["state"] == "queued"

    missing = {"attempt_id": str(uuid.uuid4()), "epoch": 1}
    response = runner.post(f"/jobs/{uuid.uuid4()}/heartbeat", missing)
    assert response.status_code == 404


def test_detach_during_claim_revalidates_shadow_projects(runner_world, monkeypatch):
    api, owner, carol, project_a, source, runner, shadow_id = _setup(
        runner_world, repos_ready=("acme/api", "acme/control")
    )
    project_b = factories.project(
        api.db,
        owner.workspace_id,
        820,
        [API_REPO["id"]],
        slug="b",
        control_repo_id=CTL_REPO["id"],
    ).id
    owner_tenant_id = str(
        _one(
            api, "SELECT tenant_id FROM workspaces WHERE id = %s", (owner.workspace_id,)
        )["tenant_id"]
    )
    member_tenant_id = str(
        _one(
            api, "SELECT tenant_id FROM workspaces WHERE id = %s", (carol.workspace_id,)
        )["tenant_id"]
    )
    assert ProjectMemberStore(api.db, owner.workspace_id).grant(
        project_b, member_tenant_id, actor_tenant_id=owner_tenant_id
    )
    attached = ProjectRunnerStore(api.db, owner.workspace_id).attach(
        project_b,
        carol.workspace_id,
        source["id"],
        actor_tenant_id=member_tenant_id,
    )
    assert attached.shadow_id == shadow_id
    detached_job = _noop(owner, project_a, repo_id=API_REPO["id"])

    reached = threading.Event()
    release = threading.Event()
    original = LeaseStore.claim_next

    def pause_before_shadow_claim(self, claimed_runner_id, **kwargs):
        if claimed_runner_id == shadow_id:
            reached.set()
            assert release.wait(10)
        return original(self, claimed_runner_id, **kwargs)

    monkeypatch.setattr(LeaseStore, "claim_next", pause_before_shadow_claim)
    with concurrent.futures.ThreadPoolExecutor(1) as pool:
        pending = pool.submit(RunnerClient(api, runner.token).claim)
        assert reached.wait(10)
        assert ProjectRunnerStore(api.db, owner.workspace_id).detach(
            project_a, source["id"], actor_tenant_id=member_tenant_id
        )
        release.set()
        response = pending.result(timeout=10)
    assert response.status_code == 200, response.text
    assert response.json()["job"] is None
    assert (
        owner.get(owner.ws(f"/jobs/{detached_job['id']}")).json()["state"] == "queued"
    )


@pytest.mark.parametrize("stop", ["drain", "revoke"])
def test_source_stopped_during_long_poll_cannot_claim_shadow(
    runner_world, monkeypatch, stop
):
    api, owner, carol, project, source, runner, _shadow_id = _setup(
        runner_world, repos_ready=("acme/api", "acme/control")
    )
    monkeypatch.setattr(runner_v1, "CLAIM_POLL_SECONDS", 0.01)
    reached, release = threading.Event(), threading.Event()
    original = LeaseStore.claim_next
    source_polls = 0

    def pause_second_poll(self, claimed_runner_id, **kwargs):
        nonlocal source_polls
        if claimed_runner_id == source["id"]:
            source_polls += 1
            if source_polls == 2:
                reached.set()
                assert release.wait(10)
        return original(self, claimed_runner_id, **kwargs)

    monkeypatch.setattr(LeaseStore, "claim_next", pause_second_poll)
    with concurrent.futures.ThreadPoolExecutor(1) as pool:
        pending = pool.submit(RunnerClient(api, runner.token).claim, wait_seconds=1)
        try:
            assert reached.wait(10)
            job = _noop(owner, project, repo_id=API_REPO["id"])
            if stop == "drain":
                response = carol.post(
                    carol.ws(f"/runners/{source['id']}/drain"), json={"drain": True}
                )
                assert response.status_code == 200, response.text
            else:
                response = carol.delete(carol.ws(f"/runners/{source['id']}"))
                assert response.status_code == 204, response.text
        finally:
            release.set()
        response = pending.result(timeout=10)
    assert response.status_code == 200, response.text
    assert response.json()["job"] is None
    assert owner.get(owner.ws(f"/jobs/{job['id']}")).json()["state"] == "queued"
    assert _one(api, "SELECT 1 FROM leases WHERE job_id = %s", (job["id"],)) is None


@pytest.mark.parametrize("reattach", [False, True])
@pytest.mark.parametrize("sweep_expired", [False, True])
def test_detached_live_lease_counts_until_expiry(runner_world, reattach, sweep_expired):
    api, owner, carol, project, source, runner, shadow_id = _setup(
        runner_world, repos_ready=("acme/api", "acme/control")
    )
    job = _noop(owner, project, repo_id=API_REPO["id"])
    packet = runner.claim().json()["job"]
    assert packet["job_id"] == job["id"]
    detached = owner.delete(owner.ws(f"/projects/{project}/runners/{source['id']}"))
    assert detached.status_code == 204, detached.text
    assert _shadow(api, shadow_id) is None
    lease = _one(api, "SELECT * FROM leases WHERE job_id = %s", (job["id"],))
    assert str(lease["source_workspace_id"]) == carol.workspace_id
    assert str(lease["source_runner_id"]) == source["id"]
    # Attribution is for capacity only: detach still revokes lease API access.
    assert runner.lease(packet, "heartbeat").status_code == 404

    if reattach:
        attached = carol.post(
            owner.ws(f"/projects/{project}/runners"),
            json={"workspace_id": carol.workspace_id, "runner_id": source["id"]},
        )
        assert attached.status_code == 201, attached.text
        assert (
            runner.register(repos_ready=["acme/api", "acme/control"]).status_code == 200
        )
        waiting = _noop(owner, project, repo_id=API_REPO["id"])
    else:
        repo = factories.repo(8431, "carol/app")
        factories.linked_org(api.db, carol.workspace_id, 843, "carolco", [repo])
        own_project = factories.project(
            api.db, carol.workspace_id, 843, [repo["id"]]
        ).id
        assert runner.register(repos_ready=["carol/app"]).status_code == 200
        waiting = _noop(carol, own_project, repo_id=repo["id"])

    for _ in range(2):
        response = runner.claim(request_id=str(uuid.uuid4()))
        assert response.status_code == 200, response.text
        assert response.json()["job"] is None
    api.db.execute(
        "UPDATE leases SET expires_at = CURRENT_TIMESTAMP - INTERVAL '1 second' "
        "WHERE job_id = %s",
        (job["id"],),
    )
    if sweep_expired:
        assert expire_leases(api.db) == 1
    # Prefer the new job if expiry has requeued the detached read-only job.
    api.db.execute("UPDATE jobs SET priority = 'P0' WHERE id = %s", (waiting["id"],))
    response = runner.claim()
    assert response.status_code == 200, response.text
    assert response.json()["job"]["job_id"] == waiting["id"]


def test_claim_reloads_group_after_new_shadow_leases(runner_world, monkeypatch):
    api, owner, carol, owner_project, source, runner, _shadow_id = _setup(
        runner_world, repos_ready=("acme/api", "acme/control")
    )
    old_request_id = str(uuid.uuid4())
    reached = threading.Event()
    release = threading.Event()
    original = LeaseStore.claim_next

    def pause_old_source_claim(self, claimed_runner_id, **kwargs):
        if (
            claimed_runner_id == source["id"]
            and kwargs.get("request_id") == old_request_id
        ):
            reached.set()
            assert release.wait(10)
        return original(self, claimed_runner_id, **kwargs)

    monkeypatch.setattr(LeaseStore, "claim_next", pause_old_source_claim)
    with concurrent.futures.ThreadPoolExecutor(1) as pool:
        old_claim = pool.submit(
            RunnerClient(api, runner.token).claim, request_id=old_request_id
        )
        assert reached.wait(10)

        api.fake.add_user("dave", 44)
        dave_tenant, dave_workspace = factories.tenant(api.db, "dave", 44)
        dave = api.sign_in("dave")
        repo = factories.repo(8441, "dave/app")
        factories.linked_org(api.db, dave_workspace.id, 844, "daveco", [repo])
        project = factories.project(
            api.db, dave_workspace.id, 844, [repo["id"]], control_repo_id=repo["id"]
        ).id
        member_tenant_id = str(
            _one(
                api,
                "SELECT tenant_id FROM workspaces WHERE id = %s",
                (carol.workspace_id,),
            )["tenant_id"]
        )
        assert ProjectMemberStore(api.db, dave.workspace_id).grant(
            project, member_tenant_id, actor_tenant_id=dave_tenant.id
        )
        new_shadow = ProjectRunnerStore(api.db, dave.workspace_id).attach(
            project,
            carol.workspace_id,
            source["id"],
            actor_tenant_id=member_tenant_id,
        )
        registered = runner.register(
            repos_ready=["acme/api", "acme/control", repo["full_name"]]
        )
        assert registered.status_code == 200, registered.text
        api.db.execute("DELETE FROM jobs WHERE kind = 'prepare_repo'")
        new_job = _noop(dave, project, repo_id=repo["id"])

        current = runner.claim(request_id=str(uuid.uuid4()))
        assert current.status_code == 200, current.text
        current_packet = current.json()["job"]
        assert current_packet["job_id"] == new_job["id"]
        lease = _one(
            api, "SELECT runner_id FROM leases WHERE job_id = %s", (new_job["id"],)
        )
        assert str(lease["runner_id"]) == new_shadow.shadow_id

        older_snapshot_job = _noop(owner, owner_project, repo_id=API_REPO["id"])
        release.set()
        stale = old_claim.result(timeout=10)
    assert stale.status_code == 200, stale.text
    assert stale.json()["job"] is None
    assert (
        owner.get(owner.ws(f"/jobs/{older_snapshot_job['id']}")).json()["state"]
        == "queued"
    )
    assert runner.lease(current_packet, "complete", outcome={}).status_code == 200


def test_attribution_queue_and_expiry_for_shadow_jobs(runner_world):
    api, owner, _carol, project, _source, runner, shadow_id = _setup(
        runner_world, repos_ready=("acme/api", "acme/control")
    )
    job = _noop(owner, project)
    packet = runner.claim().json()["job"]
    assert packet["job_id"] == job["id"]
    current = owner.get(owner.ws("/jobs"), params={"project_id": project}).json()
    assert next(row for row in current if row["id"] == job["id"])["runner"] == {
        "id": shadow_id,
        "name": "carol/macmini",
        "source": "current",
    }

    waiting = _noop(owner, project)
    queue = owner.get(owner.ws(f"/projects/{project}/queue")).json()
    queued = next(item for item in queue["items"] if item["job_id"] == waiting["id"])
    assert queued["waiting_on"] == "a free runner slot"

    api.db.execute(
        "UPDATE leases SET expires_at = CURRENT_TIMESTAMP - INTERVAL '1 second' "
        "WHERE job_id = %s",
        (job["id"],),
    )
    assert expire_leases(api.db) == 1
    latest = owner.get(owner.ws("/jobs"), params={"project_id": project}).json()
    attribution = next(row for row in latest if row["id"] == job["id"])["runner"]
    assert attribution["name"] == "carol/macmini"
    assert attribution["source"] == "latest"


def _assert_shadow_mutations_refused(owner, shadow_id):
    calls = (
        owner.patch(owner.ws(f"/runners/{shadow_id}"), json={"name": "nope"}),
        owner.post(owner.ws(f"/runners/{shadow_id}/enrollment")),
        owner.post(owner.ws(f"/runners/{shadow_id}/drain"), json={"drain": True}),
        owner.post(
            owner.ws(f"/runners/{shadow_id}/control"),
            json={"action": "restart", "mode": "safe"},
        ),
        owner.delete(owner.ws(f"/runners/{shadow_id}/control")),
        owner.delete(owner.ws(f"/runners/{shadow_id}")),
    )
    for response in calls:
        assert response.status_code == 409, response.text
        assert response.json() == {
            "detail": "attached runner: detach it from its projects instead"
        }


def test_shadow_owner_mutations_return_conflict(runner_world):
    _api, owner, _carol, _project, _source, _runner, shadow_id = _setup(
        runner_world, repos_ready=("acme/api", "acme/control")
    )
    _assert_shadow_mutations_refused(owner, shadow_id)


def test_shadow_console_guards_drain_revoke_and_isolation(runner_world):
    api, owner, carol, project, source, runner, shadow_id = _setup(
        runner_world, repos_ready=("acme/api", "acme/control")
    )
    listed = owner.get(owner.ws("/runners")).json()
    shadow = next(row for row in listed if row["id"] == shadow_id)
    assert shadow["attached"] == {"owner_login": "carol"}
    assert shadow["load"] is None
    assert shadow["capabilities"]["runtime_auth"] == {}
    assert shadow["control"] is None
    assert owner.get(owner.ws(f"/runners/{shadow_id}")).json()["attached"] == {
        "owner_login": "carol"
    }

    job = _noop(owner, project)
    drained = carol.post(
        carol.ws(f"/runners/{source['id']}/drain"), json={"drain": True}
    )
    assert drained.status_code == 200
    assert runner.claim().json()["job"] is None
    revoked = carol.delete(carol.ws(f"/runners/{source['id']}"))
    assert revoked.status_code == 204
    assert _one(api, "SELECT 1 FROM runners WHERE id = %s", (shadow_id,)) is None
    assert (
        _one(api, "SELECT 1 FROM project_runners WHERE runner_id = %s", (source["id"],))
        is None
    )
    assert owner.get(owner.ws(f"/jobs/{job['id']}")).json()["state"] == "queued"
