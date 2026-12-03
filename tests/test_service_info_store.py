"""A runner's service-information snapshot stored on the attempt (spec 004
US4, contract §2), driven through /api/runner/v1 as a fake runner against
the disposable database.

The world is the runner world (tests/runnerworld.py): alice's project and
runners, and bob as a second tenant when a test needs him.
"""

from __future__ import annotations

import copy
import json
import logging

import pytest

from atc.db import Database, NotFound
from atc.protocol import PROTOCOL_MAX, SERVICE_INFO
from atc.store import circuits, prune_event_details
from atc.store.leases import LeaseStore, expire_leases
from tests.conftest import requires_db
from tests.runnerworld import BOB_REPO, BOBCO, _enrolled, _expire, _noop, _tenant

pytestmark = requires_db

CANARY = "canary-5b1e0c7d-never-stored"
READY = ("acme/api", "acme/control")


def _snapshot(turns: int = 12, *, final: bool = False, **invocation) -> dict:
    return {
        "version": 1,
        "final": final,
        "truncated": False,
        "invocations": [
            {
                "id": "i1",
                "runtime": "claude",
                "model": "claude-fable-5-1",
                "model_source": "actual",
                "effort": "high",
                "thinking_tokens": None,
                "reasoning_source": "configured",
                "turns": turns,
                "tokens": {
                    "input": 100 * turns,
                    "output": 20 * turns,
                    "cache_read": None,
                    "cache_creation": None,
                },
                "cost": {
                    "usd": 0.0123,
                    "source": "provider_reported",
                    "rate_date": None,
                },
                "state": "running",
            }
            | invocation
        ],
    }


def _usage(sequence: int, snapshot=None, *, kind: str = "detail", **detail) -> dict:
    """A usage update as the runner sends it: counters beside the snapshot."""
    body = {"usage_reported": True, "num_turns": 3, "input_tokens": 300} | detail
    if snapshot is not None:
        body["service_info"] = snapshot
    return {"sequence": sequence, "kind": kind, "detail": body}


def _claimed(api, who, project, *, protocol: int = PROTOCOL_MAX, name: str = "mini"):
    # Every project repo is ready, so registration plans no prepare_repo job
    # that the claim would take first.
    _, runner = _enrolled(api, who, name, READY)
    job = _noop(who, project)
    packet = runner.claim().json()["job"]
    assert packet["protocol"] == PROTOCOL_MAX
    if protocol != PROTOCOL_MAX:
        # An attempt claimed below the floor before it rose (spec 027) still
        # reports under its own negotiated version.
        api.db.execute(
            "UPDATE attempts SET protocol = %s WHERE id = %s",
            (protocol, packet["attempt_id"]),
        )
    return runner, job, packet


def _stored(db: Database, packet) -> dict | None:
    with db.transaction() as conn:
        return conn.execute(
            "SELECT service_info FROM attempts WHERE id = %s", (packet["attempt_id"],)
        ).fetchone()["service_info"]


def _details(db: Database, packet) -> dict[int, dict]:
    with db.transaction() as conn:
        rows = conn.execute(
            "SELECT sequence, detail FROM job_events WHERE attempt_id = %s "
            "ORDER BY sequence",
            (packet["attempt_id"],),
        ).fetchall()
    return {r["sequence"]: r["detail"] for r in rows}


def _row_version(db: Database, packet) -> str:
    with db.transaction() as conn:
        return conn.execute(
            "SELECT xmin::text AS v FROM attempts WHERE id = %s",
            (packet["attempt_id"],),
        ).fetchone()["v"]


def _post(runner, packet, *events):
    r = runner.lease(packet, "events", events=list(events))
    assert r.status_code == 200, r.text
    return r.json()["next_sequence"]


# ── S1: stored with the event, replaced, durable ─────────────────────────────


