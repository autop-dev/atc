"""The console's runner control routes (control spec 028 US4, S4.1 to S4.7).

`POST`/`DELETE /api/v1/workspaces/{ws}/runners/{id}/control` request, cancel
or dismiss a safe or force upgrade or restart; a drain is refused while one is
open; the timer (`runner_control.expire_all`) fails a stuck one.
"""

from __future__ import annotations

import concurrent.futures
import datetime as dt
import time

import pytest
from psycopg.types.json import Jsonb

from atc import scheduler
from atc.api import runner_v1
from atc.db import Rejected
from atc.store import runner_control
from tests.conftest import requires_db
from tests.harness import CONSOLE
from tests.runnerworld import BOB_REPO, BOBCO, _enrolled, _noop, _runner, _tenant

pytestmark = requires_db

REPOS = ["acme/api", "acme/control"]  # nothing to prepare on registration
CAPABLE = {"execution": "container", "helper": True}
RESTART = {"action": "restart", "mode": "safe"}


@pytest.fixture(autouse=True)
def fast_poll(monkeypatch):
    monkeypatch.setattr(runner_v1, "CLAIM_POLL_SECONDS", 0.05)


def _capable(api, who, name, tag="autop-runner/0.2.2", **facts):
    """A registered protocol-20 runner; a container with the helper unless
    `facts` says otherwise."""
    info, runner = _runner(api, who, name)
    body = {"repos_ready": REPOS, "build_tag": tag, **CAPABLE} | facts
    r = runner.register(**body)
    assert r.status_code == 200, r.text
    return info["id"], runner


def _latest(api, version="0.2.3"):
    svc = api.app.state.services
    with svc.database().transaction() as conn:
        svc.releases.store(conn, version)


def _url(who, rid):
    return who.ws(f"/runners/{rid}/control")


def _ask(who, rid, action="restart", mode="safe"):
    return who.post(_url(who, rid), json={"action": action, "mode": mode})


def _record(api, rid):
    with api.db.transaction() as conn:
        row = conn.execute("SELECT control FROM runners WHERE id = %s", (rid,))
        return row.fetchone()["control"]


def _audits(api, who):
    with api.db.transaction() as conn:
        rows = conn.execute(
            "SELECT detail FROM audit_log WHERE workspace_id = %s "
            "AND action = 'runner_control' ORDER BY id",
            (who.workspace_id,),
        ).fetchall()
    return [r["detail"] for r in rows]


def _report(runner, state, **detail):
    r = runner.post("/control", {"state": state, **detail})
    assert r.status_code == 200, r.text
    return r.json()


def _ago(api, rid, minutes, *fields, seen=False):
    """Age the record's plane-written times (and the runner's last contact)."""
    at = dt.datetime.now(dt.UTC) - dt.timedelta(minutes=minutes)
    api.db.execute(
        "UPDATE runners SET control = control || %s WHERE id = %s",
        (Jsonb(dict.fromkeys(fields, at.isoformat())), rid),
    )
    if seen:
        api.db.execute("UPDATE runners SET last_seen_at = %s WHERE id = %s", (at, rid))


def _status(who, rid):
    return who.get(who.ws(f"/runners/{rid}")).json()["status"]


# ── S4.1 the four actions ────────────────────────────────────────────────────


