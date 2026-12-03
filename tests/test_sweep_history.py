"""The workspace sweep history read (control spec 024, US2): one bounded,
workspace-scoped query over every project's sweeps, newest first."""

from __future__ import annotations

import datetime as dt

from psycopg.types.json import Jsonb

from tests.conftest import requires_db
from tests.runnerworld import ACME, API_REPO, BOB_REPO, BOBCO, CTL_REPO, _tenant

pytestmark = requires_db

T0 = dt.datetime(2026, 10, 1, 12, 0, tzinfo=dt.UTC)
FIELDS = {"id", "project_id", "report", "started_at", "finished_at"}


def _uuid(n: int) -> str:
    return f"00000000-0000-0000-0000-{n:012x}"


def _second_project(who) -> str:
    body = {
        "name": "Q",
        "slug": "q",
        "org_id": ACME["id"],
        "board_number": 1,
        "control_repo_id": CTL_REPO["id"],
        "repo_ids": [API_REPO["id"]],
    }
    r = who.post(who.ws("/projects"), json=body)
    assert r.status_code == 201, r.text
    return r.json()["id"]


def _sweep(api, who, project, n, started, *, finished=True, report=None):
    api.db.execute(
        "INSERT INTO sweep_runs (id, workspace_id, project_id, payload, started_at, "
        "finished_at) VALUES (%s, %s, %s, %s, %s, %s)",
        (
            _uuid(n),
            who.workspace_id,
            project,
            Jsonb(report or {"state": "succeeded", "sweep": n}),
            started,
            started + dt.timedelta(seconds=30) if finished else None,
        ),
    )
    return _uuid(n)


def _at(value: str | None) -> dt.datetime | None:
    return dt.datetime.fromisoformat(value) if value is not None else None


def _read(who, query=""):
    r = who.get(who.ws(f"/sweeps{query}"))
    assert r.status_code == 200, r.text
    return r.json()


def test_workspace_sweeps_order_limit_and_identity(runner_world):
    """S2.1: every project's sweeps in one list, newest first, the id breaking
    start ties, at most `limit`, each naming its project."""
    api, alice, p1 = runner_world
    p2 = _second_project(alice)
    _sweep(api, alice, p1, 1, T0)
    _sweep(api, alice, p2, 2, T0 + dt.timedelta(minutes=5))
    # Two sweeps started in the same instant: the larger id comes first.
    _sweep(api, alice, p1, 3, T0 + dt.timedelta(minutes=10))
    _sweep(api, alice, p2, 4, T0 + dt.timedelta(minutes=10))
    _sweep(api, alice, p1, 5, T0 + dt.timedelta(minutes=15))

    rows = _read(alice)
    assert [r["id"] for r in rows] == [_uuid(n) for n in (5, 4, 3, 2, 1)]
    assert [r["project_id"] for r in rows] == [p1, p2, p1, p2, p1]
    assert all(set(r) == FIELDS for r in rows)
    assert _at(rows[0]["started_at"]) == T0 + dt.timedelta(minutes=15)
    assert _at(rows[0]["finished_at"]) == T0 + dt.timedelta(minutes=15, seconds=30)
    assert rows[0]["report"] == {"state": "succeeded", "sweep": 5}

    assert [r["id"] for r in _read(alice, "?limit=2")] == [_uuid(5), _uuid(4)]
    assert len(_read(alice, "?limit=500")) == 5


def test_workspace_sweeps_project_boundary(runner_world):
    """S2.2: a project filter narrows to that project; another workspace's
    project, an unknown id or a malformed one is a 404 and leaks nothing."""
    api, alice, p1 = runner_world
    p2 = _second_project(alice)
    bob, bob_project = _tenant(api, "bob", 43, BOBCO, [BOB_REPO], "PVT_b")
    _sweep(api, alice, p1, 1, T0, report={"state": "succeeded", "who": "alice-p1"})
    _sweep(api, alice, p2, 2, T0, report={"state": "succeeded", "who": "alice-p2"})
    _sweep(api, bob, bob_project, 3, T0, report={"state": "succeeded", "who": "bob"})

    only = _read(alice, f"?project_id={p2}")
    assert [(r["id"], r["project_id"]) for r in only] == [(_uuid(2), p2)]
    assert {r["id"] for r in _read(alice)} == {_uuid(1), _uuid(2)}
    assert [r["report"]["who"] for r in _read(bob)] == ["bob"]

    for probe in (bob_project, _uuid(999), "not-a-uuid", ""):
        r = alice.get(alice.ws(f"/sweeps?project_id={probe}"))
        assert r.status_code == 404, (probe, r.status_code)
        assert r.json() == {"detail": "not found"}
        assert "bob" not in r.text
    # Bob's own workspace path is not alice's to read.
    r = alice.get(f"/api/v1/workspaces/{bob.workspace_id}/sweeps")
    assert r.status_code == 404
    assert r.json() == {"detail": "not found"}


def test_sweeps_empty_running_and_error(runner_world):
    """S2.3: empty history is []; an unfinished sweep keeps a null finish and
    a failed one keeps its error, with no runner or issue target invented."""
    api, alice, p1 = runner_world
    assert _read(alice) == []
    assert _read(alice, f"?project_id={p1}") == []

    failed = {"state": "failed", "notes": "deterministic sweep failed: boom"}
    _sweep(api, alice, p1, 1, T0, report=failed)
    _sweep(api, alice, p1, 2, T0 + dt.timedelta(minutes=1), finished=False)

    running, broken = _read(alice)
    assert running["id"] == _uuid(2)
    assert _at(running["started_at"]) == T0 + dt.timedelta(minutes=1)
    assert running["finished_at"] is None
    assert broken["report"] == failed
    assert _at(broken["finished_at"]) == T0 + dt.timedelta(seconds=30)
    for row in (running, broken):
        assert set(row) == FIELDS
        assert not {"runner", "runner_id", "target", "issue"} & set(row["report"])
