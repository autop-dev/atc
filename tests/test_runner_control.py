"""Runner control contract at protocol 20 (control spec 028 US1, S1.1 to S1.10).

A control request is recorded through the store (the console routes are US4);
the runner learns of it on its claim, and the helper polls and reports on
`/api/runner/v1/control` under the runner credential.
"""

from __future__ import annotations

import concurrent.futures
import threading
import time

import pytest

from atc.api import runner_v1
from atc.db import Rejected
from atc.store import runner_control
from tests.conftest import requires_db
from tests.runnerworld import (
    BOB_REPO,
    BOBCO,
    _enrolled,
    _job_state,
    _noop,
    _tenant,
)

pytestmark = requires_db

UPGRADE = {"action": "upgrade", "mode": "safe", "target": "0.2.3"}
REPOS = ["acme/api", "acme/control"]  # nothing to prepare on re-registration


@pytest.fixture(autouse=True)
def fast_poll(monkeypatch):
    monkeypatch.setattr(runner_v1, "CLAIM_POLL_SECONDS", 0.05)


def _request(api, who, runner_id, **over):
    kw = {**UPGRADE, "from_version": "0.2.2"} | over
    with api.db.transaction() as conn:
        return runner_control.request(conn, who.workspace_id, runner_id, **kw)


def _row(api, runner_id):
    with api.db.transaction() as conn:
        return conn.execute(
            "SELECT execution, helper, control, last_seen_at FROM runners "
            "WHERE id = %s",
            (runner_id,),
        ).fetchone()


def _age(api, runner_id, minutes=10):
    api.db.execute(
        "UPDATE runners SET last_seen_at = CURRENT_TIMESTAMP - make_interval("
        "mins => %s) WHERE id = %s",
        (minutes, runner_id),
    )


def _audits(api, who):
    with api.db.transaction() as conn:
        rows = conn.execute(
            "SELECT detail FROM audit_log WHERE workspace_id = %s "
            "AND action = 'runner_control' ORDER BY id",
            (who.workspace_id,),
        ).fetchall()
    return [r["detail"] for r in rows]


def _set_state(api, runner_id, state):
    api.db.execute(
        "UPDATE runners SET control = jsonb_set(control, '{state}', to_jsonb(%s::text))"
        " WHERE id = %s",
        (state, runner_id),
    )


def _offer(runner):
    """The claim that hands the worker its request (and marks it offered)."""
    pending = runner.claim(build_tag="autop-runner/0.2.2").json()
    assert pending["control_requested"] is not None
    return pending


def _control(runner, state, **detail):
    r = runner.post("/control", {"state": state, **detail})
    assert r.status_code == 200, r.text
    return r.json()


# ── S1.1 register facts ──────────────────────────────────────────────────────


def test_register_stores_execution_and_helper_at_20_and_not_below(runner_world):
    api, alice, _project = runner_world
    facts = {"execution": "container", "helper": True}
    new, runner = _enrolled(api, alice, "new")
    assert runner.register(repos_ready=REPOS, **facts).status_code == 200
    row = _row(api, new["id"])
    assert (row["execution"], row["helper"], row["control"]) == (
        "container",
        True,
        None,
    )
    old, older = _enrolled(api, alice, "old", protocol_max=19)
    r = older.register(protocol_max=19, repos_ready=REPOS, **facts)
    assert r.status_code == 200
    row = _row(api, old["id"])
    assert (row["execution"], row["helper"]) == (None, False)
    assert runner.register(execution="vm").status_code == 422


# ── S1.2 / S1.3 claim hand-off and completion ───────────────────────────────


