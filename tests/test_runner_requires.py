"""Control spec 087 US7: repository capability requirements at claim time."""

from __future__ import annotations

from psycopg.types.json import Jsonb

from atc.protocol import AUTHORING, SETUP_TURN
from tests.conftest import requires_db
from tests.runnerworld import (
    API_REPO,
    BOB_REPO,
    BOBCO,
    _enrolled,
    _job_state,
    _noop,
    _tenant,
)

pytestmark = requires_db

READY = ("acme/api", "acme/control")
TOOLS = ["mobile-ios", "mobile-android"]


def _set_requires(who, project, repo="acme/api", required=TOOLS):
    response = who.patch(
        who.ws(f"/projects/{project}"),
        json={"config": {"runner_requires": {repo: required}}},
    )
    assert response.status_code == 200, response.text


def _as(api, job_id, kind, **packet):
    api.db.execute(
        "UPDATE jobs SET kind = %s, packet = packet || %s WHERE id = %s",
        (kind, Jsonb(packet), job_id),
    )


def test_config_accepts_and_rejects(runner_world):
    _api, alice, project = runner_world
    _set_requires(alice, project, "ACME/API")

    bad = (
        ({"acme/api": ["mobile-web"]}, "runner_requires['acme/api']"),
        ({"acme/api": "mobile-ios"}, "runner_requires['acme/api']"),
        ({"acme/missing": ["mobile-ios"]}, "acme/missing"),
        (
            {
                "acme/api": ["mobile-ios"],
                "ACME/API": ["mobile-android"],
            },
            "duplicate repository",
        ),
    )
    for runner_requires, message in bad:
        response = alice.patch(
            alice.ws(f"/projects/{project}"),
            json={"config": {"runner_requires": runner_requires}},
        )
        assert response.status_code == 422
        assert message in response.text


def test_only_capable_runner_claims(runner_world):
    api, alice, project = runner_world
    _set_requires(alice, project, "ACME/API")
    _plain_info, plain = _enrolled(api, alice, "plain", READY)
    _mobile_info, mobile = _enrolled(api, alice, "mobile", READY)
    registered = mobile.register(repos_ready=list(READY), tools_ready=TOOLS)
    assert registered.status_code == 200, registered.text
    job = _noop(alice, project, repo_id=API_REPO["id"])

    assert plain.claim().json()["job"] is None
    assert mobile.claim().json()["job"]["job_id"] == job["id"]


def test_partial_capabilities_do_not_claim(runner_world):
    api, alice, project = runner_world
    _set_requires(alice, project)
    _info, runner = _enrolled(api, alice, "partial", READY)
    registered = runner.register(
        repos_ready=list(READY), tools_ready=["mobile-android"]
    )
    assert registered.status_code == 200, registered.text
    job = _noop(alice, project, repo_id=API_REPO["id"])

    assert runner.claim().json()["job"] is None
    assert _job_state(alice, job["id"]) == "queued"


def test_no_requirement_claims_as_before(runner_world):
    api, alice, project = runner_world
    _info, runner = _enrolled(api, alice, "plain", READY)
    job = _noop(alice, project, repo_id=API_REPO["id"])

    assert runner.claim().json()["job"]["job_id"] == job["id"]


def test_maintenance_repo_less_and_turn_jobs_exempt(runner_world):
    api, alice, project = runner_world
    _set_requires(alice, project)

    prepare_info, prepare_runner = _enrolled(api, alice, "prepare", READY)
    prepare = _noop(alice, project, repo_id=API_REPO["id"])
    _as(api, prepare["id"], "prepare_repo", runner_id=prepare_info["id"])
    assert prepare_runner.claim().json()["job"]["job_id"] == prepare["id"]

    _reap_info, reap_runner = _enrolled(api, alice, "reap", READY)
    reap = _noop(alice, project, repo_id=API_REPO["id"])
    _as(api, reap["id"], "reap_worktrees")
    assert reap_runner.claim().json()["job"]["job_id"] == reap["id"]

    _bare_info, bare_runner = _enrolled(api, alice, "bare", READY)
    bare = _noop(alice, project)
    assert bare_runner.claim().json()["job"]["job_id"] == bare["id"]

    for kind, minimum in (("authoring_turn", AUTHORING), ("setup_turn", SETUP_TURN)):
        _info, runner = _enrolled(api, alice, kind.replace("_", "-"), READY)
        turn = _noop(alice, project, repo_id=API_REPO["id"])
        _as(api, turn["id"], kind, min_protocol=minimum)
        claimed = runner.claim(kinds=[kind]).json()["job"]
        assert claimed["job_id"] == turn["id"]


def test_leased_job_survives_capability_loss(runner_world):
    api, alice, project = runner_world
    _set_requires(alice, project)
    _info, runner = _enrolled(api, alice, "mobile", READY)
    registered = runner.register(repos_ready=list(READY), tools_ready=TOOLS)
    assert registered.status_code == 200, registered.text
    job = _noop(alice, project, repo_id=API_REPO["id"])
    claimed = runner.claim().json()["job"]
    with api.db.transaction() as conn:
        before = conn.execute(
            "SELECT attempt_id, epoch, expires_at FROM leases WHERE job_id = %s",
            (job["id"],),
        ).fetchone()

    registered = runner.register(repos_ready=list(READY), tools_ready=[])
    assert registered.status_code == 200, registered.text

    with api.db.transaction() as conn:
        after = conn.execute(
            "SELECT attempt_id, epoch, expires_at FROM leases WHERE job_id = %s",
            (job["id"],),
        ).fetchone()
    assert claimed["job_id"] == job["id"]
    assert dict(after) == dict(before)
    assert _job_state(alice, job["id"]) == "leased"


def test_other_workspace_requirement_is_invisible(runner_world):
    api, alice, project = runner_world
    bob, bob_project = _tenant(api, "bob", 43, BOBCO, [BOB_REPO], "PVT_b")
    _set_requires(bob, bob_project, "bobco/app", ["mobile-ios"])
    _info, runner = _enrolled(api, alice, "alice-plain", READY)
    job = _noop(alice, project, repo_id=API_REPO["id"])

    assert runner.claim().json()["job"]["job_id"] == job["id"]
