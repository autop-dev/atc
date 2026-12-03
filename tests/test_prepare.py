"""prepare_repo: the plane clones project repos onto runners (spec prepare-repo.md)."""

from __future__ import annotations

import uuid

from fastapi.testclient import TestClient

from atc.db import NotFound
from atc.flows import prepare
from atc.protocol import PROJECT_AUDIT, PROTOCOL_MAX
from atc.store import JobStore, WorkspaceStore
from atc.store.leases import LeaseStore
from tests.conftest import requires_db
from tests.factories import repo, workspace_with_project
from tests.runnerworld import (
    ACME,
    API_REPO,
    BOB_REPO,
    BOBCO,
    CTL_REPO,
    _enrolled,
    _noop,
    _runner,
    _tenant,
)

pytestmark = requires_db

RUNNER = "11111111-1111-4111-8111-111111111111"
NEW_REPO = {"id": 4242, "full_name": "acme/new", "private": True}


def test_build_job_is_addressed_read_only_and_first_in_line(db):
    _ws, project, _jobs = workspace_with_project(db, "alice", 7)
    r = repo(70, "alice-org/app")
    job = prepare.build_job(project, RUNNER, r["id"], "alice-org/app", "main")
    assert job.kind == "prepare_repo"
    assert job.state == "queued"
    assert uuid.UUID(job.id).version == 4
    assert job.target == "alice-org/app"
    assert job.repo_id == 70
    assert job.runtime is None
    assert job.mutating is False
    assert job.priority == "P0"
    assert job.project_id == project.id
    assert job.idempotency_key == f"prepare_repo:{RUNNER}:70"
    assert job.packet == {
        "runner_id": RUNNER,
        "repo": {"id": 70, "full_name": "alice-org/app", "default_branch": "main"},
    }


# A runner that holds every clone of a project at the audit's version gets
# that project's `project_audit` queued (spec 035); these tests count clones.
BELOW_AUDIT = {"protocol_max": PROJECT_AUDIT - 1}


def _svc(api):
    return api.app.state.services


def _jobs(api, ws):
    with api.db.transaction() as conn:
        return conn.execute(
            "SELECT kind, target, state, packet FROM jobs WHERE workspace_id = %s "
            "ORDER BY created_at",
            (ws,),
        ).fetchall()


def _install_with(api, *repos):
    """Reinstall acme's three Apps covering exactly `repos`. A reinstall
    retires the workspace's prior live installation per (app, account)
    (tests/harness.py, atc/store/intake.py::upsert_installation), so this
    always passes the full desired repo set — not just a newly added repo —
    or coverage of the repos left out is dropped."""
    api.install_all(9500, ACME, list(repos))


def test_plan_queues_one_job_per_missing_pair(runner_world):
    api, alice, _project = runner_world
    # The register trigger (wired in the /register handler) already ran
    # plan() once for this workspace, so the missing clone is queued before
    # this test calls plan() itself.
    info, _runner_client = _enrolled(api, alice, repos=("acme/api",))  # ctl missing
    assert prepare.plan(_svc(api), alice.workspace_id) == []  # idempotent while live
    rows = _jobs(api, alice.workspace_id)
    assert [(r["kind"], r["target"], r["packet"]["runner_id"]) for r in rows] == [
        ("prepare_repo", CTL_REPO["full_name"], info["id"])
    ]
    # Cancel the queued job and re-plan directly: plan() creates exactly one
    # job for the pair that is still missing.
    job = JobStore(api.db, alice.workspace_id).get_job_by_idempotency_key(
        prepare.idempotency_key(info["id"], CTL_REPO["id"])
    )
    api.db.execute("DELETE FROM jobs WHERE id = %s", (job.id,))
    (created,) = prepare.plan(_svc(api), alice.workspace_id)
    assert created.target == CTL_REPO["full_name"]
    assert created.packet["runner_id"] == info["id"]


def test_plan_skips_inventory_draining_unregistered_and_protocol_2(runner_world):
    api, alice, _project = runner_world
    _enrolled(
        api,
        alice,
        name="full",
        repos=("acme/api", CTL_REPO["full_name"]),
    )
    _runner(api, alice, name="pending")  # never registered
    old_info, old = _runner(api, alice, name="old")
    r = old.register(repos_ready=[])
    assert r.status_code == 200, r.text
    # Registered at 2 before the floor rose to 16 (spec 027).
    api.db.execute("UPDATE runners SET protocol = 2 WHERE id = %s", (old_info["id"],))
    api.db.execute("DELETE FROM jobs WHERE kind = 'prepare_repo'")
    drained_info, _drained = _enrolled(api, alice, name="drained", repos=())
    r = alice.post(
        alice.ws(f"/runners/{drained_info['id']}/drain"), json={"drain": True}
    )
    assert r.status_code == 200, r.text
    assert prepare.plan(_svc(api), alice.workspace_id) == []