def test_valid_snapshot_stored_with_event_and_replaced(runner_world, monkeypatch):
    api, alice, project = runner_world
    runner, _job, packet = _claimed(api, alice, project)
    first = _snapshot(3)

    assert _post(runner, packet, _usage(1, first)) == 2
    assert _stored(api.db, packet) == first
    # The stored event keeps its other members, without the snapshot.
    assert _details(api.db, packet)[1] == {
        "usage_reported": True,
        "num_turns": 3,
        "input_tokens": 300,
    }

    # A later batch replaces it with its last valid snapshot, written once.
    second, third = _snapshot(5), _snapshot(9, final=True, state="finished")
    assert _post(runner, packet, _usage(2, second), _usage(3, third)) == 4
    assert _stored(api.db, packet) == third
    # An invalid snapshot after a valid one in the same batch does not win.
    fourth = _snapshot(11)
    assert _post(runner, packet, _usage(4, fourth), _usage(5, {"version": 2})) == 6
    assert _stored(api.db, packet) == fourth
    assert _details(api.db, packet)[5]["service_info_rejected"] == "version"

    # Same transaction as the event: a batch that fails after a snapshot was
    # accepted leaves neither its events nor the snapshot.
    real = circuits.open_from_detail

    def fail_on_seventh(conn, ws, project_id, detail, **kw):
        if detail.get("num_turns") == 7:
            raise RuntimeError("injected failure")
        return real(conn, ws, project_id, detail, **kw)

    monkeypatch.setattr(circuits, "open_from_detail", fail_on_seventh)
    with pytest.raises(RuntimeError):
        LeaseStore(api.db, alice.workspace_id).append_events(
            packet["job_id"],
            packet["attempt_id"],
            packet["epoch"],
            _job_runner_id(api, packet),
            [_usage(6, _snapshot(13)), _usage(7, _snapshot(14), num_turns=7)],
        )
    assert _stored(api.db, packet) == fourth
    assert max(_details(api.db, packet)) == 5


def _job_runner_id(api, packet) -> str:
    with api.db.transaction() as conn:
        return conn.execute(
            "SELECT runner_id FROM attempts WHERE id = %s", (packet["attempt_id"],)
        ).fetchone()["runner_id"]


def test_snapshot_survives_event_truncation_and_pruning(runner_world, migrated_url):
    api, alice, project = runner_world
    runner, job, packet = _claimed(api, alice, project)
    snapshot = _snapshot(40, final=True, state="finished")
    assert _post(runner, packet, _usage(1, snapshot)) == 2

    # More than 500 later events: the response keeps the last 500 …
    sequence = 2
    while sequence < 520:
        batch = [
            {"sequence": n, "kind": "log", "detail": {"m": f"line {n}"}}
            for n in range(sequence, min(sequence + 200, 520))
        ]
        sequence = _post(runner, packet, *batch)
    detail = alice.get(alice.ws(f"/jobs/{job['id']}")).json()
    events = detail["attempts"][0]["events"]
    assert len(events) == 500 and events[0]["sequence"] > 1
    # … and the stored snapshot is unchanged.
    assert _stored(api.db, packet) == snapshot

    # After the attempt ends and retention prunes its detail events.
    assert runner.lease(packet, "complete").json() == {"job_state": "succeeded"}
    api.db.execute(
        "UPDATE job_events SET occurred_at = CURRENT_TIMESTAMP - INTERVAL '91 days' "
        "WHERE attempt_id = %s",
        (packet["attempt_id"],),
    )
    assert prune_event_details(api.db, retention_days=90, batch_size=1000) == 519
    assert 1 not in _details(api.db, packet)
    assert _stored(api.db, packet) == snapshot

    # After a restart: a fresh pool reads the same value.
    fresh = Database(migrated_url, max_size=2)
    try:
        assert _stored(fresh, packet) == snapshot
    finally:
        fresh.close()


# ── S2: duplicates and stale epochs change nothing ───────────────────────────