def test_each_action_and_mode_records_and_shows_its_status(runner_world):
    api, alice, _project = runner_world
    _latest(api)
    shown = {}
    for action in ("restart", "upgrade"):
        for mode in ("safe", "force"):
            rid, _ = _capable(api, alice, f"{action}-{mode}")
            r = _ask(alice, rid, action, mode)
            assert r.status_code == 200, r.text
            body = r.json()
            target = "0.2.3" if action == "upgrade" else None
            record = body["control"]
            assert {k: v for k, v in record.items() if not k.endswith("_at")} == {
                "action": action,
                "mode": mode,
                "state": "requested",
                "target": target,
                "from_version": "0.2.2",
                "to_version": None,
                "reason": None,
            }
            assert record["requested_at"] == record["updated_at"]
            assert record == _record(api, rid)
            shown[rid] = body["status"]
            assert body["id"] == rid and body["update_available"] is True
    assert list(shown.values()) == ["restarting"] * 2 + ["upgrading"] * 2
    listed = {r["id"]: r["status"] for r in alice.get(alice.ws("/runners")).json()}
    assert listed == shown
    assert [
        (a["action"], a["mode"], a["state"], a["target"]) for a in _audits(api, alice)
    ] == [
        ("restart", "safe", "requested", None),
        ("restart", "force", "requested", None),
        ("upgrade", "safe", "requested", "0.2.3"),
        ("upgrade", "force", "requested", "0.2.3"),
    ]
    assert [a["runner_id"] for a in _audits(api, alice)] == list(shown)


# ── S4.2 refusals ────────────────────────────────────────────────────────────


def test_requests_are_refused_with_a_named_reason_in_each_case(runner_world):
    api, alice, _project = runner_world
    hint = "update it on the machine with `autop runner setup --upgrade`"
    current, _ = _capable(api, alice, "current", "autop-runner/0.2.3")
    ahead, _ = _capable(api, alice, "ahead", "autop-runner/0.10.0")
    dev, _ = _capable(api, alice, "dev", "autop-runner/test")
    behind, _ = _capable(api, alice, "behind")
    pending, _ = _runner(api, alice, "pending")
    revoked, _ = _capable(api, alice, "revoked")
    assert alice.delete(alice.ws(f"/runners/{revoked}")).status_code == 204
    draining, _ = _capable(api, alice, "draining")
    r = alice.post(alice.ws(f"/runners/{draining}/drain"), json={"drain": True})
    assert r.status_code == 200, r.text
    host, _ = _capable(api, alice, "host", execution="direct-host")
    unreported, _ = _capable(api, alice, "unreported", execution=None)
    helperless, _ = _capable(api, alice, "helperless", helper=False)
    old, older = _runner(api, alice, "old")
    r = older.register(protocol_max=19, repos_ready=REPOS, **CAPABLE)
    assert r.status_code == 200, r.text
    busy, _ = _capable(api, alice, "busy")
    assert _ask(alice, busy, "restart", "force").status_code == 200
    audits = len(_audits(api, alice))

    def refused(rid, reason, action="upgrade", mode="safe"):
        r = _ask(alice, rid, action, mode)
        assert r.status_code == 422, r.text
        assert r.json()["detail"] == reason

    # No cached latest version yet: an upgrade is refused, a restart is not.
    refused(behind, "no published runner version is known yet")
    _latest(api)
    refused(current, "this runner is already at 0.2.3 (latest 0.2.3)")
    refused(ahead, "this runner is already at 0.10.0 (latest 0.2.3)")
    refused(dev, f"this runner's version is unknown; {hint}")
    pending_reason = "the runner is pending; it must have registered and not be revoked"
    refused(pending["id"], pending_reason, "restart")
    refused(revoked, pending_reason.replace("pending", "revoked", 1), "restart")
    refused(draining, "the runner is draining; resume claiming first", "restart")
    refused(host, f"this runner runs on the host; {hint}", "restart", "force")
    refused(unreported, f"this runner runs on the host; {hint}")
    refused(
        helperless,
        "this runner has no host helper; re-run `autop runner setup` on the machine"
        " to install it, or update there with `autop runner setup --upgrade`",
        "restart",
    )
    refused(
        old["id"],
        "this runner speaks protocol 19; update it on the machine once with"
        " `autop runner setup --upgrade`",
        "restart",
    )
    refused(busy, "a request is already in progress (restart, requested)")
    for body, field in (
        ({"action": "downgrade", "mode": "safe"}, "action"),
        ({"action": "upgrade", "mode": "later"}, "mode"),
        ({"action": "upgrade"}, "mode"),
    ):
        r = alice.post(_url(alice, behind), json=body)
        assert r.status_code == 422, r.text
        assert [e["loc"][-1] for e in r.json()["detail"]] == [field]
    for rid in (current, ahead, dev, behind, pending["id"], revoked, draining):
        assert _record(api, rid) is None
    for rid in (host, unreported, helperless, old["id"]):
        assert _record(api, rid) is None
    assert _record(api, busy)["mode"] == "force"
    assert len(_audits(api, alice)) == audits
    # The store names an unknown action or mode itself too.
    for kw, reason in (
        ({"action": "x", "mode": "safe"}, "unknown action x"),
        ({"action": "upgrade", "mode": "y"}, "unknown mode y"),
    ):
        with pytest.raises(Rejected, match=reason):
            runner_control.validate_request(object(), latest="1", status="online", **kw)
    assert _ask(alice, behind, "upgrade", "safe").json()["control"]["target"] == (
        "0.2.3"
    )


