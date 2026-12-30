"""Runner protocol v1 (US3 scenarios 1-6, SC-001, FR-009 … FR-020).

The world: alice owns `acme`, has a project over acme/api + acme/control, and
creates runners in the console; bob is a second tenant with his own project.
Time is faked by moving `leases.expires_at` in the database, which is the
clock the plane uses (D7).
"""

from __future__ import annotations

import concurrent.futures
import dataclasses
import logging
import threading
import time

import pytest

from atc.api import runner_v1
from atc.protocol import (
    APPROVAL_GATE,
    AUTHORING,
    AUTOP_BLOCKERS,
    CI_CLASSIFICATION,
    EPIC_CONTEXT,
    EPIC_DIRECT,
    EPIC_FINDINGS,
    GIT_IDENTITY,
    HUMAN_FOLLOWUPS,
    PRE_REVIEW_BUILTIN,
    PRE_REVIEW_COVERAGE,
    PROJECT_AUDIT,
    PROTOCOL_MAX,
    PROTOCOL_MIN,
    READ_REPOS,
    READY_BLOCKER,
    REPAIR_SPEC,
    REVIEW_ARBITRATION,
    REVIEW_SPEC,
    RUNNER_CONTROL,
    RUNNER_LOAD,
    RUNNER_TOOLS,
    RUNTIME_AUTH,
    SERVICE_INFO,
    SETUP_TURN,
    SOLO_RUNNER,
)
from atc.store import JobStore
from atc.store.leases import expire_leases
from tests import factories as f
from tests.conftest import requires_db
from tests.harness import RunnerClient
from tests.runnerworld import (
    ACME,
    API_REPO,
    BOB_REPO,
    BOBCO,
    CTL_REPO,
    _enrolled,
    _expire,
    _job_state,
    _noop,
    _runner,
    _tenant,
)

pytestmark = requires_db


@pytest.fixture(autouse=True)
def fast_poll(monkeypatch):
    monkeypatch.setattr(runner_v1, "CLAIM_POLL_SECONDS", 0.05)


# ── enrollment and authentication ────────────────────────────────────────────


def test_enrollment_rotates_a_one_time_token_into_a_credential(runner_world):
    api, alice, _ = runner_world
    info, runner = _runner(api, alice)
    token = info["enrollment_token"]
    assert token.startswith("autop_enroll_")
    assert info["status"] == "pending" and info["enrollment_pending"] is True

    r = runner.register(repos_ready=["acme/api"])
    assert r.status_code == 200
    body = r.json()
    assert body["credential"].startswith("autop_runner_")
    assert body["protocol"] == PROTOCOL_MAX
    assert body["capabilities"]["repos"] == ["acme/api"]
    # The token is spent; the credential is never sent again.
    assert (
        runner.post(
            "/register", {"protocol_min": 1, "protocol_max": PROTOCOL_MAX}, token=token
        ).status_code
        == 401
    )
    again = runner.register(repos_ready=["acme/api"])
    assert again.status_code == 200 and "credential" not in again.json()

    listed = alice.get(alice.ws(f"/runners/{info['id']}")).json()
    assert listed["status"] == "online"
    assert listed["enrollment_pending"] is False
    assert "credential" not in str(listed) and token not in str(listed)
    with api.db.transaction() as conn:
        stored = str(conn.execute("SELECT * FROM runner_credentials").fetchall())
    assert runner.token not in stored  # only the hash is stored


@pytest.mark.parametrize(
    "bearer", ["", "garbage", "autop_runner_nope", "autop_enroll_nope"]
)
def test_bad_credentials_get_401_without_detail(runner_world, bearer):
    api, _, _ = runner_world
    r = RunnerClient(api, bearer).claim()
    assert r.status_code == 401
    assert r.json() == {"detail": "invalid runner credential"}


def test_enrollment_token_cannot_claim(runner_world):
    api, alice, _ = runner_world
    _info, runner = _runner(api, alice)
    assert runner.claim().status_code == 401  # only /register takes it


def test_revoked_runner_is_locked_out(runner_world):
    api, alice, project = runner_world
    info, runner = _enrolled(api, alice)
    _noop(alice, project)
    assert alice.delete(alice.ws(f"/runners/{info['id']}")).status_code == 204
    assert runner.claim().status_code == 401
    assert runner.register().status_code == 401
    assert alice.get(alice.ws(f"/runners/{info['id']}")).json()["status"] == "revoked"


def test_reenrollment_replaces_the_old_credential(runner_world):
    api, alice, _ = runner_world
    info, runner = _enrolled(api, alice)
    old = runner.token
    fresh = alice.post(alice.ws(f"/runners/{info['id']}/enrollment")).json()
    # The old credential keeps working until the new token is used …
    assert runner.claim().status_code == 200
    replacement = RunnerClient(api, fresh["enrollment_token"])
    assert replacement.register().status_code == 200
    # … then it is dead.
    assert RunnerClient(api, old).claim().status_code == 401
    assert replacement.claim().status_code == 200


# ── protocol negotiation ─────────────────────────────────────────────────────


def test_disjoint_protocol_is_426_with_ranges_only(runner_world):
    api, alice, project = runner_world
    _info, runner = _runner(api, alice)
    r = runner.register(protocol_min=PROTOCOL_MAX + 1, protocol_max=PROTOCOL_MAX + 2)
    assert r.status_code == 426
    assert set(r.json()) == {"detail", "plane_min", "plane_max", "plane_tag"}
    # The enrollment token was not consumed by the refused attempt.
    assert runner.register().status_code == 200
    job = _noop(alice, project)
    r = runner.claim(protocol_min=PROTOCOL_MAX + 1, protocol_max=PROTOCOL_MAX + 3)
    assert r.status_code == 426
    assert "job" not in r.json()
    assert _job_state(alice, job["id"]) == "queued"