def test_duplicate_and_stale_batches_leave_snapshot(runner_world):
    api, alice, project = runner_world
    old, job, packet = _claimed(api, alice, project, name="one")
    first = _snapshot(3)
    assert _post(old, packet, _usage(1, first)) == 2

    # A resent sequence with a different snapshot is a duplicate.
    assert _post(old, packet, _usage(1, _snapshot(30), num_turns=30)) == 2
    assert _stored(api.db, packet) == first
    assert _details(api.db, packet)[1]["num_turns"] == 3
    # An identical later snapshot is accepted without rewriting the row.
    version = _row_version(api.db, packet)
    assert _post(old, packet, _usage(2, _snapshot(3))) == 3
    assert _row_version(api.db, packet) == version

    # The lease expires and another runner takes the job: the old epoch is
    # rejected as today and writes nothing.
    _expire(api, job["id"])
    assert expire_leases(api.db) == 1
    _, new_runner = _enrolled(api, alice, "two", READY)
    new = new_runner.claim().json()["job"]
    assert new["attempt_id"] != packet["attempt_id"]
    before = (_details(api.db, packet), _details(api.db, new))
    r = old.lease(packet, "events", events=[_usage(2, _snapshot(50))])
    assert r.status_code == 409 and r.json()["reason"] == "superseded"
    # A forged epoch on the live attempt is stale too.
    forged = {**new, "epoch": new["epoch"] + 1}
    r = new_runner.lease(forged, "events", events=[_usage(1, _snapshot(60))])
    assert r.status_code == 409 and r.json()["reason"] == "superseded"

    assert _stored(api.db, packet) == first
    assert _stored(api.db, new) is None
    assert (_details(api.db, packet), _details(api.db, new)) == before


# ── S3: rejected snapshots are isolated and never persisted ──────────────────


def _with(snapshot: dict, path: str, value) -> dict:
    snapshot = copy.deepcopy(snapshot)
    node = snapshot["invocations"][0] if path.startswith("inv.") else snapshot
    keys = path.removeprefix("inv.").split(".")
    for key in keys[:-1]:
        node = node[key]
    node[keys[-1]] = value
    return snapshot


def test_rejected_snapshot_is_isolated_and_not_persisted(runner_world, caplog):
    caplog.set_level(logging.DEBUG)
    api, alice, project = runner_world
    runner, job, packet = _claimed(api, alice, project)
    kept = _snapshot(3)
    assert _post(runner, packet, _usage(1, kept)) == 2

    token = "ghp_" + "Q" * 36
    rejected = [
        (_with(kept, "notes", CANARY), "shape"),  # unknown key
        (_with(kept, "inv.prompt", f"{CANARY} {token}"), "shape"),
        (_with(kept, "inv.id", CANARY + "!"), "shape"),  # pattern
        (_with(kept, "inv.model", CANARY * 8), "shape"),  # over-long
        (_with(kept, "inv.turns", True), "shape"),  # boolean
        (_with(kept, "inv.tokens.input", -1), "bounds"),  # negative
        (_with(kept, "inv.turns", 2.5), "shape"),  # fractional
        (_with(kept, "inv.cost.usd", None), "bounds"),  # null rule
        (_with(kept, "version", 2) | {"canary": CANARY}, "version"),
        # The plane's redaction clips each string at 8 KiB first; many
        # strings still exceed 32 KiB.
        (_with(kept, "padding", [CANARY + "x" * 8_000] * 5), "size"),
        (
            _with(kept, "invocations", [kept["invocations"][0]] * 2),
            "shape",
        ),  # duplicate id
        (
            _with(
                kept,
                "invocations",
                [{**kept["invocations"][0], "id": f"i{n}"} for n in range(33)],
            ),
            "shape",
        ),
        ({"arbitrary": {"secret": token, "note": CANARY}}, "version"),
        (f"{CANARY} {token}", "shape"),
    ]
    events = [
        _usage(n, value, num_turns=n, note=f"event {n}")
        for n, (value, _) in enumerate(rejected, start=2)
    ]
    next_sequence = _post(runner, packet, *events)
    # A non-finite number and a lone surrogate cannot travel through a strict
    # JSON encoder; send the raw body a runner could produce.
    nan = _usage(next_sequence, _with(kept, "inv.cost.usd", float("nan")))
    nan["detail"]["note"] = "raw"
    surrogate = _usage(next_sequence + 1, _with(kept, "inv.model", "m\ud800"))
    surrogate["detail"]["note"] = "raw"
    raw = runner.http.post(
        f"/api/runner/v1/jobs/{packet['job_id']}/events",
        content=json.dumps(
            {
                "attempt_id": packet["attempt_id"],
                "epoch": packet["epoch"],
                "events": [nan, surrogate],
            }
        ),
        headers={
            "Authorization": f"Bearer {runner.token}",
            "Content-Type": "application/json",
        },
    )
    assert raw.status_code == 200, raw.text
    rejected += [(None, "bounds"), (None, "shape")]

    details = _details(api.db, packet)
    for n, (_, reason) in enumerate(rejected, start=2):
        assert "service_info" not in details[n], n
        assert details[n]["service_info_rejected"] == reason, n
        assert details[n]["num_turns"] == n or details[n]["note"] == "raw"
    assert _stored(api.db, packet) == kept

    with api.db.transaction() as conn:
        dump = json.dumps(
            [
                conn.execute("SELECT * FROM job_events").fetchall(),
                conn.execute("SELECT * FROM attempts").fetchall(),
                conn.execute("SELECT * FROM audit_log").fetchall(),
            ],
            default=str,
        )
    detail = alice.get(alice.ws(f"/jobs/{job['id']}")).text
    logged = "\n".join(r.getMessage() for r in caplog.records)
    for haystack in (dump, detail, logged):
        assert CANARY not in haystack
        assert token not in haystack