def test_claim_hands_a_pending_upgrade_to_a_runner_below_the_target_and_any_restart(
    runner_world,
):
    api, alice, project = runner_world
    info, runner = _enrolled(api, alice, "old")
    _info2, other = _enrolled(api, alice, "other")
    job = _noop(alice, project)
    asked = _request(api, alice, info["id"])
    _age(api, info["id"])
    before = _row(api, info["id"])["last_seen_at"]
    r = runner.claim(build_tag="autop-runner/0.2.2", wait_seconds=1)
    assert r.json() == {
        "job": None,
        "drain_requested": False,
        "control_requested": {
            "action": "upgrade",
            "mode": "safe",
            "version": "0.2.3",
            "requested_at": asked["requested_at"],
        },
    }
    assert _row(api, info["id"])["last_seen_at"] > before
    assert _job_state(alice, job["id"]) == "queued"
    with api.db.transaction() as conn:
        held = conn.execute(
            "SELECT 1 FROM leases WHERE workspace_id = %s", (alice.workspace_id,)
        ).fetchone()
    assert held is None
    assert other.claim().json()["job"]["job_id"] == job["id"]
    for mode in ("safe", "force"):
        api.db.execute("UPDATE runners SET control = NULL WHERE id = %s", (info["id"],))
        asked = _request(
            api, alice, info["id"], action="restart", mode=mode, target=None
        )
        r = runner.claim(build_tag="autop-runner/9.9.9").json()
        assert r["control_requested"] == {
            "action": "restart",
            "mode": mode,
            "version": None,
            "requested_at": asked["requested_at"],
        }


def test_a_runner_at_or_above_the_target_is_offered_jobs_and_registration_completes_both_actions(
    runner_world,
):
    api, alice, project = runner_world
    info, runner = _enrolled(api, alice, "mini")
    _request(api, alice, info["id"])
    job = _noop(alice, project)
    r = runner.claim(build_tag="autop-runner/0.2.3").json()
    assert r["control_requested"] is None and r["job"]["job_id"] == job["id"]
    # An unparsable claim tag is never offered a request.
    assert (
        runner.claim(build_tag="autop-runner/dev").json()["control_requested"] is None
    )
    # Registering below the target keeps the request; at the target completes it.
    runner.register(repos_ready=REPOS, build_tag="autop-runner/0.2.2")
    assert _row(api, info["id"])["control"]["state"] == "requested"
    runner.register(repos_ready=REPOS, build_tag="autop-runner/0.2.3")
    record = _row(api, info["id"])["control"]
    assert (record["state"], record["reason"], record["to_version"]) == (
        "succeeded",
        "registered 0.2.3",
        "0.2.3",
    )
    # A restart completes on the registration after the helper started it.
    api.db.execute("UPDATE runners SET control = NULL WHERE id = %s", (info["id"],))
    _request(api, alice, info["id"], action="restart", target=None)
    runner.register(repos_ready=REPOS)
    assert _row(api, info["id"])["control"]["state"] == "requested"
    _set_state(api, info["id"], "running")
    runner.register(repos_ready=REPOS)
    record = _row(api, info["id"])["control"]
    assert (record["state"], record["reason"]) == (
        "succeeded",
        "registered after restart",
    )
    assert [a["state"] for a in _audits(api, alice)] == [
        "requested",
        "succeeded",
        "requested",
        "succeeded",
    ]
    with api.db.transaction() as conn, pytest.raises(Rejected):
        runner_control.request(
            conn,
            alice.workspace_id,
            info["id"],
            action="upgrade",
            mode="sometime",
            target="1",
            from_version=None,
        )
    with api.db.transaction() as conn, pytest.raises(Rejected):
        runner_control.request(
            conn,
            alice.workspace_id,
            info["id"],
            action="upgrade",
            mode="safe",
            target="latest",
            from_version=None,
        )


# ── S1.4 / S1.5 reports ──────────────────────────────────────────────────────


