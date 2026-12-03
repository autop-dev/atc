"""The no-agent exact-SHA credential recovery (core 5885ecf, #464; D78).

Ported from example-org/autopilot-core tests/test_dispatcher.py (the
`retry_preserved_credential_publication` callers: a credential-only
publication failure with a durable expected SHA is republished exactly, and
no state of it authorises a replacement coding run). Autop adaptation under
test: the pending record lives in `retry_state` beside the terminal report;
the sweep queues `implement` with `packet.recover`, addressed to the runner
that kept the checkout (`packet.runner_id`) and gated to protocol 4
(`packet.min_protocol`); the claim query admits only that runner at that
version; a runner that cannot take it, or never claims, is a hand-off.
"""

from __future__ import annotations

import pytest

from atc.api import runner_v1
from atc.flows import credential_recovery
from atc.flows import sweep as sweeps
from atc.protocol import PROTOCOL_MAX
from atc.store import WorkspaceStore, incidents
from tests.conftest import requires_db
from tests.harness import RunnerClient
from tests.world import World, run

pytestmark = requires_db

KEPT = "c" * 40
BRANCH = "feat/issue-7"
KEY = "impl:acme/app#7:credential-recovery"
PUSH_REFUSED = {
    "run": run(
        False,
        subtype="credential_invalid",
        result="credential_invalid: push refused",
        publication_expected_sha=KEPT,
        publication_branch=BRANCH,
    ),
    "branch": BRANCH,
    "branch_owner": "runner",
    "branch_head": KEPT,
    "credential": {
        "state": "credential_invalid",
        "detail": "Autop refused the job credential — the project is paused",
    },
}
AUTH_FAILED = {
    "run": run(
        False,
        subtype="publication_check_auth_failed",
        result="publication_check_auth_failed: branch='feat/issue-7'",
        publication_expected_sha=KEPT,
    ),
    "branch": BRANCH,
    "branch_owner": "runner",
    "branch_head": KEPT,
    "credential": {
        "state": "publication_check_auth_failed",
        "detail": "remote query rc=128: HTTP 403 forbidden",
    },
}
PUBLISHED = {
    "run": run(
        True,
        result="exact-SHA recovery published",
        pushed=True,
        pr="40",
        pushed_sha=KEPT,
    ),
    "pr": 40,
    "branch": BRANCH,
    "head_sha": KEPT,
    "recovery": "exact_sha_published",
}
REFUSED = {
    "note": "exact-SHA recovery refused: worktree has uncommitted changes",
    "recovery": "exact_sha_refused",
    "reason": "worktree has uncommitted changes",
    "branch": BRANCH,
}
P4 = {"protocol_min": 1, "protocol_max": PROTOCOL_MAX}


@pytest.fixture(autouse=True)
def fast_poll(monkeypatch):
    monkeypatch.setattr(runner_v1, "CLAIM_POLL_SECONDS", 0.05)


@pytest.fixture
def world(api):
    fake = api.fake
    fake.issues[("acme/app", 7)] = {
        "number": 7,
        "body": "Do the thing",
        "state": "open",
        "labels": [{"name": "P1"}, {"name": "autop"}],
    }
    fake.add_card("acme", 1, "acme/app", 7, status="In Progress")
    w = World(api)
    # The runner that keeps the checkout speaks protocol 4 or later.
    r = w.runner.register(
        protocol_max=PROTOCOL_MAX,
        repos_ready=["acme/app"],
        runtimes_ready=["claude", "codex"],
    )
    assert r.status_code == 200 and r.json()["protocol"] == PROTOCOL_MAX, r.text
    _no_clones(api)
    return w


def _no_clones(api):
    """Registering at protocol >= 3 plans clones of repos the runner lacks
    (acme/control, D74); they would take these tests' claims."""
    api.db.execute("DELETE FROM jobs WHERE kind = 'prepare_repo'")


def _svc(api):
    return api.app.state.services


def _project(world):
    return WorkspaceStore(world.api.db, world.workspace_id).project(world.project)


def _sweep(world):
    return sweeps.run(_svc(world.api), _project(world))


def _record(world):
    with world.api.db.transaction() as conn:
        return credential_recovery.pending(
            conn, world.workspace_id, world.project, "acme/app", 7
        )


def _implements(api):
    with api.db.transaction() as conn:
        rows = conn.execute(
            "SELECT id, state, note, packet FROM jobs WHERE kind = 'implement' "
            "ORDER BY created_at"
        ).fetchall()
    return [dict(r) for r in rows]