def test_protocol_maximum_is_39_and_minimum_unchanged():
    """Spec 027 FR-007 raised the floor to 16, the claim reply's
    `git_identity`; control spec 023 took 17 (post-release analysis); spec 029
    took 18, the runtime login state; control spec 035 took 19, the
    project_audit job kind (the spec names 16, taken on main by spec 027
    first); control spec 045 took 22, the review_arbitration job kind (20 and
    21 are spec 028's); control spec 042 raised the ceiling to 23, the
    interactive claim slot (the spec names 19, taken by spec 035 first). The
    Default-branch pinned review specs took 32, so spec 079's read-repository
    packets use the next version, 33; spec 086's optional Autop-blocker
    evidence and spec 087's runner tool reports raised the ceiling to 34;
    control spec 098's release-ready blocker policy raised it to 35; control
    spec 099's additive authoring assignees raised the maximum to 36; control
    spec 101's pre-review contract raises it to 37. The
    history below it (service information 8, DECISIONS.md S005; the spec on
    pre-review and PR repairs 13, C39; the approval gate 14, control spec 018;
    the ci_fix classification 15, control spec 020) is still what every
    feature constant names."""
    assert PROTOCOL_MIN == GIT_IDENTITY == 16
    assert PROJECT_AUDIT == 24
    assert RUNNER_CONTROL == 20
    assert RUNNER_LOAD == 21
    assert REVIEW_ARBITRATION == 22
    assert PRE_REVIEW_COVERAGE == 30
    assert EPIC_DIRECT == 31
    assert REVIEW_SPEC == 32
    assert READ_REPOS == 33
    assert PRE_REVIEW_BUILTIN == 37
    assert PROTOCOL_MAX == SOLO_RUNNER == 39
    assert READY_BLOCKER == 35
    assert RUNNER_TOOLS == AUTOP_BLOCKERS == 34
    assert AUTHORING == 23
    assert SETUP_TURN == 25
    assert (HUMAN_FOLLOWUPS, RUNTIME_AUTH) == (17, 18)
    assert (SERVICE_INFO, REPAIR_SPEC, APPROVAL_GATE, CI_CLASSIFICATION) == (
        8,
        13,
        14,
        15,
    )


def test_protocol_28_names_epic_context():
    assert EPIC_FINDINGS == 26 and EPIC_CONTEXT == 28


def test_only_protocol_31_can_claim_a_direct_epic_story(runner_world):
    api, alice, project = runner_world
    job = dataclasses.replace(
        f.job(project, repo_id=API_REPO["id"]),
        packet={
            "repo": "acme/api",
            "base": None,
            "epic": "acme/control#1",
            "epic_direct": True,
            "min_protocol": EPIC_DIRECT,
        },
    )
    job = JobStore(api.db, alice.workspace_id).create_job(job)
    _info, old = _enrolled(api, alice, "old30", protocol_max=30)
    assert old.claim(protocol_max=30).json()["job"] is None
    assert _job_state(alice, job.id) == "queued"
    _info, current = _enrolled(api, alice, "current31", protocol_max=31)
    claimed = current.claim(protocol_max=31).json()["job"]
    assert claimed["job_id"] == job.id
    assert claimed["protocol"] == EPIC_DIRECT


def test_only_protocol_33_can_claim_a_read_repos_packet(runner_world):
    api, alice, project = runner_world
    packet = {
        "repo": "acme/api",
        "read_repos": [{"repo": "acme/control", "id": CTL_REPO["id"], "ref": "main"}],
        "min_protocol": READ_REPOS,
    }
    job = dataclasses.replace(f.job(project, repo_id=API_REPO["id"]), packet=packet)
    job = JobStore(api.db, alice.workspace_id).create_job(job)
    _info, old = _enrolled(api, alice, "old32", protocol_max=32)
    assert old.claim(protocol_max=32).json()["job"] is None
    assert _job_state(alice, job.id) == "queued"
    _info, current = _enrolled(api, alice, "current33", protocol_max=33)
    claimed = current.claim(protocol_max=33).json()["job"]
    assert claimed["job_id"] == job.id
    assert claimed["protocol"] == READ_REPOS


def test_claim_below_35_is_not_offered_a_ready_blocker_job(runner_world):
    api, alice, project = runner_world
    job = dataclasses.replace(
        f.job(project, repo_id=API_REPO["id"]),
        packet={
            "repo": "acme/api",
            "min_protocol": READY_BLOCKER,
        },
    )
    job = JobStore(api.db, alice.workspace_id).create_job(job)
    _info, old = _enrolled(api, alice, "old34", protocol_max=34)
    assert old.claim(protocol_max=34).json()["job"] is None
    assert _job_state(alice, job.id) == "queued"
    _info, current = _enrolled(api, alice, "current35", protocol_max=35)
    claimed = current.claim(protocol_max=35).json()["job"]
    assert claimed["job_id"] == job.id
    assert claimed["protocol"] == READY_BLOCKER


def test_pre_review_claim_requires_protocol_37(api):
    from tests.test_verdicts import APP, PRE_CONFIG, SHA, World

    api.fake.add_pull("acme/app", 12, sha=SHA, draft=True, labels=())
    world = World(api, PRE_CONFIG)
    registered = world.runner.register(
        protocol_max=36,
        repos_ready=["acme/app", "acme/control"],
        runtimes_ready=["claude"],
    )
    assert registered.status_code == 200, registered.text
    assert registered.json()["protocol"] == 36
    # Build the real packet, including the repair route required at claim.
    queued = world.who.post(
        world.who.ws(f"/projects/{world.project}/jobs"),
        json={"kind": "pre_review", "repo_id": APP["id"], "pr": 12},
    )
    assert queued.status_code == 201, queued.text
    response = world.runner.claim(protocol_max=36)
    assert response.status_code == 200, response.text
    assert response.json()["job"] is None
    assert _job_state(world.who, queued.json()["id"]) == "queued"

    registered = world.runner.register(
        protocol_max=37,
        repos_ready=["acme/app", "acme/control"],
        runtimes_ready=["claude"],
    )
    assert registered.status_code == 200, registered.text
    assert registered.json()["protocol"] == 37
    response = world.runner.claim(protocol_max=37)
    assert response.status_code == 200, response.text
    claimed = response.json()["job"]
    assert claimed is not None, response.text
    assert claimed["job_id"] == queued.json()["id"]
    assert claimed["kind"] == "pre_review"
    assert claimed["protocol"] == 37
    assert claimed["packet"]["min_protocol"] == 37
    assert claimed["packet"]["skip_files"] == []