def test_plan_skips_a_revoked_runner(runner_world):
    api, alice, _project = runner_world
    info, _runner_client = _enrolled(api, alice, repos=("acme/api",))  # ctl missing
    r = alice.delete(alice.ws(f"/runners/{info['id']}"))
    assert r.status_code == 204, r.text
    assert prepare.plan(_svc(api), alice.workspace_id) == []


def test_plan_honours_a_repo_policy(runner_world):
    api, alice, _project = runner_world
    # Queued by the register trigger already; plan() here is idempotent.
    _info, _runner_client = _enrolled(api, alice, repos=(), repo_ids=[API_REPO["id"]])
    assert prepare.plan(_svc(api), alice.workspace_id) == []
    rows = _jobs(api, alice.workspace_id)
    assert [r["target"] for r in rows] == [API_REPO["full_name"]]


def test_plan_never_addresses_another_workspaces_runner(runner_world, monkeypatch):
    api, alice, _project = runner_world
    bob, _bob_project = _tenant(api, "bob", 43, BOBCO, [BOB_REPO], "PVT_b")
    real_plan = prepare.plan
    # Keep the register trigger out of the way so each plan() call below is
    # the one that queues its workspace's jobs.
    monkeypatch.setattr(prepare, "plan", lambda svc, ws: [])
    alice_info, _a = _enrolled(api, alice, repos=("acme/api",))  # ctl missing
    bob_info, _b = _enrolled(api, bob, name="bobs", repos=())  # bobco/app missing
    (alice_job,) = real_plan(_svc(api), alice.workspace_id)
    assert alice_job.packet["runner_id"] == alice_info["id"]
    assert alice_job.target == CTL_REPO["full_name"]
    (bob_job,) = real_plan(_svc(api), bob.workspace_id)
    assert bob_job.packet["runner_id"] == bob_info["id"]
    assert bob_job.target == BOB_REPO["full_name"]
    assert real_plan(_svc(api), alice.workspace_id) == []
    assert real_plan(_svc(api), bob.workspace_id) == []
    for who, info in ((alice, alice_info), (bob, bob_info)):
        rows = _jobs(api, who.workspace_id)
        assert {r["packet"]["runner_id"] for r in rows} == {info["id"]}


def test_plan_skips_a_policy_repo_outside_every_active_project(runner_world):
    api, alice, project = runner_world
    r = alice.patch(alice.ws(f"/projects/{project}"), json={"status": "paused"})
    assert r.status_code == 200, r.text
    # The register trigger runs plan() over a policy whose only repo belongs
    # to no active project: nothing is queued and nothing raises.
    _enrolled(api, alice, repos=(), repo_ids=[API_REPO["id"]])
    assert prepare.plan(_svc(api), alice.workspace_id) == []
    assert _jobs(api, alice.workspace_id) == []


def test_plan_skips_a_pair_whose_job_cannot_be_created(runner_world, monkeypatch):
    api, alice, _project = runner_world
    real_plan, real_create = prepare.plan, LeaseStore.create_job
    monkeypatch.setattr(prepare, "plan", lambda svc, ws: [])
    info, _runner_client = _enrolled(api, alice, repos=())  # both repos missing
    calls = []

    def create_job(self, job, **kw):
        calls.append(job.target)
        if len(calls) == 1:
            raise NotFound("project does not exist")
        return real_create(self, job, **kw)

    monkeypatch.setattr(LeaseStore, "create_job", create_job)
    (job,) = real_plan(_svc(api), alice.workspace_id)
    assert calls == [API_REPO["full_name"], CTL_REPO["full_name"]]
    assert job.target == CTL_REPO["full_name"]
    assert job.packet["runner_id"] == info["id"]