def _live(api):
    return [j for j in _implements(api) if j["state"] in ("queued", "leased")]


def _runner_id(world):
    """The world's own runner ("mini"), never a second one a test enrolls."""
    with world.api.db.transaction() as conn:
        row = conn.execute(
            "SELECT id FROM runners WHERE workspace_id = %s AND name = 'mini'",
            (world.workspace_id,),
        ).fetchone()
        return str(row["id"])


def _audits(api, action):
    with api.db.transaction() as conn:
        return conn.execute(
            "SELECT detail FROM audit_log WHERE action = %s", (action,)
        ).fetchall()


def _heal(world):
    """The credential works again (the D77 token clear, done directly)."""
    with world.api.db.transaction() as conn:
        incidents.clear(
            conn,
            world.workspace_id,
            world.project,
            "acme",
            incidents.CREDENTIAL_INVALID,
        )


def _fail_push(world, outcome=PUSH_REFUSED):
    job = world.job("implement", issue=7)
    assert world.report(job, outcome, "fail").status_code == 200
    return job


def _queued_recovery(world):
    _fail_push(world)
    _heal(world)
    _sweep(world)
    (live,) = _live(world.api)
    return live


def _escalations(world):
    return [
        a
        for a in world.actions()
        if a["kind"] == "escalate"
        and a["payload"]["policy_id"] == "implement-worktree-recovery"
    ]


# ── the pending record ───────────────────────────────────────────────────────


def test_a_refused_push_with_a_kept_sha_records_a_pending_recovery(world, api):
    job = _fail_push(world)
    record = _record(world)
    assert record["sha"] == KEPT and record["branch"] == BRANCH
    assert record["runner_id"] == _runner_id(world)
    assert record["source_job_id"] == job["job_id"]
    assert record["cause"] == "credential_invalid"
    assert len(_audits(api, "credential_recovery_pending")) == 1
    # Still the D77 settle: uncharged, no hand-off.
    assert world.state(job["job_id"])["state"] == "failed"


@pytest.mark.parametrize("sha", ["", "not-a-sha", "C" * 39])
def test_no_durable_sha_means_no_recovery_record(world, sha):
    outcome = {**PUSH_REFUSED, "run": {**PUSH_REFUSED["run"]}}
    outcome["run"]["publication_expected_sha"] = sha
    _fail_push(world, outcome)
    assert _record(world) == {}


def test_a_pending_recovery_refuses_every_fresh_implement(world, api):
    _fail_push(world)
    r = world.who.post(
        world.who.ws(f"/projects/{world.project}/jobs"),
        json={"kind": "implement", "repo_id": 8801, "issue": 7},
    )
    assert r.status_code == 422 and "exact-SHA" in r.json()["detail"]


# ── the sweep queues it for its runner, gated to protocol 4 ─────────────────


def test_the_sweep_queues_the_recovery_for_the_runner_that_kept_it(world, api):
    _fail_push(world)
    _heal(world)
    report = _sweep(world)
    (live,) = _live(api)
    packet = live["packet"]
    assert packet["recover"] == {"sha": KEPT, "branch": BRANCH}
    assert packet["runner_id"] == _runner_id(world)
    assert packet["min_protocol"] == 4
    assert "exact-SHA recovery queued" in report["notes"]
    # Only one implement: the pick did not add a fresh run beside it.
    assert all(d["kind"] != "implement" for d in report["dispatched"])
    # A second sweep keeps the one job and dispatches nothing new.
    _sweep(world)
    assert [j["id"] for j in _live(api)] == [live["id"]]


def test_a_held_org_waits_and_queues_nothing(world, api):
    _fail_push(world)
    with api.db.transaction() as conn:
        # The D78 hold: the scheduler would not sweep; a forced sweep
        # (the console's "Sweep now" clears the hold first) still waits here.
        assert incidents.held(conn, world.workspace_id, world.project)
    _sweep(world)
    assert _live(api) == []
    assert _record(world)["sha"] == KEPT


def test_only_the_bound_runner_at_protocol_4_can_claim_it(world, api):
    live = _queued_recovery(world)
    other = world.who.post(world.who.ws("/runners"), json={"name": "other"}).json()
    second = RunnerClient(api, other["enrollment_token"])
    second.register(repos_ready=["acme/app"], runtimes_ready=["claude"])
    _no_clones(api)
    assert second.claim(**P4).json().get("job") is None
    # The bound runner at protocol 3 (an old build on the same credential) is
    # refused at the floor (16, spec 027).
    assert world.runner.claim(protocol_max=3).status_code == 426
    claimed = world.runner.claim(**P4).json()["job"]
    assert claimed["job_id"] == str(live["id"])
    assert claimed["protocol"] == PROTOCOL_MAX
    assert claimed["packet"]["recover"]["sha"] == KEPT