def test_a_newer_runner_negotiates_25_and_older_what_it_offers(runner_world):
    api, alice, _project = runner_world
    _info, newest = _runner(api, alice, "mini24")
    r = newest.register(protocol_min=1, protocol_max=25)
    assert r.status_code == 200, r.text
    assert r.json()["protocol"] == 25
    for older in (16, 17, 18, 19, 20, 21, 22, 23, 24):
        _info, runner = _runner(api, alice, f"older{older}")
        r = runner.register(protocol_min=1, protocol_max=older)
        assert r.status_code == 200, r.text
        assert r.json()["protocol"] == older


@pytest.mark.parametrize("older", [1, 15])
def test_a_protocol_15_runner_gets_426_on_register_and_claim(runner_world, older):
    """S1.6: a runner that would commit as its machine is refused and drains
    (the 426 body is the plane's range, which the runner's message names)."""
    api, alice, project = runner_world
    _info, current = _enrolled(api, alice, "current")
    r = current.register(protocol_min=1, protocol_max=older)
    assert r.status_code == 426
    assert (r.json()["plane_min"], r.json()["plane_max"]) == (16, PROTOCOL_MAX)
    job = _noop(alice, project)
    r = current.claim(protocol_min=1, protocol_max=older)
    assert r.status_code == 426 and "job" not in r.json()
    assert _job_state(alice, job["id"]) == "queued"
    _info, fresh = _runner(api, alice, "fresh")
    assert fresh.register(protocol_max=older).status_code == 426
    assert fresh.register().status_code == 200  # the token survived the refusal


def test_old_runner_cannot_claim_followup_job(runner_world):
    """Control spec 023 US2: an `epic_human_followups` job carries
    `min_protocol` 17; a protocol-16 runner never receives its packet, which
    stays queued for a runner that has the executor."""
    from psycopg.types.json import Jsonb

    api, alice, project = runner_world
    ready = ("acme/api", "acme/control")
    job = _noop(alice, project)
    api.db.execute(
        "UPDATE jobs SET kind = 'epic_human_followups', packet = packet || %s "
        "WHERE id = %s",
        (Jsonb({"min_protocol": HUMAN_FOLLOWUPS}), job["id"]),
    )
    _info, old = _enrolled(api, alice, "old16", ready, protocol_max=16)
    assert old.claim(protocol_max=16).json().get("job") is None
    assert _job_state(alice, job["id"]) == "queued"
    _info, new = _enrolled(api, alice, "new17", ready, protocol_max=17)
    packet = new.claim(protocol_max=17).json()["job"]
    assert packet["job_id"] == job["id"] and packet["protocol"] == 17


def test_offer_resolves_policy_to_repo_full_names(runner_world, db):
    api, alice, _project = runner_world
    from atc.store.runners import RunnerStore

    info, _client = _runner(api, alice, "offered", repo_ids=[API_REPO["id"]])
    offer = RunnerStore(db, alice.workspace_id).offer(info["id"])
    assert offer.name == "offered"
    assert offer.repos == ("acme/api",)
    assert offer.runtimes is None
    assert offer.max_concurrent_jobs == 1


def test_offer_without_a_repo_policy_lists_every_project_repo(runner_world, db):
    api, alice, _project = runner_world
    from atc.store.runners import RunnerStore

    info, _client = _runner(api, alice, "wide")
    offer = RunnerStore(db, alice.workspace_id).offer(info["id"])
    assert offer.repos == ("acme/api", "acme/control")


def test_offer_passes_a_configured_runtime_list_through(runner_world, db):
    api, alice, _project = runner_world
    from atc.store.runners import RunnerStore

    info, _client = _runner(api, alice, "narrow", runtimes=["claude"])
    offer = RunnerStore(db, alice.workspace_id).offer(info["id"])
    assert offer.runtimes == ("claude",)


def test_enrollment_read_describes_the_runner_without_consuming_the_token(runner_world):
    api, alice, _project = runner_world
    info, runner = _runner(api, alice, "mini", repo_ids=[API_REPO["id"]])

    r = runner.get("/enrollment")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["name"] == "mini"
    assert body["max_concurrent_jobs"] == 1
    assert body["policy"] == {"repos": ["acme/api"], "runtimes": None}
    assert body["protocol_max"] == PROTOCOL_MAX
    assert "credential" not in body and "token" not in body

    # the token is still usable, exactly once, for register
    assert runner.register(repos_ready=["acme/api"]).status_code == 200
    assert runner.get("/enrollment", token=info["enrollment_token"]).status_code == 401


def test_enrollment_read_rejects_a_credential_and_an_unknown_token(runner_world):
    api, alice, _project = runner_world
    _info, runner = _enrolled(api, alice)
    # `runner.token` is now a credential, which is not an enrollment token
    assert runner.get("/enrollment").status_code == 401
    assert runner.get("/enrollment", token="autop_enroll_nope").status_code == 401
    assert runner.get("/enrollment", token="").status_code == 401


def test_enrollment_read_dies_with_the_runner(runner_world):
    api, alice, _project = runner_world
    info, runner = _runner(api, alice, "doomed")
    assert alice.delete(alice.ws(f"/runners/{info['id']}")).status_code == 204
    assert runner.get("/enrollment").status_code == 401