def test_waiting_report_moves_requested_touches_and_is_idempotent(runner_world):
    api, alice, _project = runner_world
    info, runner = _enrolled(api, alice)
    at = _request(api, alice, info["id"])["requested_at"]
    # Unnamed (protocol 20), before the claim handed it out: not about it.
    assert _control(runner, "waiting") == {"state": None}
    assert _row(api, info["id"])["control"]["state"] == "requested"
    _offer(runner)
    _age(api, info["id"])
    before = _row(api, info["id"])
    reply = _control(runner, "waiting")
    assert reply == {"state": "waiting", **UPGRADE, "requested_at": at}
    after = _row(api, info["id"])
    assert after["last_seen_at"] > before["last_seen_at"]
    assert after["control"]["updated_at"] >= before["control"]["updated_at"]
    assert len(_audits(api, alice)) == 2
    _age(api, info["id"])
    assert _control(runner, "waiting") == {
        "state": "waiting",
        **UPGRADE,
        "requested_at": at,
    }
    assert _row(api, info["id"])["last_seen_at"] > before["last_seen_at"]
    assert _row(api, info["id"])["control"] == after["control"]
    for state in ("running", "succeeded"):
        _set_state(api, info["id"], state)
        assert _control(runner, "waiting")["state"] == state
    assert len(_audits(api, alice)) == 2


def test_helper_reports_drive_running_and_terminal_states(runner_world):
    api, alice, _project = runner_world
    info, runner = _enrolled(api, alice)
    _age(api, info["id"])
    seen = _row(api, info["id"])
    for state in ("waiting", "started", "succeeded", "failed"):
        reply = _control(runner, state, reason="x", requested_at="x")
        assert reply == {"state": None}
    assert _row(api, info["id"]) == seen  # no record, no touch
    assert _audits(api, alice) == []
    at = _request(api, alice, info["id"])["requested_at"]
    assert _control(runner, "started") == {"state": None}  # never handed out
    assert runner.get("/control").json()["requested_at"] == at
    reply = _control(runner, "started", from_version="0.2.2", to_version="0.2.3")
    assert reply == {"state": "running", **UPGRADE, "requested_at": at}
    done = _control(runner, "succeeded", to_version="0.2.3", requested_at=at)
    assert done["state"] == "succeeded"
    assert _control(runner, "started")["state"] == "succeeded"
    secret = "ghp_" + "a" * 36
    # A token across the 500-character cut is redacted before it is cut.
    _control(runner, "failed", reason="y" * 484 + " " + secret, requested_at=at)
    stored = _row(api, info["id"])["control"]["reason"]
    assert "a" * 11 not in stored and len(stored) <= 500
    reply = _control(
        runner, "failed", reason=f"boom {secret} " + "x" * 1500, requested_at=at
    )
    assert reply["state"] == "failed"
    record = _row(api, info["id"])["control"]
    assert secret not in record["reason"] and len(record["reason"]) <= 500
    assert record["reason"].startswith("boom ")
    assert (record["from_version"], record["to_version"]) == ("0.2.2", "0.2.3")
    reply = _control(runner, "succeeded", to_version=secret, requested_at=at)
    assert reply["state"] == "succeeded"
    assert secret not in str(_row(api, info["id"])["control"])
    _set_state(api, info["id"], "cancelled")
    for state in ("waiting", "started", "succeeded", "failed"):
        assert _control(runner, state, requested_at=at)["state"] == "cancelled"
    assert runner.post("/control", {"state": "cancelled"}).status_code == 422
    too_long = {"state": "failed", "reason": "x" * 2001, "requested_at": at}
    assert runner.post("/control", too_long).status_code == 422
    # A protocol-20 outcome names no request: accepted, about the polled one.
    for state in ("succeeded", "failed"):
        assert _control(runner, state)["state"] == "cancelled"


def test_a_replaced_requests_late_outcome_never_completes_its_successor(
    runner_world,
):
    """Restart A times out and restart B replaces it; A's helper reporting
    late, naming A or nothing, cannot move B, while B's own reports apply."""
    api, alice, _project = runner_world
    info, runner = _enrolled(api, alice)
    restart = {"action": "restart", "mode": "force", "target": None}
    first = _request(api, alice, info["id"], **restart)["requested_at"]
    runner.get("/control")
    assert _control(runner, "started")["state"] == "running"
    _set_state(api, info["id"], "failed")  # the timer gave up on A
    second = _request(api, alice, info["id"], **restart)["requested_at"]
    assert second != first
    audits = len(_audits(api, alice))
    for state in ("waiting", "started", "succeeded", "failed"):
        reply = _control(runner, state, reason="A's outcome", requested_at=first)
        assert reply == {"state": None}
        assert _control(runner, state, reason="A's outcome") == {"state": None}
    record = _row(api, info["id"])["control"]
    assert (record["state"], record["reason"]) == ("requested", None)
    assert len(_audits(api, alice)) == audits
    assert _control(runner, "started", requested_at=second)["state"] == "running"
    done = _control(runner, "succeeded", requested_at=second)
    assert (done["state"], done["requested_at"]) == ("succeeded", second)


