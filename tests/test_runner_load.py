"""Runner load samples at protocol 21 (control spec 028 US8, S8.1 to S8.3).

A runner (or its host helper) posts a sample on `/api/runner/v1/load` under
its credential; the console reads the latest per source and the lease count on
the runner JSON and the last hours on `GET …/runners/{id}/load`; the hourly
retention keeps 24 hours.
"""

from __future__ import annotations

from psycopg.types.json import Jsonb

from atc.store import retention, runner_load
from tests.conftest import requires_db
from tests.runnerworld import BOB_REPO, BOBCO, _enrolled, _expire, _noop, _tenant

pytestmark = requires_db

DISK = {"total": 62725623808, "free": 264241152}
SAMPLE = {
    "at": "2026-10-11T10:00:00+00:00",
    "cpu": {"load1": 1.8, "cores": 8},
    "mem": {"total": 17179869184, "available": 6442450944},
    "disk": {"engine": DISK, "state": DISK, "repos": DISK},
}
HOST = {
    "cpu": {"load1": 0, "cores": 10},
    "mem": None,
    "disk": {"home": DISK},
    "docker": {"images": {"size": 19700000000, "reclaimable": 15200000000}},
    "hygiene": {"at": "2026-10-11T09:00:00Z", "removed": 2, "freed": 41, "kept": []},
}


def _post(runner, sample, source="runner"):
    return runner.post("/load", {"source": source, "sample": sample})


def _rows(api, runner_id):
    with api.db.transaction() as conn:
        return conn.execute(
            "SELECT workspace_id::text AS ws, source, sample, sampled_at "
            "FROM runner_load_samples WHERE runner_id = %s ORDER BY id",
            (runner_id,),
        ).fetchall()


def _insert(api, who, runner_id, ago, count=1, source="runner"):
    """`count` samples spaced a second apart, the newest `ago` old."""
    api.db.execute(
        "INSERT INTO runner_load_samples (workspace_id, runner_id, source, "
        "sampled_at, sample) SELECT %s, %s, %s, CURRENT_TIMESTAMP - %s::interval "
        "- make_interval(secs => n), %s FROM generate_series(0, %s - 1) AS n",
        (who.workspace_id, runner_id, source, ago, Jsonb(SAMPLE), count),
    )


# ── S8.1 the route ───────────────────────────────────────────────────────────


def test_a_sample_is_stored_under_the_runner_and_answers_204_without_touching(
    runner_world,
):
    api, alice, _project = runner_world
    info, runner = _enrolled(api, alice)
    api.db.execute(
        "UPDATE runners SET last_seen_at = CURRENT_TIMESTAMP - INTERVAL '10 minutes' "
        "WHERE id = %s",
        (info["id"],),
    )
    with api.db.transaction() as conn:
        seen = conn.execute(
            "SELECT last_seen_at FROM runners WHERE id = %s", (info["id"],)
        ).fetchone()["last_seen_at"]
    r = _post(runner, SAMPLE)
    assert r.status_code == 204 and r.content == b""
    assert _post(runner, HOST, "host").status_code == 204
    rows = _rows(api, info["id"])
    assert [(row["ws"], row["source"]) for row in rows] == [
        (alice.workspace_id, "runner"),
        (alice.workspace_id, "host"),
    ]
    assert rows[0]["sample"] == SAMPLE and rows[0]["sampled_at"] is not None
    assert rows[1]["sample"] == HOST
    with api.db.transaction() as conn:
        after = conn.execute(
            "SELECT last_seen_at FROM runners WHERE id = %s", (info["id"],)
        ).fetchone()["last_seen_at"]
    assert after == seen
    bad = runner.post("/load", {"source": "runner", "sample": SAMPLE}, token="bad")
    assert bad.status_code == 401


def test_malformed_or_oversized_samples_are_refused(runner_world):
    api, alice, _project = runner_world
    info, runner = _enrolled(api, alice)
    nine = {f"d{'abcdefghi'[n]}": DISK for n in range(9)}
    refused = [
        SAMPLE | {"disk": {"engine": DISK | {"pad": "x" * 5000}}},  # over 4 KiB
        SAMPLE | {"disk": nine},  # more than 8 disks
        SAMPLE | {"disk": {"a" * 17: DISK}},  # a name over 16 characters
        SAMPLE | {"disk": {"Engine": DISK}},  # not a label
        SAMPLE | {"cpu": {"load1": "1.8", "cores": 8}},  # non-numeric
        SAMPLE | {"cpu": {"load1": 1.8, "cores": True}},  # a boolean
        SAMPLE | {"cpu": {"load1": -1, "cores": 8}},
        SAMPLE | {"cpu": {"load1": 1.8, "cores": 0}},
        SAMPLE | {"mem": {"total": 1.5, "available": 1}},
        SAMPLE | {"disk": {"state": {"total": 1, "free": -1}}},
        SAMPLE | {"disk": {"state": {"total": 1}}},
        SAMPLE | {"docker": {f"d{n}": {"size": 1, "reclaimable": 0} for n in "abcde"}},
        SAMPLE | {"hygiene": {"at": "x", "removed": 0, "freed": 0, "kept": []}},
        SAMPLE
        | {
            "hygiene": {
                "at": SAMPLE["at"],
                "removed": 0,
                "freed": 0,
                "kept": ["x" * 61],
            }
        },
        SAMPLE | {"at": "yesterday"},
        SAMPLE | {"hostname": "mini.local"},  # labels and numbers only
        {k: v for k, v in SAMPLE.items() if k != "cpu"},
        [],
    ]
    for sample in refused:
        r = _post(runner, sample)
        assert r.status_code == 422, (sample, r.text)
    oversized = _post(runner, SAMPLE | {"disk": {"x": DISK | {"pad": "x" * 5000}}})
    assert "4096" in oversized.json()["detail"]
    assert _post(runner, SAMPLE, source="vm").status_code == 422
    assert runner.post("/load", {"source": "runner"}).status_code == 422
    assert _rows(api, info["id"]) == []
    assert _post(runner, SAMPLE | {"mem": None}).status_code == 204