# ── capability (FR-009) ──────────────────────────────────────────────────────


def test_reported_capability_only_narrows_policy_and_expansion_is_audited(runner_world):
    api, alice, _ = runner_world
    _info, runner = _runner(api, alice, repo_ids=[API_REPO["id"]], runtimes=["claude"])
    r = runner.register(
        repos_ready=["acme/api", "acme/control", "evil/elsewhere"],
        runtimes_ready=["claude", "codex"],
        max_concurrent_jobs=8,
    )
    body = r.json()
    assert body["capabilities"] == {
        "repos": ["acme/api"],
        "runtimes": ["claude"],
        "tools": [],
        "tool_checks": {},
        "tool_versions": {},
        "max_concurrent_jobs": 1,
    }
    assert body["ignored"] == {
        "repos": ["acme/control", "evil/elsewhere"],
        "runtimes": ["codex"],
    }
    with api.db.transaction() as conn:
        audit = conn.execute(
            "SELECT detail FROM audit_log WHERE action = 'runner_scope_expansion'"
        ).fetchone()
    assert audit["detail"]["repos"] == ["acme/control", "evil/elsewhere"]


# ── runtime login state (spec 029 US1) ────────────────────────────────────────

FAILED = {"state": "failed", "checked_at": "2026-10-09T08:00:00Z", "detail": "401"}
OK = {"state": "ok", "checked_at": "2026-10-09T09:00:00Z"}


def _auth_runner(api, who, name, runtime_auth, *, runtimes=("claude",), proto=18):
    _info, runner = _runner(api, who, name)
    r = runner.register(
        protocol_max=proto,
        # The control repo ready too: no runtime-less prepare_repo is planned.
        repos_ready=["acme/api", "acme/control"],
        runtimes_ready=list(runtimes),
        runtime_auth=runtime_auth,
    )
    assert r.status_code == 200, r.text
    return r, runner


def _listed(who, name):
    return next(r for r in who.get(who.ws("/runners")).json() if r["name"] == name)


def _codex_pre_review(api, who, project):
    job = dataclasses.replace(
        f.job(project, repo_id=API_REPO["id"], runtime="codex", mutating=False),
        kind="pre_review",
        packet={"fix_route": {"full": {"provider": "codex"}}},
    )
    return JobStore(api.db, who.workspace_id).create_job(job)


def test_a_protocol_18_registration_stores_login_state_and_offers_only_ready_runtimes(
    runner_world,
):
    api, alice, _ = runner_world
    # A runner listing a failed runtime as ready still loses it: a report
    # only narrows.
    r, runner = _auth_runner(
        api,
        alice,
        "mini",
        {"claude": OK, "codex": FAILED},
        runtimes=("claude", "codex"),
    )
    assert r.json()["protocol"] == 18
    assert r.json()["capabilities"]["runtimes"] == ["claude"]
    caps = _listed(alice, "mini")["capabilities"]
    assert caps["runtimes"] == ["claude"]
    auth = caps["runtime_auth"]
    assert set(auth) == {"claude", "codex"}
    assert auth["claude"]["state"] == "ok"
    assert auth["claude"]["checked_at"] == OK["checked_at"]
    assert auth["claude"]["failed_since"] is None
    assert auth["codex"]["state"] == "failed"
    assert auth["codex"]["detail"] == "401"
    assert auth["codex"]["checked_at"] == FAILED["checked_at"]
    assert auth["codex"]["failed_since"] and auth["codex"]["reported_at"]
    # A later passing report offers codex again.
    r = runner.register(
        protocol_max=18,
        repos_ready=["acme/api"],
        runtimes_ready=["claude", "codex"],
        runtime_auth={"claude": OK, "codex": OK},
    )
    assert r.json()["capabilities"]["runtimes"] == ["claude", "codex"]
    assert _listed(alice, "mini")["capabilities"]["runtime_auth"]["codex"]["state"] == (
        "ok"
    )


def test_a_failed_login_keeps_the_runner_off_that_runtimes_jobs(runner_world):
    api, alice, project = runner_world
    _r, dead = _auth_runner(api, alice, "dead", {"claude": OK, "codex": FAILED})
    _r, live = _auth_runner(
        api, alice, "live", {"claude": OK, "codex": OK}, runtimes=("claude", "codex")
    )
    job = _codex_pre_review(api, alice, project)
    assert dead.claim(protocol_max=18).json()["job"] is None
    packet = live.claim(protocol_max=18).json()["job"]
    assert packet["job_id"] == job.id


def test_a_registration_below_18_stores_no_login_state(runner_world):
    """A runner between the floor (16, spec 027) and RUNTIME_AUTH reports none."""
    api, alice, _ = runner_world
    below = RUNTIME_AUTH - 1
    r, _runner17 = _auth_runner(
        api,
        alice,
        "mini17",
        {"codex": FAILED},
        runtimes=("claude", "codex"),
        proto=below,
    )
    assert r.json()["protocol"] == below
    caps = _listed(alice, "mini17")["capabilities"]
    assert caps["runtime_auth"] == {}  # "not reported"
    assert caps["runtimes"] == ["claude", "codex"]  # exactly as today
    with api.db.transaction() as conn:
        n = conn.execute(
            "SELECT count(*) AS n FROM escalations "
            "WHERE reason = 'runner-provider-auth'"
        ).fetchone()["n"]
    assert n == 0


def test_unknown_runtime_names_and_states_are_dropped(runner_world):
    api, alice, _ = runner_world
    _auth_runner(
        api,
        alice,
        "mini",
        {
            "claude": {"state": "expired"},
            "gpt9": {"state": "failed", "detail": "x"},
            "codex": OK,
        },
    )
    auth = _listed(alice, "mini")["capabilities"]["runtime_auth"]
    assert set(auth) == {"codex"}
    with api.db.transaction() as conn:
        n = conn.execute("SELECT count(*) AS n FROM escalations").fetchone()["n"]
    assert n == 0