def test_a_cancelled_requests_late_reports_never_advance_its_successor(
    runner_world,
):
    """FR-018: safe restart A reaches its worker and helper and is cancelled;
    B replaces it. A's delayed unnamed `waiting` and `started` leave B
    `requested`, so B can still be cancelled; once B is handed out, its own
    unnamed reports drive it: the worker's after the claim's offer, the
    helper's after a poll that follows it."""
    api, alice, _project = runner_world
    info, runner = _enrolled(api, alice)
    url = alice.ws(f"/runners/{info['id']}/control")
    restart = {"action": "restart", "mode": "safe", "target": None}
    _request(api, alice, info["id"], **restart)
    _offer(runner)
    runner.get("/control")
    assert alice.delete(url).json()["control"]["state"] == "cancelled"
    assert alice.delete(url).json()["control"] is None
    second = _request(api, alice, info["id"], **restart)["requested_at"]
    audits = len(_audits(api, alice))
    for state in ("waiting", "started"):
        assert _control(runner, state) == {"state": None}
    assert _row(api, info["id"])["control"]["state"] == "requested"
    assert len(_audits(api, alice)) == audits
    r = alice.delete(url)
    assert r.status_code == 200 and r.json()["control"]["state"] == "cancelled"
    assert alice.delete(url).json()["control"] is None
    # A successor's own unnamed reports, once handed out, apply.
    third = _request(api, alice, info["id"], **restart)["requested_at"]
    # Polled by the helper, not yet offered: a `waiting` is still A's
    # worker's, a `started` its helper's.
    assert runner.get("/control").json()["requested_at"] == third
    assert _control(runner, "waiting") == {"state": None}
    assert _control(runner, "started") == {"state": None}
    assert _row(api, info["id"])["control"]["state"] == "requested"
    assert _offer(runner)["control_requested"]["requested_at"] == third != second
    runner.get("/control")  # offered: the worker leaves no marker of A now
    assert _control(runner, "waiting")["state"] == "waiting"
    assert _control(runner, "started")["state"] == "running"
    assert _control(runner, "succeeded")["state"] == "succeeded"


def test_a_successors_poll_never_binds_a_cancelled_drains_late_marker(
    runner_world,
):
    """FR-018 at the execution boundary: safe restart A is offered and
    cancelled while its worker drains; safe restart B replaces it and the
    helper polls B before B is actionable. The worker then leaves A's marker:
    the helper's unnamed `started` on it and the worker's `waiting` leave B
    `requested` and cancellable. A successor offered to the worker is B's
    again: after a poll that follows the offer, its own reports drive it."""
    api, alice, _project = runner_world
    info, runner = _enrolled(api, alice)
    url = alice.ws(f"/runners/{info['id']}/control")
    restart = {"action": "restart", "mode": "safe", "target": None}
    _request(api, alice, info["id"], **restart)
    _offer(runner)  # the worker drains toward A
    assert alice.delete(url).json()["control"]["state"] == "cancelled"
    second = _request(api, alice, info["id"], **restart)["requested_at"]
    reply = runner.get("/control").json()
    assert (reply["requested_at"], reply["actionable"]) == (second, False)
    audits = len(_audits(api, alice))
    # A's marker, written after that poll: the helper's `started`, then the
    # worker's `waiting`.
    assert _control(runner, "started") == {"state": None}
    assert _control(runner, "waiting") == {"state": None}
    record = _row(api, info["id"])["control"]
    assert (record["state"], record["requested_at"]) == ("requested", second)
    assert len(_audits(api, alice)) == audits
    r = alice.delete(url)
    assert r.status_code == 200 and r.json()["control"]["state"] == "cancelled"

    third = _request(api, alice, info["id"], **restart)["requested_at"]
    assert _offer(runner)["control_requested"]["requested_at"] == third
    assert _control(runner, "waiting")["state"] == "waiting"
    # A `started` before the helper polls may be of a marker read earlier.
    assert _control(runner, "started") == {"state": None}
    reply = runner.get("/control").json()
    assert (reply["requested_at"], reply["actionable"]) == (third, True)
    assert _control(runner, "started")["state"] == "running"
    assert _control(runner, "succeeded")["state"] == "succeeded"
    assert [a["state"] for a in _audits(api, alice)] == [
        "requested",
        "cancelled",
        "requested",
        "cancelled",
        "requested",
        "waiting",
        "running",
        "succeeded",
    ]