def test_a_failed_plan_read_never_fails_registration(runner_world, monkeypatch):
    api, alice, _project = runner_world

    def vanished(conn, store):
        raise NotFound("project does not exist")

    monkeypatch.setattr(prepare, "_projects_by_repo", vanished)
    _info, runner = _runner(api, alice)
    r = runner.register(repos_ready=[])
    assert r.status_code == 200, r.text
    assert r.json()["protocol"] == PROTOCOL_MAX
    assert r.json()["credential"].startswith("autop_runner_")
    assert _jobs(api, alice.workspace_id) == []


def test_plan_requeues_after_a_terminal_failure(runner_world):
    api, alice, _project = runner_world
    info, runner = _enrolled(api, alice, repos=("acme/api",))
    # The register trigger already queued this job; fetch it instead of
    # calling plan() (which is now idempotent and would return nothing).
    first = JobStore(api.db, alice.workspace_id).get_job_by_idempotency_key(
        prepare.idempotency_key(info["id"], CTL_REPO["id"])
    )
    packet = runner.claim().json()["job"]
    assert packet["job_id"] == first.id
    r = runner.lease(packet, "fail", outcome={"error": "disk full"}, retryable=False)
    assert r.status_code == 200, r.text
    (second,) = prepare.plan(_svc(api), alice.workspace_id)
    assert second.id != first.id and second.state == "queued"


def test_success_adds_the_repo_to_the_runners_inventory(runner_world):
    api, alice, project = runner_world
    # Below the audit's version: the last clone queues no `project_audit`.
    info, runner = _enrolled(api, alice, repos=("acme/api",), **BELOW_AUDIT)
    prepare.plan(_svc(api), alice.workspace_id)
    packet = runner.claim().json()["job"]
    r = runner.lease(
        packet,
        "complete",
        outcome={"repo": "acme/control", "path": "/repos/control", "head": "abc"},
    )
    assert r.status_code == 200, r.text
    assert r.json()["job_state"] == "succeeded"
    card = alice.get(alice.ws(f"/runners/{info['id']}")).json()
    assert card["capabilities"]["repos"] == ["acme/api", "acme/control"]
    assert prepare.plan(_svc(api), alice.workspace_id) == []  # pair no longer missing
    ctl_job = _noop(alice, project, repo_id=CTL_REPO["id"])
    assert runner.claim().json()["job"]["job_id"] == ctl_job["id"]


def test_failure_keeps_the_inventory_and_notes_the_reason(runner_world):
    api, alice, _project = runner_world
    info, runner = _enrolled(api, alice, repos=("acme/api",))
    # Queued by the register trigger already.
    job = JobStore(api.db, alice.workspace_id).get_job_by_idempotency_key(
        prepare.idempotency_key(info["id"], CTL_REPO["id"])
    )
    packet = runner.claim().json()["job"]
    r = runner.lease(
        packet, "fail", outcome={"error": "clone failed: 404"}, retryable=False
    )
    assert r.status_code == 200, r.text
    card = alice.get(alice.ws(f"/runners/{info['id']}")).json()
    assert card["capabilities"]["repos"] == ["acme/api"]
    state = alice.get(alice.ws(f"/jobs/{job.id}")).json()
    assert state["state"] == "failed"
    assert state["note"] == "clone failed: 404"


def test_a_refused_inventory_merge_is_noted_on_the_job(runner_world):
    api, alice, project = runner_world
    info, runner = _enrolled(api, alice, repos=("acme/api",), repo_ids=[API_REPO["id"]])
    assert _jobs(api, alice.workspace_id) == []  # nothing missing under the policy
    # plan() would never address a repo outside the policy; build the job
    # directly, as if the policy narrowed after it was queued.
    wanted = prepare.build_job(
        WorkspaceStore(api.db, alice.workspace_id).project(project),
        info["id"],
        CTL_REPO["id"],
        CTL_REPO["full_name"],
        "main",
    )
    job = LeaseStore(api.db, alice.workspace_id).create_job(wanted)
    packet = runner.claim().json()["job"]
    assert packet["job_id"] == job.id
    r = runner.lease(
        packet,
        "complete",
        outcome={"repo": "acme/control", "path": "/repos/control", "head": "abc"},
    )
    assert r.status_code == 200, r.text
    assert r.json()["job_state"] == "succeeded"
    state = alice.get(alice.ws(f"/jobs/{job.id}")).json()
    assert state["note"] == (
        "clone succeeded but was not added to this runner's inventory"
    )
    card = alice.get(alice.ws(f"/runners/{info['id']}")).json()
    assert card["capabilities"]["repos"] == ["acme/api"]


# ── triggers: registration and project repo changes ─────────────────────────