# ── settle ───────────────────────────────────────────────────────────────────


def test_a_published_recovery_settles_as_a_publication_and_closes(world, api):
    api.fake.add_pull("acme/app", 40, sha=KEPT, ref=BRANCH, draft=True)
    _queued_recovery(world)
    job = world.runner.claim(**P4).json()["job"]
    r = world.report(job, PUBLISHED)
    assert r.json()["job_state"] == "succeeded"
    kinds = [(a["kind"], a["payload"].get("to")) for a in world.actions(job["job_id"])]
    assert ("card", "In Progress") in kinds and ("ready", None) in kinds
    assert ("card", "Ready for Review") in kinds
    assert _record(world) == {}
    world.run_actions()
    assert api.fake.card("acme", 1, "acme/app", 7)["status"] == "Ready for Review"
    _sweep(world)
    assert _live(api) == []


@pytest.mark.parametrize("subtype", ["paused-on-question", "implementation_blocked"])
def test_a_held_recovery_is_a_blocked_hand_off_not_a_publication(world, api, subtype):
    """Spec 005 US2: a hold found by the recovery keeps the kept commit
    unpublished and adds no second hand-off to the one a person already owns."""
    api.fake.add_pull("acme/app", 40, sha=KEPT, ref=BRANCH, draft=True)
    _queued_recovery(world)
    job = world.runner.claim(**P4).json()["job"]
    held = {**PUBLISHED, "run": {**PUBLISHED["run"], "subtype": subtype}}
    assert world.report(job, held).json()["job_state"] == "needs_human"
    assert [a["kind"] for a in world.actions(job["job_id"])] == ["card"]
    assert _escalations(world) == []
    assert api.fake.pulls[("acme/app", 40)]["draft"] is True
    assert api.fake.card("acme", 1, "acme/app", 7)["status"] == "Blocked"


def test_an_auth_proof_recovery_clears_its_incident_on_the_proven_push(world, api):
    _fail_push(world, AUTH_FAILED)
    with api.db.transaction() as conn:
        assert incidents.open_incidents(conn, world.workspace_id, world.project)
    _sweep(world)
    job = world.runner.claim(**P4).json()["job"]
    assert job["packet"]["recover"]["sha"] == KEPT
    world.report(job, PUBLISHED)
    with api.db.transaction() as conn:
        assert incidents.open_incidents(conn, world.workspace_id, world.project) == []


def test_a_refused_recovery_is_one_hand_off_and_never_a_new_run(world, api):
    _queued_recovery(world)
    job = world.runner.claim(**P4).json()["job"]
    r = world.report(job, REFUSED, "fail", effect_free=True)
    assert r.json()["job_state"] == "needs_human"
    (escalation,) = _escalations(world)
    assert "uncommitted" in escalation["payload"]["reason"]
    assert _record(world)["handed_off"] is True
    world.run_actions()
    assert api.fake.card("acme", 1, "acme/app", 7)["status"] == "Blocked"
    _sweep(world)
    assert _live(api) == []


def test_a_still_refused_credential_keeps_the_recovery_pending(world, api):
    _queued_recovery(world)
    job = world.runner.claim(**P4).json()["job"]
    world.report(
        job,
        {"note": "credential_invalid", "credential": PUSH_REFUSED["credential"]},
        "fail",
        effect_free=True,
    )
    assert _record(world)["sha"] == KEPT
    assert _escalations(world) == []
    _heal(world)
    _sweep(world)
    (live,) = _live(api)
    assert live["packet"]["recover"]["sha"] == KEPT


# ── the binding is dropped, never replaced by an agent ──────────────────────


def test_an_old_runner_gets_a_hand_off_not_a_job(world, api):
    _fail_push(world)
    _heal(world)
    # Registered at 3 before the floor rose to 16 (spec 027).
    api.db.execute("UPDATE runners SET protocol = 3")
    report = _sweep(world)
    assert _live(api) == []
    assert "protocol 3" in report["notes"]
    (escalation,) = _escalations(world)
    assert KEPT in escalation["payload"]["reason"]
    assert _record(world)["handed_off"] is True