@pytest.mark.parametrize("marked", ["before", "after"])
def test_overlapping_claims_never_bind_a_cancelled_offer_to_its_successor(
    runner_world, monkeypatch, marked
):
    """FR-018 under overlapping slot claims: claim X hands out safe restart A;
    A is cancelled, B replaces it and claim Y hands out B, with X marking its
    offer before A's cancellation or after Y's. X's reply carries A, so the
    worker's unnamed `waiting` and the helper's `started` from A's marker are
    A's: they leave B `requested`, and the `waiting` ends the wait. A claim
    after that hands B out again, and B's own reports drive it."""
    api, alice, _project = runner_world
    info, runner = _enrolled(api, alice)
    url = alice.ws(f"/runners/{info['id']}/control")
    restart = {"action": "restart", "mode": "safe", "target": None}
    first = _request(api, alice, info["id"], **restart)["requested_at"]
    reached, release = threading.Event(), threading.Event()
    offered = runner_v1._offered

    def held(db, workspace_id, runner_id, pending):
        if marked == "after" and pending["requested_at"] == first:
            reached.set()  # X has read A and not yet marked it
            assert release.wait(10)
        offered(db, workspace_id, runner_id, pending)

    monkeypatch.setattr(runner_v1, "_offered", held)
    with concurrent.futures.ThreadPoolExecutor(1) as pool:
        x = pool.submit(runner.claim, build_tag="autop-runner/0.2.2")
        if marked == "after":
            assert reached.wait(10)
        else:
            x.result(timeout=10)
        assert alice.delete(url).json()["control"]["state"] == "cancelled"
        second = _request(api, alice, info["id"], **restart)["requested_at"]
        assert _offer(runner)["control_requested"]["requested_at"] == second
        release.set()
        assert x.result(timeout=10).json()["control_requested"]["requested_at"] == (
            first
        )
    audits = len(_audits(api, alice))
    # The worker holds A: its helper's `started`, then its `waiting`.
    assert _control(runner, "started") == {"state": None}
    assert _control(runner, "waiting") == {"state": None}
    record = _row(api, info["id"])["control"]
    assert (record["state"], record["requested_at"]) == ("requested", second)
    assert len(_audits(api, alice)) == audits

    assert _offer(runner)["control_requested"]["requested_at"] == second
    assert _control(runner, "waiting")["state"] == "waiting"
    reply = runner.get("/control").json()
    assert (reply["requested_at"], reply["actionable"]) == (second, True)
    assert _control(runner, "started")["state"] == "running"
    assert _control(runner, "succeeded")["state"] == "succeeded"
    assert [a["state"] for a in _audits(api, alice)][audits:] == [
        "waiting",
        "running",
        "succeeded",
    ]


