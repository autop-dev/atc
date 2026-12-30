"""Cloud and Solo registration and claims through the runner API."""

from datetime import UTC

import pytest
from fastapi.responses import JSONResponse

from atc.store.jobs import JobStore
from tests.runnerworld import API_REPO, _noop, _runner
from tests.solo_world import CONTROL, GIT_IDENTITY, REPO
from tests.test_solo_loop import solo_world as solo_world


@pytest.mark.parametrize("protocol", [38, 39])
def test_cloud_register_and_claim_are_unchanged(runner_world, protocol):
    api, alice, project = runner_world
    info, runner = _runner(api, alice)
    registered = runner.register(
        protocol_max=protocol, repos_ready=["acme/api", "acme/control"]
    )
    assert registered.status_code == 200, registered.text
    # The pre-Solo v38 replies, with only per-run values filled in.
    assert (
        registered.content
        == JSONResponse(
            {
                "runner_id": info["id"],
                "protocol": protocol,
                "plane_tag": "atc/0.0.1",
                "claim_wait_seconds": 30,
                "lease_seconds": 60,
                "heartbeat_seconds": 15,
                "capabilities": {
                    "repos": ["acme/api", "acme/control"],
                    "runtimes": ["claude"],
                    "tools": [],
                    "tool_checks": {},
                    "tool_versions": {},
                    "max_concurrent_jobs": 1,
                },
                "ignored": {"repos": [], "runtimes": []},
                "drain_requested": False,
                "credential": runner.token,
            }
        ).body
    )

    job = _noop(alice, project, repo_id=API_REPO["id"])
    claimed = runner.claim(protocol_max=protocol)
    assert claimed.status_code == 200, claimed.text
    lease = JobStore(api.db, alice.workspace_id).lease_record(job["id"])
    assert (
        claimed.content
        == JSONResponse(
            {
                "job": {
                    "job_id": job["id"],
                    "attempt_id": str(lease["attempt_id"]),
                    "epoch": 1,
                    "ordinal": 1,
                    "protocol": protocol,
                    "project_id": project,
                    "kind": "noop",
                    "target": job["target"],
                    "priority": "P3",
                    "repo": {
                        "id": API_REPO["id"],
                        "full_name": "acme/api",
                        "default_branch": None,
                    },
                    "runtime": None,
                    "mutating": False,
                    "packet": {"fail": False, "duration_seconds": 1},
                    "git_identity": {
                        "name": "autop-coder[bot]",
                        "email": "334160847+autop-coder[bot]@users.noreply.github.com",
                    },
                    "lease_expires_at": lease["expires_at"].astimezone(UTC).isoformat(),
                    "lease_seconds": 60,
                    "heartbeat_seconds": 15,
                },
                "drain_requested": False,
                "control_requested": None,
            }
        ).body
    )


def test_solo_register_names_the_profile(solo_world):
    response = solo_world.runner.register(repos_ready=[REPO, CONTROL])
    assert response.status_code == 200, response.text
    assert response.json()["profile"] == "solo"
    assert response.json()["protocol"] == 39


@pytest.mark.parametrize("kind", ["noop", "prepare_repo"])
def test_solo_claim_names_the_git_dir_also_for_prepare_repo(solo_world, kind):
    world = solo_world
    if kind == "prepare_repo":
        registered = world.runner.register(repos_ready=[CONTROL])
        assert registered.status_code == 200, registered.text
    else:
        _noop(world.who, world.project.id, repo_id=world.repo_id)
    job = world.claim(kind)
    assert job["repo"] == {
        "id": world.repo_id,
        "full_name": REPO,
        "default_branch": "main",
        "git_dir": str(world.product_git),
    }
    assert job["git_identity"] == GIT_IDENTITY


def test_older_runner_is_offered_nothing(solo_world):
    world = solo_world
    registered = world.runner.register(protocol_max=38, repos_ready=[CONTROL])
    assert registered.status_code == 200, registered.text
    assert registered.json()["protocol"] == 38
    request_id = "solo-claim-001"
    refused = world.runner.claim(protocol_max=38, request_id=request_id)
    assert refused.status_code == 200, refused.text
    assert refused.json()["job"] is None

    registered = world.runner.register(repos_ready=[CONTROL])
    assert registered.status_code == 200, registered.text
    claimed = world.runner.claim(request_id=request_id)
    assert claimed.status_code == 200, claimed.text
    assert claimed.json()["job"]["kind"] == "prepare_repo"
    downgraded = world.runner.claim(protocol_max=38, request_id=request_id)
    assert downgraded.status_code == 200, downgraded.text
    assert downgraded.json()["job"] is None
    assert world.runner.claim(request_id=request_id).json() == claimed.json()


def test_project_without_identity_gets_no_job_and_never_the_bot(solo_world):
    world = solo_world
    world.db.execute(
        "UPDATE projects SET config = config - 'git_identity' WHERE id = %s",
        (world.project.id,),
    )
    _assert_refused_job(world, "solo: commit identity is not configured")


def test_unregistered_git_directory_is_not_offered(solo_world):
    world = solo_world
    world.db.execute("DELETE FROM forge_repos WHERE repo_id = %s", (world.repo_id,))
    _assert_refused_job(world, "solo: repository unavailable")


def _assert_refused_job(world, reason):
    job = _noop(world.who, world.project.id, repo_id=world.repo_id)
    response = world.runner.claim()
    assert response.status_code == 200, response.text
    assert response.json()["job"] is None
    detail = world.who.get(world.who.ws(f"/jobs/{job['id']}"))
    assert detail.status_code == 200, detail.text
    assert detail.json()["state"] == "failed"
    assert detail.json()["note"] == reason
    assert detail.json()["attempts"] == []
