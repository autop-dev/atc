"""The interactive claim slot (control spec 042 US12, FR-060; protocol 20).

A claim filtered to `kinds: ["authoring_turn"]` offers only chat turns and
passes the runner's concurrency cap. A turn never counts against that cap and a
runner never holds two at once, whichever claim loop takes them; an unfiltered
claim is otherwise unchanged. A runner below `AUTHORING` never receives a
turn, even one whose packet lacks `min_protocol`.
"""

from __future__ import annotations

import pytest
from psycopg.types.json import Jsonb

from atc.protocol import AUTHORING, PROTOCOL_MAX, SETUP_TURN
from tests.conftest import requires_db
from tests.runnerworld import _enrolled, _job_state, _noop, _runner

pytestmark = requires_db

TURN = ["authoring_turn"]
INTERACTIVE = ["authoring_turn", "setup_turn"]
READY = ("acme/api", "acme/control")


def _as(api, job_id, kind, **packet):
    api.db.execute(
        "UPDATE jobs SET kind = %s, packet = packet || %s WHERE id = %s",
        (kind, Jsonb(packet), job_id),
    )


def _turn(api, who, project):
    job = _noop(who, project)
    _as(api, job["id"], "authoring_turn", min_protocol=AUTHORING)
    return job


def _setup_turn(api, who, project):
    job = _noop(who, project)
    _as(api, job["id"], "setup_turn", min_protocol=SETUP_TURN)
    return job


def _busy_runner(api, alice, project, name="mini"):
    """A one-slot runner at the plane's protocol running an implement job."""
    _info, runner = _enrolled(api, alice, name, READY)
    held = _noop(alice, project)
    claimed = runner.claim().json()["job"]
    assert claimed["job_id"] == held["id"]
    _as(api, held["id"], "implement")
    return runner


def test_the_filtered_claim_passes_the_cap_for_one_turn(runner_world):
    api, alice, project = runner_world
    runner = _busy_runner(api, alice, project)
    first, second = _turn(api, alice, project), _turn(api, alice, project)

    # Unfiltered, the runner is at its cap: nothing, as before protocol 20.
    assert runner.claim().json()["job"] is None
    # The interactive slot takes a turn past the cap.
    turn = runner.claim(kinds=TURN).json()["job"]
    assert turn["job_id"] == first["id"] and turn["kind"] == "authoring_turn"
    assert turn["protocol"] == PROTOCOL_MAX
    # A second turn waits while the first one's lease is live.
    assert runner.claim(kinds=TURN).json()["job"] is None
    assert _job_state(alice, second["id"]) == "queued"


def test_the_filtered_claim_offers_only_turns(runner_world):
    api, alice, project = runner_world
    _info, runner = _enrolled(api, alice, "idle", READY)
    plain = _noop(alice, project)
    assert runner.claim(kinds=TURN).json()["job"] is None
    assert _job_state(alice, plain["id"]) == "queued"
    # The regular slot still takes it, and may take a turn when free.
    assert runner.claim().json()["job"]["job_id"] == plain["id"]


def test_an_unfiltered_claim_never_takes_a_second_turn(runner_world):
    api, alice, project = runner_world
    info, runner = _runner(api, alice, "wide")
    api.db.execute(
        "UPDATE runners SET max_concurrent_jobs = 2 WHERE id = %s", (info["id"],)
    )
    r = runner.register(repos_ready=list(READY), max_concurrent_jobs=2)
    assert r.status_code == 200, r.text
    first, second = _turn(api, alice, project), _turn(api, alice, project)
    plain = _noop(alice, project)

    assert runner.claim().json()["job"]["job_id"] == first["id"]
    # A regular slot is free, but the runner already holds a turn.
    assert runner.claim().json()["job"]["job_id"] == plain["id"]
    assert runner.claim(kinds=TURN).json()["job"] is None
    assert _job_state(alice, second["id"]) == "queued"