def test_a_poll_racing_a_cancelled_claim_preserves_the_successors_fences(
    runner_world, monkeypatch
):
    """FR-018: GET reads offered B while a delayed claim delivers cancelled A.
    The poll must finish its marks before that delivery sets the fences, so
    A's unnamed reports leave B requested and cancellable.
    """
    api, alice, _project = runner_world
    info, runner = _enrolled(api, alice)
    url = alice.ws(f"/runners/{info['id']}/control")
    restart = {"action": "restart", "mode": "safe", "target": None}
    first = _request(api, alice, info["id"], **restart)["requested_at"]
    claim_read, release_claim = threading.Event(), threading.Event()
    poll_read, release_poll = threading.Event(), threading.Event()
    offered, polled = runner_v1._offered, runner_control.polled
    poll_pid = None

    def held_offer(db, workspace_id, runner_id, pending):
        if pending["requested_at"] == first:
            claim_read.set()
            assert release_claim.wait(10)
        offered(db, workspace_id, runner_id, pending)

    def held_poll(conn, workspace_id, runner_id, record, ready):
        nonlocal poll_pid
        poll_pid = conn.info.backend_pid
        poll_read.set()
        assert release_poll.wait(10)
        polled(conn, workspace_id, runner_id, record, ready)

    monkeypatch.setattr(runner_v1, "_offered", held_offer)
    monkeypatch.setattr(runner_control, "polled", held_poll)
    with concurrent.futures.ThreadPoolExecutor(2) as pool:
        claim = pool.submit(runner.claim, build_tag="autop-runner/0.2.2")
        try:
            assert claim_read.wait(10)
            assert alice.delete(url).json()["control"]["state"] == "cancelled"
            second = _request(api, alice, info["id"], **restart)["requested_at"]
            assert _offer(runner)["control_requested"]["requested_at"] == second
            poll = pool.submit(runner.get, "/control")
            assert poll_read.wait(10)
            release_claim.set()
            # Wait for delivery to block on the poll's lock, or finish (the
            # bug). In the latter case the poll overwrites its new fences.
            deadline = time.monotonic() + 10
            while not claim.done():
                with api.db.transaction() as conn:
                    blocked = conn.execute(
                        "SELECT 1 FROM pg_stat_activity "
                        "WHERE datname = current_database() "
                        "AND %s = ANY(pg_blocking_pids(pid))",
                        (poll_pid,),
                    ).fetchone()
                if blocked:
                    break
                assert time.monotonic() < deadline, "claim never reached delivery"
                time.sleep(0.02)
            release_poll.set()
            reply = poll.result(timeout=10)
            assert reply.status_code == 200
            assert (reply.json()["requested_at"], reply.json()["actionable"]) == (
                second,
                False,
            )
            assert (
                claim.result(timeout=10).json()["control_requested"]["requested_at"]
                == first
            )
        finally:
            release_claim.set()
            release_poll.set()
    audits = len(_audits(api, alice))
    assert _control(runner, "started") == {"state": None}
    assert _control(runner, "waiting") == {"state": None}
    record = _row(api, info["id"])["control"]
    assert (record["state"], record["requested_at"]) == ("requested", second)
    assert len(_audits(api, alice)) == audits
    reply = alice.delete(url)
    assert reply.status_code == 200
    assert reply.json()["control"]["state"] == "cancelled"


def test_a_helper_reports_from_the_marker_without_polling(runner_world):
    """Protocol 20: the helper may learn of a request from the worker's marker
    alone, so once the claim handed it out, the helper's unnamed `started` and
    outcome drive it without a `GET /control`."""
    api, alice, _project = runner_world
    info, runner = _enrolled(api, alice)
    restart = {"action": "restart", "mode": "safe", "target": None}
    at = _request(api, alice, info["id"], **restart)["requested_at"]
    _offer(runner)
    assert _control(runner, "waiting")["state"] == "waiting"
    reply = _control(runner, "started")
    assert (reply["state"], reply["requested_at"]) == ("running", at)
    assert _control(runner, "succeeded")["state"] == "succeeded"
    assert [a["state"] for a in _audits(api, alice)] == [
        "requested",
        "waiting",
        "running",
        "succeeded",
    ]


