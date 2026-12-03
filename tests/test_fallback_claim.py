"""Fallback-runtime runner claims (control spec 065 US1)."""

from __future__ import annotations

import pytest
from psycopg.types.json import Jsonb

from atc.protocol import FALLBACK_CLAIM, PROTOCOL_MAX
from atc.store.leases import LeaseStore
from tests.conftest import requires_db
from tests.runnerworld import (
    API_REPO,
    BOB_REPO,
    BOBCO,
    _enrolled,
    _job_state,
    _noop,
    _runner,
    _tenant,
)

pytestmark = requires_db

READY = ("acme/api", "acme/control")


def _fallback_job(
    api,
    who,
    project,
    *,
    primary="claude",
    fallbacks=("codex",),
    repo_id,
):
    job = _noop(who, project)
    route = {
        "full": {"provider": primary, "model": "opus"},
        "open_circuits": [],
    }
    if fallbacks is not None:
        route["fallbacks"] = [
            {"provider": provider, "model": "backup", "profile": provider}
            for provider in fallbacks
        ]
    api.db.execute(
        "UPDATE jobs SET runtime = %s, repo_id = %s, packet = packet || %s "
        "WHERE id = %s",
        (primary, repo_id, Jsonb({"route": route}), job["id"]),
    )
    return job


def _runtime_runner(
    api, who, name, runtime, *, repos=READY, protocol=FALLBACK_CLAIM, tools=()
):
    info, runner = _enrolled(api, who, name, repos, protocol_max=protocol)
    registered = runner.register(
        protocol_max=protocol,
        repos_ready=list(repos),
        runtimes_ready=[runtime],
        tools_ready=list(tools),
    )
    assert registered.status_code == 200, registered.text
    return info, runner


def test_a_fallback_runtime_runner_claims_when_no_primary_runner_is_online(
    runner_world,
):
    api, alice, project = runner_world
    _info, codex = _runtime_runner(api, alice, "codex", "codex")
    job = _fallback_job(api, alice, project, repo_id=API_REPO["id"])

    claimed = codex.claim().json()["job"]

    # The claim negotiates its own default range, so it lands at the plane's
    # maximum; FALLBACK_CLAIM is only the floor.
    assert claimed["job_id"] == job["id"] and claimed["protocol"] == PROTOCOL_MAX
    assert claimed["packet"]["route"]["runner_runtimes"] == ["codex"]
    assert claimed["packet"]["route"]["open_circuits"] == []
    detail = alice.get(alice.ws(f"/jobs/{job['id']}")).json()
    assert detail["attempts"][0]["protocol"] == PROTOCOL_MAX


def _narrow_runtimes_during_claim(monkeypatch, api, runner_id):
    """Commit an edit after runner_v1 read caps but before the lease re-read."""
    original = LeaseStore.claim_next

    def claim_next(self, *args, **kwargs):
        api.db.execute(
            "UPDATE runner_capabilities SET inventory = jsonb_set("
            "inventory, '{runtimes}', %s) WHERE runner_id = %s",
            (Jsonb(["codex"]), runner_id),
        )
        return original(self, *args, **kwargs)

    monkeypatch.setattr(LeaseStore, "claim_next", claim_next)


def test_claim_stamps_the_runtime_capability_rechecked_by_the_lease(
    runner_world, monkeypatch
):
    api, alice, project = runner_world
    info, runner = _enrolled(api, alice, "edited", READY)
    registered = runner.register(
        repos_ready=list(READY), runtimes_ready=["claude", "codex"]
    )
    assert registered.status_code == 200, registered.text
    job = _fallback_job(api, alice, project, repo_id=API_REPO["id"])
    _narrow_runtimes_during_claim(monkeypatch, api, info["id"])

    claimed = runner.claim().json()["job"]

    assert claimed["job_id"] == job["id"]
    assert claimed["packet"]["route"]["runner_runtimes"] == ["codex"]


def test_replayed_claim_stamps_the_runtime_capability_rechecked_by_the_lease(
    runner_world, monkeypatch
):
    api, alice, project = runner_world
    info, runner = _enrolled(api, alice, "replay-edited", READY)
    registered = runner.register(
        repos_ready=list(READY), runtimes_ready=["claude", "codex"]
    )
    assert registered.status_code == 200, registered.text
    job = _fallback_job(api, alice, project, repo_id=API_REPO["id"])
    request_id = "fallback-race-replay"
    first = runner.claim(request_id=request_id).json()["job"]
    assert first["job_id"] == job["id"]
    assert first["packet"]["route"]["runner_runtimes"] == ["claude", "codex"]
    _narrow_runtimes_during_claim(monkeypatch, api, info["id"])

    replay = runner.claim(request_id=request_id).json()["job"]

    assert replay["attempt_id"] == first["attempt_id"]
    assert replay["epoch"] == first["epoch"]
    assert replay["packet"]["route"]["runner_runtimes"] == ["codex"]