# ── S4.3 guards ──────────────────────────────────────────────────────────────


def test_control_routes_keep_the_console_guards(runner_world):
    api, alice, _project = runner_world
    rid, _ = _capable(api, alice, "mini")
    url = _url(alice, rid)
    for headers in ({}, {"Origin": CONSOLE}):
        r = alice.client.post(url, json=RESTART, headers=headers)
        assert r.status_code == 403
        assert alice.client.request("DELETE", url, headers=headers).status_code == 403
    bad = {"Origin": "https://evil.example", "X-CSRF-Token": alice.csrf}
    assert alice.client.post(url, json=RESTART, headers=bad).status_code == 403
    bob, _ = _tenant(api, "bob", 43, BOBCO, [BOB_REPO], "PVT_b")
    assert _ask(bob, rid).status_code == 404
    assert bob.delete(_url(bob, rid)).status_code == 404
    assert _ask(alice, "not-a-uuid").status_code == 404
    assert alice.delete(_url(alice, "not-a-uuid")).status_code == 404
    assert _record(api, rid) is None and _audits(api, alice) == []
    # bob cannot cancel alice's request either.
    assert _ask(alice, rid).status_code == 200
    assert bob.delete(_url(bob, rid)).status_code == 404
    assert _record(api, rid)["state"] == "requested"
    assert len(_audits(api, alice)) == 1


# ── S4.4 cancel and dismiss ──────────────────────────────────────────────────


def test_delete_cancels_clears_or_refuses_by_state(runner_world):
    api, alice, project = runner_world
    rid, runner = _capable(api, alice, "mini")
    tag = {"build_tag": "autop-runner/0.2.2"}

    # No record: nothing to do, nothing audited.
    r = alice.delete(_url(alice, rid))
    assert r.status_code == 200 and r.json()["control"] is None
    assert _audits(api, alice) == []

    # requested → cancelled: kept with its time; the claim no longer carries it.
    assert _ask(alice, rid).status_code == 200
    assert runner.claim(**tag).json()["control_requested"] is not None
    asked = _record(api, rid)
    r = alice.delete(_url(alice, rid))
    assert r.status_code == 200, r.text
    record = r.json()["control"]
    assert record["state"] == "cancelled" and r.json()["status"] == "online"
    assert record["requested_at"] == asked["requested_at"]
    assert record["updated_at"] >= asked["updated_at"]
    job = _noop(alice, project)
    claimed = runner.claim(**tag).json()
    assert claimed["control_requested"] is None
    assert claimed["job"]["job_id"] == job["id"]
    assert runner.lease(claimed["job"], "complete").status_code == 200
    assert _report(runner, "waiting")["state"] == "cancelled"

    # A cancelled record is terminal: DELETE dismisses it.
    r = alice.delete(_url(alice, rid))
    assert r.status_code == 200 and r.json()["control"] is None
    # It was offered, so its helper may still report: only that fence stays.
    assert _record(api, rid) == {"helper_stale": True}

    # waiting → cancelled: the next waiting report and claim do not carry it.
    assert _ask(alice, rid, "restart", "force").status_code == 200
    assert runner.claim(**tag).json()["control_requested"] is not None
    assert _report(runner, "waiting")["state"] == "waiting"
    assert alice.delete(_url(alice, rid)).json()["control"]["state"] == "cancelled"
    assert _report(runner, "waiting")["state"] == "cancelled"
    assert runner.claim(**tag).json()["control_requested"] is None

    # running → refused, unchanged.
    assert alice.delete(_url(alice, rid)).json()["control"] is None
    assert _ask(alice, rid, "restart", "force").status_code == 200
    runner.get("/control")  # an actionable poll lifts the dismissed one's fence
    assert _report(runner, "started")["state"] == "running"
    r = alice.delete(_url(alice, rid))
    assert r.status_code == 422
    assert r.json()["detail"] == (
        "the host helper is running the request; it finishes or rolls back"
    )
    assert _record(api, rid)["state"] == "running"

    # Any other terminal state is dismissed too.
    at = _record(api, rid)["requested_at"]
    assert _report(runner, "failed", requested_at=at)["state"] == "failed"
    assert alice.delete(_url(alice, rid)).json()["control"] is None
    assert [a["state"] for a in _audits(api, alice)] == [
        "requested",
        "cancelled",
        "cleared",
        "requested",
        "waiting",
        "cancelled",
        "cleared",
        "requested",
        "running",
        "failed",
        "cleared",
    ]