def test_the_detail_is_cut_and_redacted(runner_world):
    api, alice, _ = runner_world
    secret = "sk-" + "a" * 40
    detail = f"401 Unauthorized {secret} " + "x" * 340
    assert len(detail) > 301
    _auth_runner(api, alice, "mini", {"codex": {"state": "failed", "detail": detail}})
    stored = _listed(alice, "mini")["capabilities"]["runtime_auth"]["codex"]["detail"]
    assert len(stored) == 300
    assert secret not in stored and "[redacted]" in stored
    assert stored.startswith("401 Unauthorized [redacted] x")
    with api.db.transaction() as conn:
        row = conn.execute(
            "SELECT evidence FROM escalations WHERE reason = 'runner-provider-auth'"
        ).fetchone()
    assert row["evidence"]["reason"] == stored


def test_no_log_line_carries_the_detail(runner_world, caplog):
    caplog.set_level(logging.DEBUG)
    api, alice, _ = runner_world
    marker = "login-line-7f3a9c not logged in"
    _r, runner = _auth_runner(
        api, alice, "mini", {"codex": {"state": "failed", "detail": marker}}
    )
    runner.register(
        protocol_max=18,
        repos_ready=["acme/api"],
        runtime_auth={"codex": {"state": "failed", "detail": marker}},
    )
    assert marker in str(_listed(alice, "mini"))  # served through the API only
    alice.get(alice.ws("/escalations"))
    logged = "\n".join(f"{r.getMessage()} {r.__dict__}" for r in caplog.records)
    assert "login-line-7f3a9c" not in logged


def test_policy_cannot_name_repos_outside_the_workspace(runner_world):
    _api, alice, _ = runner_world
    r = alice.post(alice.ws("/runners"), json={"name": "x", "repo_ids": [999]})
    assert r.status_code == 422


def test_claim_matches_repo_and_runtime(runner_world):
    api, alice, project = runner_world
    _, runner = _enrolled(api, alice, repos=("acme/api",))
    api.db.execute("DELETE FROM jobs WHERE kind = 'prepare_repo'")  # its clone
    ctl_job = _noop(alice, project, repo_id=CTL_REPO["id"])  # not ready on runner
    assert runner.claim().json()["job"] is None
    api_job = _noop(alice, project, repo_id=API_REPO["id"])
    packet = runner.claim().json()["job"]
    assert packet["job_id"] == api_job["id"]
    assert packet["repo"]["full_name"] == "acme/api"
    assert _job_state(alice, ctl_job["id"]) == "queued"


# ── claims ───────────────────────────────────────────────────────────────────


def test_claim_returns_a_packet_without_secrets(runner_world):
    api, alice, project = runner_world
    _, runner = _enrolled(api, alice)
    job = _noop(alice, project, repo_id=API_REPO["id"])
    packet = runner.claim(build_tag="autop-runner/9.9").json()["job"]
    assert set(packet) == {
        "job_id",
        "attempt_id",
        "epoch",
        "ordinal",
        "protocol",
        "project_id",
        "kind",
        "target",
        "priority",
        "repo",
        "runtime",
        "mutating",
        "packet",
        "git_identity",
        "lease_expires_at",
        "lease_seconds",
        "heartbeat_seconds",
    }
    assert packet["job_id"] == job["id"] and packet["epoch"] == 1
    assert "git_identity" not in packet["packet"]  # beside the packet, not in it
    detail = alice.get(alice.ws(f"/jobs/{job['id']}")).json()
    assert detail["state"] == "leased"
    assert detail["attempts"][0]["protocol"] == PROTOCOL_MAX
    assert detail["attempts"][0]["runner_tag"] == "autop-runner/9.9"


def test_long_poll_returns_work_that_arrives_mid_wait(runner_world):
    api, alice, project = runner_world
    _, runner = _enrolled(api, alice)
    threading.Timer(0.3, lambda: _noop(alice, project)).start()
    started = time.monotonic()
    packet = runner.claim(wait_seconds=5).json()["job"]
    assert packet is not None
    assert time.monotonic() - started < 3


def test_empty_long_poll_times_out_with_no_job(runner_world):
    api, alice, _ = runner_world
    _, runner = _enrolled(api, alice)
    started = time.monotonic()
    assert runner.claim(wait_seconds=1).json() == {
        "job": None,
        "drain_requested": False,
        "control_requested": None,  # protocol 20 (spec 028)
    }
    assert 0.9 < time.monotonic() - started < 3


def test_two_runners_racing_admit_one_owner(runner_world):
    """US3-3: overlapping claims on one job — exactly one lease."""
    api, alice, project = runner_world
    _, one = _enrolled(api, alice, "one")
    _, two = _enrolled(api, alice, "two")
    _noop(alice, project)
    racers = [one, two] * 10

    def claim(runner):
        return runner.claim().json()["job"]

    with concurrent.futures.ThreadPoolExecutor(max_workers=20) as pool:
        packets = [p for p in pool.map(claim, racers) if p]
    assert len(packets) == 1


def test_claim_replay_returns_the_same_lease_to_its_owner_only(runner_world):
    api, alice, project = runner_world
    _, one = _enrolled(api, alice, "one")
    _, two = _enrolled(api, alice, "two")
    _noop(alice, project)
    first = one.claim(request_id="req-00000001").json()["job"]
    again = one.claim(request_id="req-00000001").json()["job"]
    assert (again["attempt_id"], again["epoch"]) == (
        first["attempt_id"],
        first["epoch"],
    )
    assert two.claim(request_id="req-00000001").json()["job"] is None
    one.lease(first, "complete")
    assert one.claim(request_id="req-00000001").json()["job"] is None