@pytest.mark.parametrize("protocol", [FALLBACK_CLAIM - 1, FALLBACK_CLAIM])
def test_an_online_primary_runner_blocks_the_fallback_claim_even_when_busy(
    runner_world, protocol
):
    api, alice, project = runner_world
    _codex_info, codex = _runtime_runner(api, alice, "codex", "codex")
    _primary_info, primary = _runtime_runner(
        api, alice, "primary", "claude", protocol=protocol
    )
    held = _noop(alice, project)
    lease = primary.claim(protocol_max=protocol).json()["job"]
    assert lease["job_id"] == held["id"]
    job = _fallback_job(api, alice, project, repo_id=API_REPO["id"])

    assert codex.claim().json()["job"] is None
    primary.lease(lease, "complete", outcome={"ok": True, "result": "done"})
    assert primary.claim(protocol_max=protocol).json()["job"]["job_id"] == job["id"]


@pytest.mark.parametrize(
    "state", ["stale", "draining", "revoked", "pending", "repo_less"]
)
def test_stale_draining_revoked_unregistered_or_repo_less_primary_runners_do_not_block(
    runner_world, state
):
    api, alice, project = runner_world
    runner_suffix = state.replace("_", "-")
    _codex_info, codex = _runtime_runner(api, alice, f"codex-{runner_suffix}", "codex")
    if state == "pending":
        _runner(api, alice, "primary-pending")
    else:
        repos = ("acme/control",) if state == "repo_less" else READY
        info, _primary = _runtime_runner(
            api, alice, f"primary-{runner_suffix}", "claude", repos=repos
        )
        if state == "stale":
            api.db.execute(
                "UPDATE runners SET last_seen_at = CURRENT_TIMESTAMP - INTERVAL '1 hour' "
                "WHERE id = %s",
                (info["id"],),
            )
        elif state == "draining":
            response = alice.post(
                alice.ws(f"/runners/{info['id']}/drain"), json={"drain": True}
            )
            assert response.status_code == 200, response.text
        elif state == "revoked":
            assert alice.delete(alice.ws(f"/runners/{info['id']}")).status_code == 204
    job = _fallback_job(api, alice, project, repo_id=API_REPO["id"])
    assert codex.claim().json()["job"]["job_id"] == job["id"]


def test_a_runner_below_fallback_claim_never_gets_it(runner_world):
    api, alice, project = runner_world
    _info, codex = _runtime_runner(api, alice, "old-codex", "codex", protocol=26)
    job = _fallback_job(api, alice, project, repo_id=API_REPO["id"])
    assert codex.claim(protocol_max=26).json()["job"] is None
    assert _job_state(alice, job["id"]) == "queued"


def test_a_downgraded_replay_never_returns_a_fallback_claim(runner_world):
    api, alice, project = runner_world
    _info, codex = _runtime_runner(api, alice, "replay-codex", "codex")
    job = _fallback_job(api, alice, project, repo_id=API_REPO["id"])
    request_id = "fallback-downgrade-replay"
    first = codex.claim(request_id=request_id).json()["job"]
    assert first["job_id"] == job["id"]
    assert first["protocol"] == PROTOCOL_MAX

    replay = codex.claim(request_id=request_id, protocol_max=FALLBACK_CLAIM - 1)

    assert replay.status_code == 422, replay.text
    assert _job_state(alice, job["id"]) == "leased"
    compatible = codex.claim(request_id=request_id).json()["job"]
    assert compatible["attempt_id"] == first["attempt_id"]
    assert compatible["epoch"] == first["epoch"]


def test_a_primary_claim_can_replay_below_the_fallback_protocol(runner_world):
    api, alice, project = runner_world
    _info, claude = _runtime_runner(api, alice, "replay-primary", "claude")
    job = _fallback_job(api, alice, project, repo_id=API_REPO["id"])
    request_id = "primary-downgrade-replay"
    first = claude.claim(request_id=request_id).json()["job"]
    assert first["job_id"] == job["id"]

    replay = claude.claim(
        request_id=request_id, protocol_max=FALLBACK_CLAIM - 1
    ).json()["job"]

    assert replay["attempt_id"] == first["attempt_id"]
    assert replay["epoch"] == first["epoch"]
    assert replay["protocol"] == FALLBACK_CLAIM - 1


@pytest.mark.parametrize("fallbacks", [None, (), ("gemini",)])
def test_no_fallback_or_foreign_fallback_never_matches(runner_world, fallbacks):
    api, alice, project = runner_world
    _info, codex = _runtime_runner(api, alice, "codex", "codex")
    job = _fallback_job(
        api, alice, project, fallbacks=fallbacks, repo_id=API_REPO["id"]
    )
    assert codex.claim().json()["job"] is None
    assert _job_state(alice, job["id"]) == "queued"