# ── S4.5 drain refusal ───────────────────────────────────────────────────────


def test_drain_is_refused_while_a_request_is_open(runner_world):
    api, alice, _project = runner_world
    rid, runner = _capable(api, alice, "mini")
    drain = alice.ws(f"/runners/{rid}/drain")
    assert _ask(alice, rid).status_code == 200
    for state in ("requested", "waiting", "running"):
        if state == "waiting":
            assert runner.claim().json()["control_requested"] is not None
            _report(runner, "waiting")
        elif state == "running":  # the helper starts from the worker's marker
            _report(runner, "started")
        assert _record(api, rid)["state"] == state
        r = alice.post(drain, json={"drain": True})
        assert r.status_code == 422, r.text
        assert r.json()["detail"] == "a request is in progress; cancel it first"
        assert alice.get(alice.ws(f"/runners/{rid}")).json()["drain_requested"] is False
        # Un-draining is never refused.
        r = alice.post(drain, json={"drain": False})
        assert r.status_code == 200 and r.json()["drain_requested"] is False
    _report(runner, "succeeded", requested_at=_record(api, rid)["requested_at"])
    r = alice.post(drain, json={"drain": True})
    assert r.status_code == 200 and r.json()["status"] == "draining"
    bob, _ = _tenant(api, "bob", 43, BOBCO, [BOB_REPO], "PVT_b")
    assert bob.post(bob.ws(f"/runners/{rid}/drain"), json={}).status_code == 404


def _await_lock_waiters(api, n: int) -> None:
    """Until `n` sessions of this database wait on a lock."""
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        with api.db.transaction() as conn:
            waiting = conn.execute(
                "SELECT count(*) AS n FROM pg_stat_activity "
                "WHERE datname = current_database() AND wait_event_type = 'Lock'"
            ).fetchone()["n"]
        if waiting >= n:
            return
        time.sleep(0.02)
    raise AssertionError(f"{n} transactions never queued on a lock")