def test_a_draining_runner_drops_the_binding(world, api):
    live = _queued_recovery(world)
    rid = _runner_id(world)
    r = world.who.post(world.who.ws(f"/runners/{rid}/drain"), json={"drain": True})
    assert r.status_code in (200, 204), r.text
    _sweep(world)
    assert world.state(str(live["id"]))["state"] == "needs_human"
    assert len(_escalations(world)) == 1
    assert _record(world)["handed_off"] is True


def test_a_revoked_runner_cancels_the_bound_job_and_hands_off(world, api):
    live = _queued_recovery(world)
    rid = _runner_id(world)
    r = world.who.delete(world.who.ws(f"/runners/{rid}"))
    assert r.status_code in (200, 204), r.text
    assert world.state(str(live["id"]))["state"] == "cancelled"
    _sweep(world)
    assert _live(api) == []
    assert len(_escalations(world)) == 1


def test_an_unclaimed_recovery_is_handed_off_after_n_sweeps(world, api):
    live = _queued_recovery(world)
    for _ in range(credential_recovery.UNCLAIMED_SWEEPS - 1):
        _sweep(world)
        assert world.state(str(live["id"]))["state"] == "queued"
    _sweep(world)
    assert world.state(str(live["id"]))["state"] == "needs_human"
    assert len(_escalations(world)) == 1
    _sweep(world)
    assert _live(api) == []


# ── the generalised claim predicate ──────────────────────────────────────────


def _noop_with(world, **packet):
    r = world.who.post(
        world.who.ws(f"/projects/{world.project}/jobs"), json={"kind": "noop"}
    )
    job_id = r.json()["id"]
    from psycopg.types.json import Jsonb

    world.api.db.execute(
        "UPDATE jobs SET packet = packet || %s WHERE id = %s", (Jsonb(packet), job_id)
    )
    return job_id


def test_any_job_naming_a_runner_is_claimable_by_that_runner_only(world, api):
    other = world.who.post(world.who.ws("/runners"), json={"name": "other"}).json()
    second = RunnerClient(api, other["enrollment_token"])
    second.register(repos_ready=["acme/app"], runtimes_ready=["claude"])
    _no_clones(api)
    job_id = _noop_with(world, runner_id=_runner_id(world))
    assert second.claim(**P4).json().get("job") is None
    assert world.runner.claim(**P4).json()["job"]["job_id"] == job_id


@pytest.mark.parametrize("value", [None, "", "somebody"])
def test_a_null_or_foreign_runner_id_matches_no_runner(world, value):
    _noop_with(world, runner_id=value)
    assert world.runner.claim(**P4).json().get("job") is None


@pytest.mark.parametrize(
    ("value", "claimable_at"),
    [
        (PROTOCOL_MAX, True),
        (str(PROTOCOL_MAX), True),
        (PROTOCOL_MAX + 1, None),
        ("x", None),
        (-1, None),
    ],
)
def test_min_protocol_gates_the_claim(world, value, claimable_at):
    job_id = _noop_with(world, min_protocol=value)
    got = world.runner.claim(**P4).json().get("job")
    assert (got or {}).get("job_id") == (job_id if claimable_at else None)


def test_a_hand_off_holds_until_a_human_returns_the_card_to_todo(world, api):
    _queued_recovery(world)
    job = world.runner.claim(**P4).json()["job"]
    world.report(job, REFUSED, "fail", effect_free=True)
    # Before the outbox lands the Blocked move, a sweep still sees the card
    # In Progress: the tombstone keeps it from a fresh pick.
    _sweep(world)
    assert _live(api) == []
    world.run_actions()
    assert api.fake.card("acme", 1, "acme/app", 7)["status"] == "Blocked"
    # A human's Todo is authority: the record ends and a fresh run may start.
    api.fake.card("acme", 1, "acme/app", 7)["status"] = "Todo"
    issue = api.fake.issues[("acme/app", 7)]
    issue["labels"] = [x for x in issue["labels"] if x["name"] != "needs-human"]
    _sweep(world)
    assert _record(world) == {}
    _sweep(world)
    (live,) = _live(api)
    assert "recover" not in live["packet"]


def test_a_done_card_ends_a_pending_recovery(world, api):
    _fail_push(world)
    _heal(world)
    api.fake.card("acme", 1, "acme/app", 7)["status"] = "Done"
    _sweep(world)
    assert _record(world) == {}
    assert _live(api) == []