# ── S4: other kinds and older protocols ──────────────────────────────────────


def test_member_dropped_on_other_kinds_and_below_protocol_8(runner_world):
    api, alice, project = runner_world
    runner, _job, packet = _claimed(api, alice, project, protocol=SERVICE_INFO)
    log = {
        "sequence": 1,
        "kind": "log",
        "detail": {"m": "x", "service_info": _snapshot()},
    }
    progress = {
        "sequence": 2,
        "kind": "progress",
        "detail": {"service_info": _snapshot()},
    }
    assert _post(runner, packet, log, progress) == 3
    assert _details(api.db, packet)[1] == {"m": "x", "service_info_rejected": "kind"}
    assert _details(api.db, packet)[2] == {"service_info_rejected": "kind"}
    assert _stored(api.db, packet) is None

    for protocol in (1, 5, SERVICE_INFO - 1):
        old, _job, legacy = _claimed(
            api, alice, project, protocol=protocol, name=f"old{protocol}"
        )
        plain = _usage(2) | {"detail": _usage(2)["detail"] | {"m": "x"}}
        events = [
            _usage(1, _snapshot()),
            plain,
            # `kind` is decided before `protocol` (contract §2 order).
            {"sequence": 3, "kind": "log", "detail": {"service_info": _snapshot()}},
        ]
        assert _post(old, legacy, *events) == 4
        details = _details(api.db, legacy)
        assert details[1] == {
            **_usage(1)["detail"],
            "service_info_rejected": "protocol",
        }
        # Without the member an older runner's events are stored as before.
        assert details[2] == plain["detail"]
        assert details[3] == {"service_info_rejected": "kind"}
        assert _stored(api.db, legacy) is None


# ── S5: tenancy ──────────────────────────────────────────────────────────────


def test_foreign_workspace_cannot_write_snapshot(runner_world):
    api, alice, project = runner_world
    bob, _bob_project = _tenant(api, "bob", 43, BOBCO, [BOB_REPO], "PVT_b")
    _runner, _job, packet = _claimed(api, alice, project)
    _, bob_runner = _enrolled(api, bob, "bobs", ("bobco/app",))

    r = bob_runner.lease(packet, "events", events=[_usage(1, _snapshot())])
    assert r.status_code == 404
    # The store refuses the attempt for bob's workspace even with the right
    # runner id, before anything is written.
    with pytest.raises(NotFound):
        LeaseStore(api.db, bob.workspace_id).append_events(
            packet["job_id"],
            packet["attempt_id"],
            packet["epoch"],
            _job_runner_id(api, packet),
            [_usage(1, _snapshot())],
        )
    assert _stored(api.db, packet) is None
    assert sorted(_details(api.db, packet)) == [0]