@pytest.mark.parametrize("first", ["request", "drain"])
def test_a_request_racing_a_drain_admits_exactly_one(runner_world, first):
    """S4.5 under concurrency: both queue on the runner's row lock; the first
    in line wins and the other is refused with 422, leaving no trace."""
    api, alice, _project = runner_world
    rid, _ = _capable(api, alice, "mini")
    audits = len(_audits(api, alice))
    steps = {
        "request": lambda: _ask(alice, rid),
        "drain": lambda: alice.post(
            alice.ws(f"/runners/{rid}/drain"), json={"drain": True}
        ),
    }
    order = [first, "drain" if first == "request" else "request"]
    with concurrent.futures.ThreadPoolExecutor(2) as pool:
        with api.db.transaction() as conn:
            conn.execute("SELECT 1 FROM runners WHERE id = %s FOR UPDATE", (rid,))
            # Postgres grants a row lock's waiters first come, first served.
            futures = {}
            for n, name in enumerate(order, start=1):
                futures[name] = pool.submit(steps[name])
                _await_lock_waiters(api, n)
        results = {name: f.result(timeout=10) for name, f in futures.items()}
    won, lost = results[order[0]], results[order[1]]
    assert won.status_code == 200, won.text
    assert lost.status_code == 422, lost.text
    runner = alice.get(alice.ws(f"/runners/{rid}")).json()
    new = _audits(api, alice)[audits:]
    if first == "request":
        assert lost.json()["detail"] == runner_control.DRAIN_REFUSED
        assert runner["drain_requested"] is False
        assert _record(api, rid)["state"] == "requested"
        assert [a["state"] for a in new] == ["requested"]
    else:
        assert lost.json()["detail"] == (
            "the runner is draining; resume claiming first"
        )
        assert runner["drain_requested"] is True
        assert _record(api, rid) is None
        assert new == []


# ── S4.6 timeouts ────────────────────────────────────────────────────────────


def test_timeouts_fail_each_state_with_its_reason_and_the_runner_claims_again(
    runner_world,
):
    api, alice, project = runner_world
    _latest(api)
    reasons = runner_control.REASONS
    tag = {"build_tag": "autop-runner/0.2.2"}

    gone, gone_r = _capable(api, alice, "gone")
    assert _ask(alice, gone, "upgrade", "safe").status_code == 200
    _ago(api, gone, 11, "requested_at", "updated_at", seen=True)
    # A busy safe request: unacknowledged for 11 minutes, but the runner
    # heartbeats its lease, so it is alive and draining toward it.
    busy, busy_r = _capable(api, alice, "busy")
    work = _noop(alice, project)
    held = busy_r.claim(**tag).json()["job"]
    assert held["job_id"] == work["id"]
    assert _ask(alice, busy, "upgrade", "safe").status_code == 200
    _ago(api, busy, 11, "requested_at", "updated_at", seen=True)
    assert busy_r.lease(held, "heartbeat").status_code == 200
    # A safe request on a runner long offline fails on the next tick (S4.6).
    away, away_r = _capable(api, alice, "away")
    api.db.execute(
        "UPDATE runners SET last_seen_at = CURRENT_TIMESTAMP - INTERVAL '2 hours' "
        "WHERE id = %s",
        (away,),
    )
    assert _ask(alice, away).status_code == 200
    forced, forced_r = _capable(api, alice, "forced")
    assert _ask(alice, forced, "restart", "force").status_code == 200
    _ago(api, forced, 11, "requested_at", "updated_at")
    waits, waits_r = _capable(api, alice, "waits")
    assert _ask(alice, waits, "upgrade", "safe").status_code == 200
    assert waits_r.claim(**tag).json()["control_requested"] is not None
    _report(waits_r, "waiting")
    _ago(api, waits, 11, "updated_at")
    fresh, _ = _capable(api, alice, "fresh")
    assert _ask(alice, fresh, "upgrade", "force").status_code == 200
    _ago(api, fresh, 9, "requested_at", "updated_at")
    upgrading, up_r = _capable(api, alice, "upgrading")
    assert _ask(alice, upgrading, "upgrade", "force").status_code == 200
    up_r.get("/control")
    _report(up_r, "started")
    _ago(api, upgrading, 44, "updated_at")
    restarting, re_r = _capable(api, alice, "restarting")
    assert _ask(alice, restarting, "restart", "force").status_code == 200
    re_r.get("/control")
    _report(re_r, "started")
    _ago(api, restarting, 11, "updated_at")
    audits = len(_audits(api, alice))

    out = scheduler.Timers().tick(api.app.state.services)
    assert out["control"] == 5
    failed = {
        rid: _record(api, rid)["reason"]
        for rid in (gone, away, forced, waits, restarting)
    }
    assert failed == {
        gone: reasons["safe_requested"],
        away: reasons["safe_requested"],
        forced: reasons["force_requested"],
        waits: reasons["waiting"],
        restarting: reasons["running_restart"],
    }
    assert "stopped responding" in reasons["safe_requested"]
    for rule in ("force_requested", "waiting"):
        assert "is `autop runner helper` running?" in reasons[rule]
    for rule in ("running_upgrade", "running_restart"):
        assert "no outcome was reported" in reasons[rule]
    for rid in failed:
        assert _record(api, rid)["state"] == "failed"
    for rid in (busy, fresh):
        assert _record(api, rid)["state"] == "requested"
    assert _record(api, upgrading)["state"] == "running"
    new = _audits(api, alice)[audits:]
    assert sorted((a["runner_id"], a["state"], a["reason"]) for a in new) == sorted(
        (rid, "failed", reason) for rid, reason in failed.items()
    )

    # The 45-minute upgrade window, then a second tick finds nothing new.
    _ago(api, upgrading, 46, "updated_at")
    now = dt.datetime.now(dt.UTC)
    assert runner_control.expire_all(api.db, now) == 1
    assert _record(api, upgrading)["reason"] == reasons["running_upgrade"]
    assert runner_control.expire_all(api.db, now) == 0

    # Each failed runner is offered jobs again (one queued job apiece).
    for runner in (gone_r, away_r, forced_r, waits_r, re_r, up_r):
        _noop(alice, project)
        claimed = runner.claim(**tag).json()
        assert claimed["control_requested"] is None
        assert claimed["job"] is not None
    assert _status(alice, gone) not in ("upgrading", "restarting")
    # Still open: the busy runner is offered its upgrade, not a job.
    _noop(alice, project)
    assert busy_r.lease(held, "complete").status_code == 200
    assert busy_r.claim(**tag).json()["control_requested"]["version"] == "0.2.3"