def test_concurrency_cap_holds(runner_world):
    api, alice, project = runner_world
    _, runner = _enrolled(api, alice)  # max_concurrent_jobs = 1
    _noop(alice, project)
    _noop(alice, project)
    assert runner.claim().json()["job"] is not None
    assert runner.claim().json()["job"] is None


def test_drain_stops_new_claims_and_is_announced(runner_world):
    api, alice, project = runner_world
    info, runner = _enrolled(api, alice)
    _noop(alice, project)
    job = runner.claim().json()["job"]
    alice.post(alice.ws(f"/runners/{info['id']}/drain"), json={"drain": True})
    assert runner.lease(job, "heartbeat").json()["drain_requested"] is True
    _noop(alice, project)
    assert runner.claim().json() == {
        "job": None,
        "drain_requested": True,
        "control_requested": None,  # protocol 20 (spec 028)
    }


# ── prepare_repo claims (spec prepare-repo.md) ───────────────────────────────


def _prepare_job(api, alice, project, runner_id, repo):
    from atc.flows import prepare
    from atc.store.leases import LeaseStore
    from atc.store.workspace import WorkspaceStore

    ws = alice.workspace_id
    p = WorkspaceStore(api.db, ws).project(project)
    job = prepare.build_job(p, runner_id, repo["id"], repo["full_name"], "main")
    return LeaseStore(api.db, ws).create_job(job)


def test_prepare_job_is_claimed_only_by_the_runner_it_names(runner_world):
    api, alice, project = runner_world
    a_info, a = _enrolled(api, alice, name="a", repos=("acme/api",))
    _b_info, b = _enrolled(api, alice, name="b", repos=("acme/api",))
    api.db.execute("DELETE FROM jobs WHERE kind = 'prepare_repo'")  # planned ones
    job = _prepare_job(api, alice, project, a_info["id"], CTL_REPO)  # neither has ctl
    assert b.claim().json()["job"] is None
    packet = a.claim().json()["job"]
    assert packet["job_id"] == job.id
    assert packet["kind"] == "prepare_repo"
    assert packet["repo"]["full_name"] == CTL_REPO["full_name"]
    assert packet["packet"]["runner_id"] == a_info["id"]
    assert packet["runtime"] is None
    assert packet["mutating"] is False


def test_work_jobs_still_need_the_repo_capability(runner_world):
    api, alice, project = runner_world
    a_info, a = _enrolled(api, alice, name="a", repos=("acme/api",))
    _prepare_job(api, alice, project, a_info["id"], CTL_REPO)
    ctl_job = _noop(alice, project, repo_id=CTL_REPO["id"])
    first = a.claim().json()["job"]
    assert first["kind"] == "prepare_repo"  # P0 precedes the noop
    r = a.lease(first, "fail", outcome={"error": "disk full"}, retryable=False)
    assert r.status_code == 200, r.text
    assert a.claim().json()["job"] is None  # the noop needs the ctl capability
    assert _job_state(alice, ctl_job["id"]) == "queued"


# ── heartbeats, events, terminal ─────────────────────────────────────────────


def test_heartbeat_extends_and_carries_cancel(runner_world):
    api, alice, project = runner_world
    _, runner = _enrolled(api, alice)
    job = _noop(alice, project)
    packet = runner.claim().json()["job"]
    beat = runner.lease(packet, "heartbeat").json()
    assert beat["cancel_requested"] is False
    assert beat["lease_expires_at"] >= packet["lease_expires_at"]
    alice.post(alice.ws(f"/jobs/{job['id']}/cancel"))
    assert runner.lease(packet, "heartbeat").json()["cancel_requested"] is True
    r = runner.lease(packet, "abandon", outcome={"reason": "cancelled"})
    assert r.json() == {"job_state": "cancelled"}


def test_first_runner_contact_restarts_leases_the_release_starved(runner_world):
    """C31: a release starts the plane well before the proxy routes runners
    back; the first runner request restarts lease clocks before it is
    handled, so a heartbeat that could not get through is not fenced."""
    api, alice, project = runner_world
    _, runner = _enrolled(api, alice)
    _noop(alice, project)
    packet = runner.claim().json()["job"]
    api.db.execute(
        "UPDATE leases SET expires_at = CURRENT_TIMESTAMP - INTERVAL '30 seconds' "
        "WHERE job_id = %s",
        (packet["job_id"],),
    )
    api.app.state.runner_contact.seen.clear()  # a fresh process
    beat = runner.lease(packet, "heartbeat")
    assert beat.status_code == 200, beat.text
    assert expire_leases(api.db) == 0
    # Only the first contact restarts the clocks; later expiry is real.
    api.db.execute(
        "UPDATE leases SET expires_at = CURRENT_TIMESTAMP - INTERVAL '30 seconds' "
        "WHERE job_id = %s",
        (packet["job_id"],),
    )
    assert runner.lease(packet, "heartbeat").status_code == 409


def test_cancelling_queued_work_is_immediate(runner_world):
    api, alice, project = runner_world
    _, runner = _enrolled(api, alice)
    job = _noop(alice, project)
    assert (
        alice.post(alice.ws(f"/jobs/{job['id']}/cancel")).json()["state"] == "cancelled"
    )
    assert runner.claim().json()["job"] is None


def test_events_are_sequenced_idempotent_and_redacted(runner_world):
    api, alice, project = runner_world
    _, runner = _enrolled(api, alice)
    job = _noop(alice, project)
    packet = runner.claim().json()["job"]
    ev = lambda n, **d: {"sequence": n, "kind": "log", "detail": d}  # noqa: E731
    secret = "ghp_" + "a" * 36
    r = runner.lease(packet, "events", events=[ev(1, m="a"), ev(2, m=secret), ev(3)])
    assert r.json() == {"next_sequence": 4}
    r = runner.lease(packet, "events", events=[ev(2), ev(3), ev(4, m="d")])
    assert r.json() == {"next_sequence": 5}  # 2 and 3 were duplicates
    r = runner.lease(packet, "events", events=[ev(5), ev(7)])
    assert r.status_code == 409
    assert r.json() == {"detail": "sequence_gap", "expected_sequence": 6}
    bad = runner.lease(packet, "events", events=[{"sequence": 6, "kind": "terminal"}])
    assert bad.status_code == 422
    events = alice.get(alice.ws(f"/jobs/{job['id']}")).json()["attempts"][0]["events"]
    assert [e["sequence"] for e in events] == [0, 1, 2, 3, 4, 5]
    assert secret not in str(events) and "[redacted]" in str(events)