def test_both_interactive_kinds_share_one_reserved_slot(runner_world):
    api, alice, project = runner_world
    runner = _busy_runner(api, alice, project)
    setup_turn = _setup_turn(api, alice, project)
    authoring_turn = _turn(api, alice, project)
    claimed = runner.claim(kinds=INTERACTIVE).json()["job"]
    assert claimed["job_id"] == setup_turn["id"]
    assert claimed["kind"] == "setup_turn" and claimed["protocol"] == PROTOCOL_MAX
    assert runner.claim(kinds=INTERACTIVE).json()["job"] is None
    assert _job_state(alice, authoring_turn["id"]) == "queued"


def test_pre_setup_runner_never_receives_a_setup_turn(runner_world):
    api, alice, project = runner_world
    old = SETUP_TURN - 1
    _info, runner = _enrolled(api, alice, "old-setup", READY, protocol_max=old)
    setup_turn = _setup_turn(api, alice, project)
    assert runner.claim(protocol_max=old).json()["job"] is None
    assert runner.claim(protocol_max=old, kinds=INTERACTIVE).status_code == 422
    assert _job_state(alice, setup_turn["id"]) == "queued"


def test_a_turn_taken_first_leaves_the_regular_slot_free(runner_world):
    api, alice, project = runner_world
    _info, runner = _enrolled(api, alice, "mini", READY)  # one regular slot
    turn = _turn(api, alice, project)
    plain = _noop(alice, project)
    assert runner.claim(kinds=TURN).json()["job"]["job_id"] == turn["id"]
    assert runner.claim().json()["job"]["job_id"] == plain["id"]
    # Now at the cap: nothing more on either path.
    _noop(alice, project)
    _turn(api, alice, project)
    assert runner.claim().json()["job"] is None
    assert runner.claim(kinds=TURN).json()["job"] is None


def test_a_turn_frees_the_slot_when_its_lease_ends(runner_world):
    api, alice, project = runner_world
    runner = _busy_runner(api, alice, project)
    first, second = _turn(api, alice, project), _turn(api, alice, project)
    assert runner.claim(kinds=TURN).json()["job"]["job_id"] == first["id"]
    api.db.execute(
        "UPDATE leases SET expires_at = CURRENT_TIMESTAMP - INTERVAL '1 second' "
        "WHERE job_id = %s",
        (first["id"],),
    )
    assert runner.claim(kinds=TURN).json()["job"]["job_id"] == second["id"]


def test_a_filtered_replay_never_returns_another_kind(runner_world):
    """A request id reused under the filter is refused, not answered with the
    lease the unfiltered claim took (FR-060)."""
    api, alice, project = runner_world
    _info, runner = _enrolled(api, alice, "mini", READY)
    held = _noop(alice, project)
    rid = "claim-request-x"
    first = runner.claim(request_id=rid).json()["job"]
    assert first["job_id"] == held["id"]
    _as(api, held["id"], "implement")
    turn = _turn(api, alice, project)

    r = runner.claim(request_id=rid, kinds=TURN)
    assert r.status_code == 422, r.text
    # The unfiltered replay still answers with its lease; the turn is untouched.
    assert runner.claim(request_id=rid).json()["job"]["job_id"] == held["id"]
    assert _job_state(alice, turn["id"]) == "queued"


def test_a_filtered_replay_of_a_turn_returns_it(runner_world):
    api, alice, project = runner_world
    runner = _busy_runner(api, alice, project)
    turn = _turn(api, alice, project)
    rid = "claim-request-t"
    first = runner.claim(request_id=rid, kinds=TURN).json()["job"]
    assert first["job_id"] == turn["id"]
    again = runner.claim(request_id=rid, kinds=TURN).json()["job"]
    assert (again["job_id"], again["attempt_id"]) == (turn["id"], first["attempt_id"])