# ── S4.7 runner JSON ─────────────────────────────────────────────────────────


def test_runner_json_carries_execution_helper_and_control(runner_world):
    api, alice, _project = runner_world
    rid, _ = _capable(api, alice, "mini")
    old, _ = _enrolled(api, alice, "old", protocol_max=19)
    listed = {r["id"]: r for r in alice.get(alice.ws("/runners")).json()}
    assert {k: listed[rid][k] for k in ("execution", "helper", "control")} == {
        "execution": "container",
        "helper": True,
        "control": None,
    }
    assert {k: listed[old["id"]][k] for k in ("execution", "helper", "control")} == {
        "execution": None,
        "helper": False,
        "control": None,
    }
    assert listed[rid]["status"] == "online"
    assert _ask(alice, rid).status_code == 200
    one = alice.get(alice.ws(f"/runners/{rid}")).json()
    assert one["control"] == _record(api, rid) and one["status"] == "restarting"
    # Offline with an open request still reads by its action.
    api.db.execute(
        "UPDATE runners SET last_seen_at = CURRENT_TIMESTAMP - INTERVAL '1 hour' "
        "WHERE id = %s",
        (rid,),
    )
    assert _status(alice, rid) == "restarting"
    # draining, then revoked, are read before it.
    api.db.execute("UPDATE runners SET drain_requested = TRUE WHERE id = %s", (rid,))
    assert _status(alice, rid) == "draining"
    assert alice.delete(alice.ws(f"/runners/{rid}")).status_code == 204
    assert _status(alice, rid) == "revoked"
    # A terminal record does not change the status.
    api.db.execute(
        "UPDATE runners SET revoked_at = NULL, drain_requested = FALSE, "
        "last_seen_at = CURRENT_TIMESTAMP, "
        "control = jsonb_set(control, '{state}', '\"succeeded\"') WHERE id = %s",
        (rid,),
    )
    one = alice.get(alice.ws(f"/runners/{rid}")).json()
    assert one["status"] == "online" and one["control"]["state"] == "succeeded"