def test_terminal_transitions_happen_once(runner_world):
    api, alice, project = runner_world
    _, runner = _enrolled(api, alice)
    job = _noop(alice, project)
    packet = runner.claim().json()["job"]
    assert runner.lease(packet, "complete", outcome={"ok": 1}).json() == {
        "job_state": "succeeded"
    }
    # A replay (lost response) gets the same answer; anything else is terminal.
    assert runner.lease(packet, "complete").json() == {"job_state": "succeeded"}
    for path in ("fail", "abandon", "heartbeat"):
        r = runner.lease(packet, path)
        assert r.status_code == 409
        assert r.json() == {"detail": "stale_lease", "reason": "terminal"}
    events = alice.get(alice.ws(f"/jobs/{job['id']}")).json()["attempts"][0]["events"]
    assert [e["kind"] for e in events].count("terminal") == 1


def test_a_superseded_runner_is_fenced_everywhere(runner_world):
    """US3-5 / FR-011: after expiry and reclaim, the old epoch cannot heartbeat,
    write events, or finish — and the new owner is unaffected."""
    api, alice, project = runner_world
    _, one = _enrolled(api, alice, "one")
    _, two = _enrolled(api, alice, "two")
    job = _noop(alice, project)
    old = one.claim().json()["job"]
    _expire(api, job["id"])
    assert one.lease(old, "heartbeat").json() == {
        "detail": "stale_lease",
        "reason": "expired",
    }
    assert expire_leases(api.db) == 1
    new = two.claim().json()["job"]
    assert new["epoch"] > old["epoch"]
    for path, extra in (
        ("heartbeat", {}),
        ("complete", {}),
        ("events", {"events": [{"sequence": 1, "kind": "log"}]}),
    ):
        r = one.lease(old, path, **extra)
        assert r.status_code == 409, path
        assert r.json()["reason"] == "superseded"
    # A forged epoch on the live attempt is superseded too.
    forged = {**new, "epoch": new["epoch"] + 1}
    assert two.lease(forged, "heartbeat").json()["reason"] == "superseded"
    assert two.lease(new, "complete").json() == {"job_state": "succeeded"}


def test_retryable_failures_requeue_until_exhausted(runner_world):
    api, alice, project = runner_world
    _, runner = _enrolled(api, alice)
    job = _noop(alice, project)
    for _ in range(2):
        packet = runner.claim().json()["job"]
        r = runner.lease(packet, "fail", retryable=True, outcome={"e": "flaky"})
        assert r.json() == {"job_state": "queued"}
    packet = runner.claim().json()["job"]
    assert packet["ordinal"] == 3
    r = runner.lease(packet, "fail", retryable=True)
    assert r.json() == {"job_state": "exhausted"}
    assert _job_state(alice, job["id"]) == "exhausted"


# ── tenancy ──────────────────────────────────────────────────────────────────


def test_runners_never_cross_workspaces(runner_world):
    api, alice, alice_project = runner_world
    bob, bob_project = _tenant(api, "bob", 43, BOBCO, [BOB_REPO], "PVT_b")
    _, alice_runner = _enrolled(api, alice)
    _, bob_runner = _enrolled(api, bob, repos=("bobco/app",))
    alice_job = _noop(alice, alice_project)
    assert bob_runner.claim().json()["job"] is None  # never sees alice's work
    packet = alice_runner.claim().json()["job"]
    for path in ("heartbeat", "complete", "events"):
        extra = {"events": [{"sequence": 1, "kind": "log"}]} if path == "events" else {}
        r = bob_runner.lease(packet, path, **extra)
        assert r.status_code == 404, path
    # Bob cannot see or manage alice's runner or job from the console.
    runner_id = alice.get(alice.ws("/runners")).json()[0]["id"]
    assert bob.get(bob.ws(f"/runners/{runner_id}")).status_code == 404
    assert bob.post(bob.ws(f"/jobs/{alice_job['id']}/cancel")).status_code == 404
    assert bob.delete(bob.ws(f"/runners/{runner_id}")).status_code == 404
    assert alice_runner.lease(packet, "complete").json() == {"job_state": "succeeded"}
    _ = bob_project


def test_runner_secrets_appear_only_in_their_one_response(runner_world, caplog):
    """SC-004 for the runner protocol: the enrollment token is returned once (on
    create), the credential once (on enrollment); no other response, error,
    or log record carries either."""
    import logging

    caplog.set_level(logging.DEBUG)
    api, alice, project = runner_world
    info, runner = _runner(api, alice)
    token = info["enrollment_token"]
    from atc.protocol import PROTOCOL_MAX

    unsupported = PROTOCOL_MAX + 1
    seen = [runner.register(protocol_min=unsupported, protocol_max=unsupported).text]
    enrolled = runner.register(repos_ready=["acme/api"])
    credential = enrolled.json()["credential"]
    job = _noop(alice, project)
    packet = runner.claim().json()["job"]
    seen += [
        str(packet),
        runner.lease(packet, "heartbeat").text,
        runner.lease(
            packet,
            "events",
            events=[{"sequence": 1, "kind": "log", "detail": {"m": credential}}],
        ).text,
        runner.lease(packet, "complete").text,
        runner.lease(packet, "fail").text,
        alice.get(alice.ws("/runners")).text,
        alice.get(alice.ws(f"/jobs/{job['id']}")).text,
        runner.post(
            "/register", {"protocol_min": 1, "protocol_max": PROTOCOL_MAX}, token=token
        ).text,
    ]
    haystack = "\n".join(seen) + "\n".join(r.getMessage() for r in caplog.records)
    assert token not in haystack
    assert credential not in haystack