def test_a_predecessors_late_reports_never_advance_a_delivered_successor(
    runner_world,
):
    """FR-018 after delivery: upgrade A completes on registration before its
    helper reports; restart B replaces it and is offered and waiting. A's late
    unnamed `started` and `succeeded` leave B waiting; after A's outcome, B's
    own reports from the marker drive it. A request dismissed before its
    helper's last word still fences its successor until the helper polls."""
    api, alice, _project = runner_world
    info, runner = _enrolled(api, alice)
    url = alice.ws(f"/runners/{info['id']}/control")
    _request(api, alice, info["id"])
    _offer(runner)
    _control(runner, "waiting")
    assert _control(runner, "started")["state"] == "running"
    runner.register(repos_ready=REPOS, build_tag="autop-runner/0.2.3")
    assert _row(api, info["id"])["control"]["state"] == "succeeded"
    restart = {"action": "restart", "mode": "safe", "target": None}
    second = _request(api, alice, info["id"], **restart)["requested_at"]
    assert _offer(runner)["control_requested"]["requested_at"] == second
    assert _control(runner, "waiting")["state"] == "waiting"
    audits = len(_audits(api, alice))
    for state in ("started", "succeeded"):
        assert _control(runner, state, to_version="0.2.3") == {"state": None}
    record = _row(api, info["id"])["control"]
    assert (record["state"], record["requested_at"]) == ("waiting", second)
    assert record["to_version"] is None
    assert len(_audits(api, alice)) == audits
    assert _control(runner, "started")["state"] == "running"
    runner.register(repos_ready=REPOS)
    assert _row(api, info["id"])["control"]["state"] == "succeeded"

    # B is dismissed before its helper reports: the console shows no request.
    r = alice.delete(url)
    assert r.status_code == 200 and r.json()["control"] is None
    assert alice.get(alice.ws(f"/runners/{info['id']}")).json()["control"] is None
    assert alice.delete(url).json()["control"] is None  # nothing more to clear
    third = _request(api, alice, info["id"], **restart)["requested_at"]
    _offer(runner)
    assert _control(runner, "waiting")["state"] == "waiting"
    assert _control(runner, "started") == {"state": None}  # B's, late
    record = _row(api, info["id"])["control"]
    assert (record["state"], record["requested_at"]) == ("waiting", third)
    # The helper's poll shows it C: what it reports next is C's.
    assert runner.get("/control").json()["requested_at"] == third
    assert _control(runner, "started")["state"] == "running"
    assert [a["state"] for a in _audits(api, alice)][-4:] == [
        "cleared",
        "requested",
        "waiting",
        "running",
    ]


def test_a_predecessors_retried_outcome_never_settles_its_successor(runner_world):
    """FR-018: the helper retries an outcome whose answer it lost. Upgrade A
    completes on registration; restart B replaces it and is offered and
    waiting. A's late `succeeded` lifts B's fence and its retry still leaves B
    waiting. The same holds when A's outcome settled A itself and A was
    dismissed. B's own reports, even one identical to A's, then drive B."""
    api, alice, _project = runner_world
    info, runner = _enrolled(api, alice)
    url = alice.ws(f"/runners/{info['id']}/control")
    restart = {"action": "restart", "mode": "safe", "target": None}
    _request(api, alice, info["id"])
    _offer(runner)
    _control(runner, "waiting")
    assert _control(runner, "started")["state"] == "running"
    runner.register(repos_ready=REPOS, build_tag="autop-runner/0.2.3")
    second = _request(api, alice, info["id"], **restart)["requested_at"]
    assert _offer(runner)["control_requested"]["requested_at"] == second
    assert _control(runner, "waiting")["state"] == "waiting"
    audits = len(_audits(api, alice))
    for _ in range(2):  # A's last word, then its retry
        assert _control(runner, "succeeded", to_version="0.2.3") == {"state": None}
    record = _row(api, info["id"])["control"]
    assert (record["state"], record["requested_at"]) == ("waiting", second)
    assert len(_audits(api, alice)) == audits
    assert _control(runner, "started")["state"] == "running"
    assert _control(runner, "succeeded")["state"] == "succeeded"

    # B's outcome settled B; B is dismissed and C offered: B's retry is B's.
    # B's worker never heard of its end, so its first `waiting` may be B's.
    assert alice.delete(url).json()["control"] is None
    third = _request(api, alice, info["id"], **restart)["requested_at"]
    assert _offer(runner)["control_requested"]["requested_at"] == third
    assert _control(runner, "waiting") == {"state": None}
    assert _offer(runner)["control_requested"]["requested_at"] == third
    assert _control(runner, "waiting")["state"] == "waiting"
    assert _control(runner, "succeeded") == {"state": None}
    record = _row(api, info["id"])["control"]
    assert (record["state"], record["requested_at"]) == ("waiting", third)
    assert _control(runner, "started")["state"] == "running"
    reply = _control(runner, "succeeded")
    assert (reply["state"], reply["requested_at"]) == ("succeeded", third)
    assert [a["state"] for a in _audits(api, alice)][-6:] == [
        "succeeded",
        "cleared",
        "requested",
        "waiting",
        "running",
        "succeeded",
    ]