@pytest.mark.parametrize("min_protocol", [AUTHORING, None])
def test_a_downgraded_replay_never_returns_a_turn(runner_world, min_protocol):
    """A turn's request id replayed by an unfiltered claim negotiated below
    AUTHORING is refused, whether or not the packet names `min_protocol`."""
    api, alice, project = runner_world
    runner = _busy_runner(api, alice, project)
    turn = _noop(alice, project)
    packet = {} if min_protocol is None else {"min_protocol": min_protocol}
    _as(api, turn["id"], "authoring_turn", **packet)
    rid = "claim-request-d"
    first = runner.claim(request_id=rid, kinds=TURN).json()["job"]
    assert first["job_id"] == turn["id"]

    r = runner.claim(request_id=rid, protocol_max=AUTHORING - 1)
    assert r.status_code == 422, r.text
    assert _job_state(alice, turn["id"]) == "leased"
    # The compatible replay still answers with the same lease.
    again = runner.claim(request_id=rid, kinds=TURN).json()["job"]
    assert again["attempt_id"] == first["attempt_id"]


@pytest.mark.parametrize(
    "kinds",
    [
        ["implement"],
        [],
        ["authoring_turn", "implement"],
        ["setup_turn", "implement"],
        ["setup_turn", "setup_turn"],
        ["noop"],
    ],
)
def test_any_other_filter_is_refused(runner_world, kinds):
    api, alice, project = runner_world
    _info, runner = _enrolled(api, alice, "mini", READY)
    _noop(alice, project)
    assert runner.claim(kinds=kinds).status_code == 422
    assert runner.claim().json()["job"] is not None  # nothing was leased


def test_the_filter_needs_a_claim_negotiated_at_authoring(runner_world):
    api, alice, project = runner_world
    old = AUTHORING - 1
    _info, runner = _enrolled(api, alice, "old", READY, protocol_max=old)
    _turn(api, alice, project)
    r = runner.claim(protocol_max=old, kinds=TURN)
    assert r.status_code == 422, r.text


def test_a_runner_below_authoring_never_receives_a_turn(runner_world):
    api, alice, project = runner_world
    old = AUTHORING - 1
    _info, runner = _enrolled(api, alice, "old", READY, protocol_max=old)
    turn = _turn(api, alice, project)
    assert runner.claim(protocol_max=old).json()["job"] is None
    assert _job_state(alice, turn["id"]) == "queued"
    _info, new = _enrolled(api, alice, "new", READY)
    claimed = new.claim(kinds=TURN).json()["job"]
    assert claimed["job_id"] == turn["id"] and claimed["protocol"] == PROTOCOL_MAX


def test_the_kind_alone_keeps_a_turn_from_an_older_runner(runner_world):
    """A turn built without `packet.min_protocol` still waits for AUTHORING."""
    api, alice, project = runner_world
    old = AUTHORING - 1
    _info, runner = _enrolled(api, alice, "old", READY, protocol_max=old)
    bare = _noop(alice, project)
    _as(api, bare["id"], "authoring_turn")
    assert runner.claim(protocol_max=old).json()["job"] is None
    assert _job_state(alice, bare["id"]) == "queued"


def test_the_store_refuses_any_other_filter(runner_world, db):
    from atc.store.leases import LeaseStore

    _api, alice, _project = runner_world
    with pytest.raises(ValueError):
        LeaseStore(db, alice.workspace_id).claim_next(
            "r",
            lease_seconds=60,
            repo_ids=[],
            runtimes=[],
            online_window=60,
            max_concurrent_jobs=1,
            protocol=PROTOCOL_MAX,
            runner_tag=None,
            plane_tag="atc/test",
            request_id=None,
            kinds=["implement"],
        )


def test_chat_outranks_an_older_p0_job_on_the_regular_claim_path(runner_world):
    api, alice, project = runner_world
    _info, runner = _enrolled(api, alice, "priority", READY)
    regular = _noop(alice, project)
    api.db.execute("UPDATE jobs SET priority = 'P0' WHERE id = %s", (regular["id"],))
    chat = _turn(api, alice, project)
    assert runner.claim().json()["job"]["job_id"] == chat["id"]
    assert runner.claim().json()["job"]["job_id"] == regular["id"]