def test_revocation_during_a_long_poll_stops_the_claim(runner_world):
    api, alice, project = runner_world
    info, runner = _enrolled(api, alice)

    def later():
        time.sleep(0.3)
        alice.delete(alice.ws(f"/runners/{info['id']}"))
        _noop(alice, project)

    threading.Thread(target=later).start()
    assert runner.claim(wait_seconds=2).json()["job"] is None


def test_malformed_event_timestamp_is_a_422_not_a_500(runner_world):
    api, alice, project = runner_world
    _, runner = _enrolled(api, alice)
    _noop(alice, project)
    packet = runner.claim().json()["job"]
    r = runner.lease(
        packet,
        "events",
        events=[{"sequence": 1, "kind": "log", "occurred_at": "garbage"}],
    )
    assert r.status_code == 422


# ── per-job publishing tokens (D-A) ──────────────────────────────────────────


def _minted(api):
    return [m for m in api.fake.minted if m.get("repository_ids")]


def _leased(api, alice, project, **job):
    _, runner = _enrolled(api, alice)
    _noop(alice, project, **job)
    return runner, runner.claim().json()["job"]


def test_token_is_a_fresh_coder_token_for_exactly_the_jobs_repo(runner_world):
    api, alice, project = runner_world
    runner, packet = _leased(api, alice, project, repo_id=API_REPO["id"])
    first = runner.lease(packet, "token")
    second = runner.lease(packet, "token")
    assert first.status_code == 200, first.text
    assert first.json()["repo"] == "acme/api"
    assert first.json()["token"] != second.json()["token"]  # never cached
    minted = _minted(api)
    assert [m["repository_ids"] for m in minted] == [[API_REPO["id"]]] * 2
    coder = api.fake.installations[minted[0]["installation_id"]]
    assert coder.app == "coder"
    with api.db.transaction() as conn:
        audits = conn.execute(
            "SELECT detail::text AS d FROM audit_log WHERE action = 'publishing_token'"
        ).fetchall()
    assert len(audits) == 2
    assert first.json()["token"] not in str(audits)


def test_token_refuses_both_repository_selectors(runner_world):
    api, alice, project = runner_world
    runner, packet = _leased(api, alice, project, repo_id=API_REPO["id"])
    api.fake.minted.clear()

    result = runner.lease(packet, "token", audit_repo="acme/api", read_repo="acme/api")

    assert result.status_code == 422
    assert result.json()["detail"] == "choose one repository selector"
    assert _minted(api) == []


def test_no_token_without_the_live_lease(runner_world):
    api, alice, project = runner_world
    runner, packet = _leased(api, alice, project, repo_id=API_REPO["id"])
    _expire(api, packet["job_id"])
    r = runner.lease(packet, "token")
    assert r.status_code == 409 and r.json()["reason"] == "expired"
    forged = {**packet, "epoch": packet["epoch"] + 1}
    assert runner.lease(forged, "token").status_code == 409
    assert _minted(api) == []


def test_no_token_for_a_job_without_a_repo(runner_world):
    api, alice, project = runner_world
    runner, packet = _leased(api, alice, project)
    assert runner.lease(packet, "token").status_code == 422
    assert _minted(api) == []


def test_no_token_for_a_paused_project_or_lost_ownership(runner_world):
    api, alice, project = runner_world
    runner, packet = _leased(api, alice, project, repo_id=API_REPO["id"])
    alice.patch(alice.ws(f"/projects/{project}"), json={"status": "paused"})
    r = runner.lease(packet, "token")
    assert r.status_code == 422 and "paused" in r.json()["detail"]
    assert _minted(api) == []
    alice.patch(alice.ws(f"/projects/{project}"), json={"status": "active"})
    api.fake.set_role("acme", "alice", "member")
    alice.post(alice.ws(f"/orgs/{ACME['id']}/verify"))
    # Resuming plans an audit with a scoped ATC token for its control-repo read.
    # Measure only the denied publishing request after ownership is revoked.
    api.fake.minted.clear()
    assert runner.lease(packet, "token").status_code == 422
    assert _minted(api) == []


def test_no_token_once_coder_is_uninstalled(runner_world):
    api, alice, project = runner_world
    runner, packet = _leased(api, alice, project, repo_id=API_REPO["id"])
    coder_id = next(
        i
        for i, inst in api.fake.installations.items()
        if inst.app == "coder" and inst.account["login"] == "acme"
    )
    api.webhook(
        "coder",
        "installation",
        {
            "action": "deleted",
            "installation": {"id": coder_id, "account": ACME},
        },
    )
    # The deletion uncovers the control repo: the project waits (spec 032
    # US2), so no token is minted for it.
    r = runner.lease(packet, "token")
    assert r.status_code == 422
    assert r.json()["detail"] == "the project is paused; no publishing tokens"
    # Underneath that, the missing Coder installation refuses on its own.
    api.db.execute(
        "UPDATE projects SET status = 'active', paused_reason = NULL WHERE id = %s",
        (project,),
    )
    r = runner.lease(packet, "token")
    assert r.status_code == 422 and "Coder" in r.json()["detail"]


def test_another_workspaces_runner_gets_no_token(runner_world):
    api, alice, project = runner_world
    bob, _ = _tenant(api, "bob", 43, BOBCO, [BOB_REPO], "PVT_b")
    _, packet = _leased(api, alice, project, repo_id=API_REPO["id"])
    _, bob_runner = _enrolled(api, bob, "bobs", repos=("bobco/app",))
    assert bob_runner.lease(packet, "token").status_code == 404
    assert _minted(api) == []