def test_registration_queues_the_missing_clones(runner_world):
    api, alice, _project = runner_world
    info, _runner_client = _enrolled(api, alice, repos=("acme/api",))
    rows = _jobs(api, alice.workspace_id)
    assert [(r["kind"], r["target"], r["packet"]["runner_id"]) for r in rows] == [
        ("prepare_repo", CTL_REPO["full_name"], info["id"])
    ]


def test_a_protocol_2_registration_is_refused_and_queues_nothing(runner_world):
    api, alice, _project = runner_world
    info, runner = _runner(api, alice)
    assert runner.register(protocol_max=2, repos_ready=["acme/api"]).status_code == 426
    assert alice.get(alice.ws(f"/runners/{info['id']}")).json()["protocol"] is None
    assert _jobs(api, alice.workspace_id) == []


def test_creating_a_project_queues_clones_for_its_repos(runner_world):
    api, alice, _project = runner_world
    info, _runner_client = _enrolled(
        api, alice, repos=("acme/api", "acme/control"), **BELOW_AUDIT
    )
    assert _jobs(api, alice.workspace_id) == []
    _install_with(api, API_REPO, CTL_REPO, NEW_REPO)
    r = alice.post(
        alice.ws("/projects"),
        json={
            "name": "Q",
            "slug": "q",
            "org_id": ACME["id"],
            "board_number": 1,
            "control_repo_id": CTL_REPO["id"],
            "repo_ids": [NEW_REPO["id"]],
        },
    )
    assert r.status_code == 201, r.text
    rows = _jobs(api, alice.workspace_id)
    assert [(r["kind"], r["target"], r["packet"]["runner_id"]) for r in rows] == [
        ("prepare_repo", "acme/new", info["id"])
    ]


def test_adding_a_repo_to_a_project_queues_its_clone(runner_world):
    api, alice, project = runner_world
    info, _runner_client = _enrolled(api, alice, repos=("acme/api", "acme/control"))
    assert _jobs(api, alice.workspace_id) == []
    _install_with(api, API_REPO, CTL_REPO, NEW_REPO)
    r = alice.patch(
        alice.ws(f"/projects/{project}"),
        json={"repo_ids": [API_REPO["id"], NEW_REPO["id"]]},
    )
    assert r.status_code == 200, r.text
    rows = _jobs(api, alice.workspace_id)
    assert [(r["kind"], r["target"], r["packet"]["runner_id"]) for r in rows] == [
        ("prepare_repo", "acme/new", info["id"])
    ]


def test_a_failed_background_plan_never_blocks_the_credential(
    runner_world, monkeypatch
):
    """register() defers plan() to a background task precisely so that a
    planning failure cannot cost a runner its credential.

    Starlette's default `TestClient` re-raises *any* exception that occurs
    while it runs the app — a background task's exception exactly as much as
    one raised inline by the handler before it builds a response — so a
    client built that way could not tell the two apart: this bug needs
    `raise_server_exceptions=False`. With it, a response already sent to the
    ASGI `send` callback (as `register`'s response is, before its background
    task runs) is what the client returns even though the background task
    then raises; an inline failure, before anything is sent, still becomes a
    500. That is the fix under test: plan() blowing up must not turn
    register's own 200 into a 500.
    """
    api, alice, _project = runner_world

    def boom(svc, ws):
        raise RuntimeError("boom")

    monkeypatch.setattr("atc.api.runner_v1.prepare.plan", boom)
    info, runner = _runner(api, alice)
    token = info["enrollment_token"]
    client = TestClient(api.app, raise_server_exceptions=False)
    r = client.post(
        "/api/runner/v1/register",
        json={"protocol_min": 1, "protocol_max": PROTOCOL_MAX, "repos_ready": []},
        headers={"Authorization": f"Bearer {token}"},
    )
    assert r.status_code == 200, r.text
    assert "credential" in r.json()
    # Extra: the enrollment token was consumed by the same call.
    assert (
        runner.post(
            "/register", {"protocol_min": 1, "protocol_max": PROTOCOL_MAX}, token=token
        ).status_code
        == 401
    )