def test_fallback_order_is_respected_between_two_fallback_runners(runner_world):
    api, alice, project = runner_world
    codex_info, codex = _runtime_runner(api, alice, "codex", "codex")
    _gemini_info, gemini = _runtime_runner(api, alice, "gemini", "gemini")
    job = _fallback_job(
        api,
        alice,
        project,
        fallbacks=("codex", "gemini"),
        repo_id=API_REPO["id"],
    )
    assert gemini.claim().json()["job"] is None
    assert codex.claim().json()["job"]["job_id"] == job["id"]
    api.db.execute(
        "UPDATE runners SET last_seen_at = CURRENT_TIMESTAMP - INTERVAL '1 hour' "
        "WHERE id = %s",
        (codex_info["id"],),
    )
    second = _fallback_job(
        api,
        alice,
        project,
        fallbacks=("codex", "gemini"),
        repo_id=API_REPO["id"],
    )
    assert gemini.claim().json()["job"]["job_id"] == second["id"]


def test_incapable_primary_runner_does_not_hold_back_fallback(runner_world):
    api, alice, project = runner_world
    response = alice.patch(
        alice.ws(f"/projects/{project}"),
        json={"config": {"runner_requires": {"acme/api": ["mobile-ios"]}}},
    )
    assert response.status_code == 200, response.text
    _primary_info, _primary = _runtime_runner(api, alice, "primary", "claude")
    _fallback_info, fallback = _runtime_runner(
        api,
        alice,
        "fallback",
        "codex",
        protocol=PROTOCOL_MAX,
        tools=("mobile-ios",),
    )
    job = _fallback_job(api, alice, project, repo_id=API_REPO["id"])

    assert fallback.claim().json()["job"]["job_id"] == job["id"]


def test_an_older_earlier_fallback_runner_does_not_block_a_later_fallback(runner_world):
    api, alice, project = runner_world
    _codex_info, codex = _runtime_runner(
        api, alice, "old-codex", "codex", protocol=FALLBACK_CLAIM - 1
    )
    _gemini_info, gemini = _runtime_runner(api, alice, "gemini", "gemini")
    job = _fallback_job(
        api,
        alice,
        project,
        fallbacks=("codex", "gemini"),
        repo_id=API_REPO["id"],
    )

    assert codex.claim(protocol_max=FALLBACK_CLAIM - 1).json()["job"] is None
    assert _job_state(alice, job["id"]) == "queued"

    claimed = gemini.claim().json()["job"]

    assert claimed["job_id"] == job["id"]
    assert claimed["protocol"] == PROTOCOL_MAX
    assert claimed["packet"]["route"]["runner_runtimes"] == ["gemini"]


def test_runtime_less_jobs_are_unchanged(runner_world):
    api, alice, project = runner_world
    _info, codex = _runtime_runner(api, alice, "codex", "codex")
    job = _noop(alice, project, repo_id=API_REPO["id"])
    assert codex.claim().json()["job"]["job_id"] == job["id"]


def test_pre_review_fix_route_condition_is_unchanged(runner_world):
    api, alice, project = runner_world
    _info, codex = _runtime_runner(api, alice, "codex", "codex")
    job = _fallback_job(api, alice, project, repo_id=API_REPO["id"])
    api.db.execute(
        "UPDATE jobs SET kind = 'pre_review', packet = packet || %s WHERE id = %s",
        (
            Jsonb(
                {
                    "fix_route": {
                        "full": {"provider": "claude"},
                        "fallbacks": [{"provider": "codex"}],
                    }
                }
            ),
            job["id"],
        ),
    )
    assert codex.claim().json()["job"] is None
    assert _job_state(alice, job["id"]) == "queued"


def test_two_workspaces_never_see_each_others_runners_or_jobs(runner_world):
    api, alice, project = runner_world
    bob, bob_project = _tenant(api, "bob", 43, BOBCO, [BOB_REPO], "PVT_b")
    _alice_info, alice_codex = _runtime_runner(api, alice, "alice-codex", "codex")
    _bob_info, bob_codex = _runtime_runner(
        api, bob, "bob-codex", "codex", repos=("bobco/app",)
    )
    bob_primary_info, _bob_primary = _runtime_runner(
        api, bob, "bob-primary", "claude", repos=("bobco/app",)
    )
    api.db.execute(
        "UPDATE runner_capabilities SET inventory = jsonb_set("
        "inventory, '{repo_ids}', %s) WHERE runner_id = %s",
        (Jsonb([API_REPO["id"]]), bob_primary_info["id"]),
    )
    alice_job = _fallback_job(api, alice, project, repo_id=API_REPO["id"])
    bob_job = _fallback_job(api, bob, bob_project, repo_id=BOB_REPO["id"])

    assert alice_codex.claim().json()["job"]["job_id"] == alice_job["id"]
    assert _job_state(bob, bob_job["id"]) == "queued"
    assert bob_codex.claim().json()["job"]["job_id"] == bob_job["id"]