def test_validate_redacts_the_kept_labels():
    kept = ["0.2.2 (pinned)", "ghp_" + "a" * 36]
    hygiene = HOST["hygiene"] | {"kept": kept}
    stored = runner_load.validate(HOST | {"hygiene": hygiene})
    assert stored["hygiene"]["kept"][0] == "0.2.2 (pinned)"
    assert "ghp_" not in stored["hygiene"]["kept"][1]


# ── S8.2 the console read ────────────────────────────────────────────────────


def test_runner_json_carries_the_latest_per_source_and_active_jobs(runner_world):
    api, alice, project = runner_world
    info, runner = _enrolled(api, alice, "busy")
    idle, _idle = _enrolled(api, alice, "idle")
    listed = {r["id"]: r for r in alice.get(alice.ws("/runners")).json()}
    assert listed[info["id"]]["load"] == {"runner": None, "host": None}
    assert listed[info["id"]]["active_jobs"] == 0
    _insert(api, alice, info["id"], "1 minute")
    assert (
        _post(runner, SAMPLE | {"cpu": {"load1": 3.5, "cores": 8}}).status_code == 204
    )
    job = _noop(alice, project)
    claim = runner.claim()
    assert claim.status_code == 200 and claim.json()["job"], claim.text
    listed = {r["id"]: r for r in alice.get(alice.ws("/runners")).json()}
    busy = listed[info["id"]]
    assert busy["active_jobs"] == 1 and busy["load"]["host"] is None
    assert busy["load"]["runner"]["cpu"] == {"load1": 3.5, "cores": 8}
    assert busy["load"]["runner"]["at"] != SAMPLE["at"]  # the plane's receive time
    assert listed[idle["id"]]["active_jobs"] == 0
    assert listed[idle["id"]]["load"] == {"runner": None, "host": None}
    assert _post(runner, HOST, "host").status_code == 204
    one = alice.get(alice.ws(f"/runners/{info['id']}")).json()
    assert one["active_jobs"] == 1
    assert one["load"]["host"]["docker"] == HOST["docker"]
    assert one["load"]["runner"] == busy["load"]["runner"]
    _expire(api, job["id"])  # past its deadline, not yet swept: no longer held
    assert alice.get(alice.ws(f"/runners/{info['id']}")).json()["active_jobs"] == 0


def test_the_load_window_is_bounded_oldest_first_and_workspace_scoped(runner_world):
    api, alice, _project = runner_world
    info, runner = _enrolled(api, alice)
    path = alice.ws(f"/runners/{info['id']}/load")
    assert alice.get(path).json() == {"samples": []}
    _insert(api, alice, info["id"], "3 hours")
    _insert(api, alice, info["id"], "2 minutes", count=500)
    assert _post(runner, HOST, "host").status_code == 204
    samples = alice.get(path).json()["samples"]
    assert len(samples) == runner_load.SERIES_MAX == 480
    assert [s["at"] for s in samples] == sorted(s["at"] for s in samples)
    assert samples[-1]["source"] == "host" and samples[-1]["docker"]
    assert samples[0]["source"] == "runner" and samples[0]["cpu"] == SAMPLE["cpu"]
    api.db.execute(
        "DELETE FROM runner_load_samples WHERE runner_id = %s AND sampled_at > "
        "CURRENT_TIMESTAMP - INTERVAL '1 hour'",
        (info["id"],),
    )
    assert alice.get(path).json() == {"samples": []}
    assert len(alice.get(path, params={"hours": 4}).json()["samples"]) == 1
    assert len(alice.get(path, params={"hours": 24}).json()["samples"]) == 1
    for hours in (0, 25, "x"):
        assert alice.get(path, params={"hours": hours}).status_code == 422
    bob, _ = _tenant(api, "bob", 43, BOBCO, [BOB_REPO], "PVT_b")
    assert bob.get(bob.ws(f"/runners/{info['id']}/load")).status_code == 404
    assert bob.get(alice.ws(f"/runners/{info['id']}/load")).status_code == 404
    assert alice.get(alice.ws("/runners/not-a-uuid/load")).status_code == 404


# ── S8.3 retention ───────────────────────────────────────────────────────────


def test_retention_drops_samples_older_than_a_day(runner_world, monkeypatch):
    api, alice, _project = runner_world
    info, _runner = _enrolled(api, alice)
    _insert(api, alice, info["id"], "25 hours", count=3)
    _insert(api, alice, info["id"], "23 hours")
    assert retention.LOAD_HOURS == 24
    monkeypatch.setattr(retention, "LOAD_BATCHES", 1)
    assert retention.prune(api.db, event_days=90, batch=2)["runner_load_samples"] == 2
    assert len(_rows(api, info["id"])) == 2  # one bounded batch
    _insert(api, alice, info["id"], "26 hours", count=4)
    monkeypatch.setattr(retention, "LOAD_BATCHES", 100)
    assert retention.prune(api.db, event_days=90, batch=2)["runner_load_samples"] == 5
    assert retention.prune(api.db, event_days=90)["runner_load_samples"] == 0
    with api.db.transaction() as conn:
        left = conn.execute(
            "SELECT count(*) AS n FROM runner_load_samples WHERE runner_id = %s "
            "AND sampled_at > CURRENT_TIMESTAMP - INTERVAL '24 hours'",
            (info["id"],),
        ).fetchone()["n"]
    assert left == 1 and len(_rows(api, info["id"])) == 1