def test_resuming_a_paused_project_queues_its_missing_clones(runner_world):
    api, alice, project = runner_world
    r = alice.patch(
        alice.ws(f"/projects/{project}"),
        json={"status": "paused", "paused_reason": "x"},
    )
    assert r.status_code == 200, r.text
    # plan() only considers active projects, so registering while paused
    # queues nothing even though both repos are missing.
    info, _runner_client = _enrolled(api, alice, repos=())
    assert _jobs(api, alice.workspace_id) == []
    r = alice.patch(alice.ws(f"/projects/{project}"), json={"status": "active"})
    assert r.status_code == 200, r.text
    rows = _jobs(api, alice.workspace_id)
    assert {(r["kind"], r["target"], r["packet"]["runner_id"]) for r in rows} == {
        ("prepare_repo", API_REPO["full_name"], info["id"]),
        ("prepare_repo", CTL_REPO["full_name"], info["id"]),
    }


def test_undraining_a_runner_queues_its_missing_clone(runner_world):
    api, alice, project = runner_world
    info, _runner_client = _enrolled(api, alice, repos=("acme/api", "acme/control"))
    assert _jobs(api, alice.workspace_id) == []
    r = alice.post(alice.ws(f"/runners/{info['id']}/drain"), json={"drain": True})
    assert r.status_code == 200, r.text
    _install_with(api, API_REPO, CTL_REPO, NEW_REPO)
    r = alice.patch(
        alice.ws(f"/projects/{project}"),
        json={"repo_ids": [API_REPO["id"], NEW_REPO["id"]]},
    )
    assert r.status_code == 200, r.text
    # plan() skips a draining runner entirely, so the new repo queues nothing
    # for it while it drains.
    assert _jobs(api, alice.workspace_id) == []
    r = alice.post(alice.ws(f"/runners/{info['id']}/drain"), json={"drain": False})
    assert r.status_code == 200, r.text
    rows = _jobs(api, alice.workspace_id)
    assert [(r["kind"], r["target"], r["packet"]["runner_id"]) for r in rows] == [
        ("prepare_repo", "acme/new", info["id"])
    ]


# ── per-job publishing token (D-A) ───────────────────────────────────────────


def test_prepare_repo_jobs_get_a_read_only_coder_token(runner_world):
    """A clone needs `contents: read` only, and a prepare_repo job is
    `mutating=False` (atc/api/runner_v1.py READ_ONLY_KINDS), so its token is
    narrowed exactly as the pr_review path narrows its own (D36). This also
    proves the control repo — outside every project's `repo_ids` policy — is
    still accepted by the publishing scope, since it is what prepare_repo
    clones."""
    api, alice, _project = runner_world
    # ctl missing: registration queues a prepare_repo job for it.
    _info, runner = _enrolled(api, alice, repos=("acme/api",))
    packet = runner.claim().json()["job"]
    assert packet["kind"] == "prepare_repo" and packet["mutating"] is False
    r = runner.lease(packet, "token")
    assert r.status_code == 200, r.text
    assert r.json()["repo"] == CTL_REPO["full_name"]
    read_only = {"contents": "read", "pull_requests": "read", "issues": "read"}
    assert r.json()["permissions"] == read_only
    minted = api.fake.minted[-1]
    assert minted["repository_ids"] == [CTL_REPO["id"]]
    assert minted["permissions"] == read_only


# ── revocation cancels queued prepare_repo jobs ──────────────────────────────


def test_revoking_a_runner_cancels_its_queued_prepare_jobs(runner_world):
    api, alice, _project = runner_world
    # ctl missing: registration queues a prepare_repo job for this runner.
    info, _runner_client = _enrolled(api, alice, repos=("acme/api",))
    job = JobStore(api.db, alice.workspace_id).get_job_by_idempotency_key(
        prepare.idempotency_key(info["id"], CTL_REPO["id"])
    )
    assert job.state == "queued"
    r = alice.delete(alice.ws(f"/runners/{info['id']}"))
    assert r.status_code == 204, r.text
    state = alice.get(alice.ws(f"/jobs/{job.id}")).json()
    assert state["state"] == "cancelled"
    assert state["note"] == "runner revoked"


def test_revoking_a_runner_leaves_a_leased_prepare_job_alone(runner_world):
    api, alice, _project = runner_world
    info, runner = _enrolled(api, alice, repos=("acme/api",))
    packet = runner.claim().json()["job"]
    assert packet["kind"] == "prepare_repo"
    r = alice.delete(alice.ws(f"/runners/{info['id']}"))
    assert r.status_code == 204, r.text
    state = alice.get(alice.ws(f"/jobs/{packet['job_id']}")).json()
    # The lease is untouched by revoke; expiry and fencing handle it.
    assert state["state"] == "leased"