# ── S1.6 actionable ──────────────────────────────────────────────────────────


def test_get_control_answers_actionable_per_rule_without_touching(runner_world):
    api, alice, project = runner_world
    info, runner = _enrolled(api, alice)

    def read():
        r = runner.get("/control")
        assert r.status_code == 200, r.text
        return r.json()

    assert read() == {
        "state": None,
        "action": None,
        "mode": None,
        "target": None,
        "requested_at": None,
        "actionable": False,
    }
    asked = _request(api, alice, info["id"], mode="force")
    assert read() == {
        **UPGRADE,
        "mode": "force",
        "state": "requested",
        "requested_at": asked["requested_at"],
        "actionable": True,
    }
    api.db.execute("UPDATE runners SET control = NULL WHERE id = %s", (info["id"],))
    _request(api, alice, info["id"])
    assert read()["actionable"] is False  # seen just now
    _age(api, info["id"], minutes=6)
    seen = _row(api, info["id"])["last_seen_at"]
    assert read()["actionable"] is True  # gone, nothing to interrupt
    assert _row(api, info["id"])["last_seen_at"] == seen
    api.db.execute(
        "UPDATE runners SET last_seen_at = NULL WHERE id = %s", (info["id"],)
    )
    assert read()["actionable"] is False  # never seen proves no absence
    _noop(alice, project)
    # The claim sends no build tag: an unparsable version is never offered.
    assert runner.claim().json()["job"] is not None
    _age(api, info["id"], minutes=6)
    assert read()["actionable"] is False  # a lease is held
    _set_state(api, info["id"], "waiting")
    assert read()["actionable"] is True
    _set_state(api, info["id"], "running")
    assert read()["actionable"] is False


# ── S1.7 scope ───────────────────────────────────────────────────────────────


def test_control_route_is_scoped_by_the_credential(runner_world):
    api, alice, _project = runner_world
    info, runner = _enrolled(api, alice)
    _request(api, alice, info["id"])
    bob, _ = _tenant(api, "bob", 43, BOBCO, [BOB_REPO], "PVT_b")
    _binfo, bobs = _enrolled(api, bob, "bobs", repos=("bobco/app",))
    assert bobs.get("/control").json()["state"] is None
    assert _control(bobs, "started")["state"] is None
    assert _row(api, info["id"])["control"]["state"] == "requested"
    assert runner.get("/control").json()["state"] == "requested"
    for token in ("autop_runner_unknown", "autop_enroll_x"):
        assert runner.get("/control", token=token).status_code == 401
    assert alice.delete(alice.ws(f"/runners/{info['id']}")).status_code == 204
    assert runner.get("/control").status_code == 401
    assert runner.post("/control", {"state": "waiting"}).status_code == 401


# ── S1.9 older negotiations ──────────────────────────────────────────────────


def test_runners_below_20_see_no_control_keys(runner_world):
    api, alice, project = runner_world
    info, runner = _enrolled(api, alice, protocol_max=19)
    _request(api, alice, info["id"], action="restart", target=None)
    r = runner.claim(protocol_max=19).json()
    assert r == {"job": None, "drain_requested": False}
    _noop(alice, project)
    r = runner.claim(protocol_max=19).json()
    assert "control_requested" not in r and r["job"] is not None
    assert _row(api, info["id"])["control"]["state"] == "requested"
