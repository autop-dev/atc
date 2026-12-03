"""Provider circuits (dispatcher.py `_open_provider_circuit` / `_provider_circuit`,
test_adaptive_routing.py's cooldown cases): opened from the runner's
`provider_exhausted` telemetry, read when a job is claimed, per workspace and
project, bounded to 24 h, and only when the route had fallbacks."""

from __future__ import annotations

import time

import pytest

from atc.api import runner_v1
from atc.store import circuits
from tests.conftest import requires_db
from tests.harness import RunnerClient

pytestmark = requires_db

ACME = {"id": 870, "login": "acme", "type": "Organization"}
APP = {"id": 8701, "full_name": "acme/app", "private": True}
CONTROL = {"id": 8702, "full_name": "acme/control", "private": True}
FALLBACKS = {
    "agents": {
        "profiles": {"backup": {"runtime": "codex", "model": "gpt-5.6-sol"}},
        "defaults": {"fallback_profiles": ["backup"]},
    }
}


@pytest.fixture(autouse=True)
def fast_poll(monkeypatch):
    monkeypatch.setattr(runner_v1, "CLAIM_POLL_SECONDS", 0.05)


@pytest.fixture
def world(api):
    fake = api.fake
    fake.add_user("alice", 42)
    fake.set_role("acme", "alice", "admin")
    fake.add_board("acme", 1, "PVT_1")
    api.install_all(8710, ACME, [APP, CONTROL])
    who = api.sign_in("alice")
    project = who.post(
        who.ws("/projects"),
        json={
            "name": "P",
            "slug": "p",
            "org_id": ACME["id"],
            "board_number": 1,
            "control_repo_id": CONTROL["id"],
            "repo_ids": [APP["id"]],
            "config": FALLBACKS,
        },
    )
    assert project.status_code == 201, project.text
    info = who.post(who.ws("/runners"), json={"name": "mini"}).json()
    runner = RunnerClient(api, info["enrollment_token"])
    runner.register(
        repos_ready=["acme/app", "acme/control"], runtimes_ready=["claude", "codex"]
    )
    for issue in (7, 8):
        fake.issues[("acme/app", issue)] = {"number": issue, "body": "x"}
    return who, project.json()["id"], runner


def _implement(who, project, issue):
    r = who.post(
        who.ws(f"/projects/{project}/jobs"),
        json={"kind": "implement", "repo_id": APP["id"], "issue": issue},
    )
    assert r.status_code == 201, r.text


def _exhausted(runner, job, *entries, sequence=1):
    return runner.lease(
        job,
        "events",
        events=[
            {
                "sequence": sequence,
                "kind": "detail",
                "detail": {"provider_exhausted": list(entries)},
            }
        ],
    )


def _open(api, workspace_id):
    with api.db.transaction() as conn:
        return list(circuits.circuits(conn, workspace_id))


def test_an_exhausted_provider_opens_a_circuit_the_next_claim_carries(api, world):
    who, project, runner = world
    _implement(who, project, 7)
    first = runner.claim().json()["job"]
    assert first["packet"]["route"]["open_circuits"] == []
    report = {"route": "claude", "reason": "quota", "circuits_enabled": True}
    assert _exhausted(runner, first, report).status_code == 200
    (row,) = _open(api, who.workspace_id)
    assert row["provider"] == "claude" and row["circuit_key"] == project
    assert row["evidence"] == {"reason": "quota"}
    # The job queued before the circuit opened still sees it: read at claim.
    _implement(who, project, 8)
    runner.lease(first, "complete", outcome={})
    second = runner.claim().json()["job"]
    assert second["packet"]["route"]["open_circuits"] == ["claude"]


def test_only_the_newest_report_opens_and_only_with_fallbacks(api, world):
    who, project, runner = world
    _implement(who, project, 7)
    job = runner.claim().json()["job"]
    disabled = {"route": "codex", "reason": "quota", "circuits_enabled": False}
    _exhausted(runner, job, disabled)
    assert _open(api, who.workspace_id) == []
    malformed = {"route": "claude; drop", "reason": "quota", "circuits_enabled": True}
    _exhausted(runner, job, malformed, sequence=2)
    unknown = {"route": "claude", "reason": "bad creds", "circuits_enabled": True}
    _exhausted(runner, job, unknown, sequence=3)
    assert _open(api, who.workspace_id) == []


def test_a_runtime_reset_time_is_honoured_but_clamped(api, world):
    who, project, runner = world
    _implement(who, project, 7)
    job = runner.claim().json()["job"]
    soon = time.time() + 120
    _exhausted(
        runner,
        job,
        {
            "route": "claude",
            "reason": "rate_limit",
            "provider_retry_at": soon,
            "circuits_enabled": True,
        },
    )
    (row,) = _open(api, who.workspace_id)
    assert abs(row["cooldown_until"].timestamp() - soon) < 2
    far = time.time() + 10 * 86_400
    _exhausted(
        runner,
        job,
        {
            "route": "codex",
            "reason": "usage_cap",
            "provider_retry_at": far,
            "circuits_enabled": True,
        },
        sequence=2,
    )
    rows = {r["provider"]: r for r in _open(api, who.workspace_id)}
    assert rows["codex"]["cooldown_until"].timestamp() < time.time() + 86_401


def test_expired_circuits_are_closed_and_other_workspaces_never_see_them(api, world):
    who, project, _runner = world
    with api.db.transaction() as conn:
        circuits.open_circuit(
            conn,
            who.workspace_id,
            project,
            "claude",
            "quota",
            retry_at=None,
            cooldown_seconds=0,
        )
        assert circuits.open_identities(conn, who.workspace_id, project) == []
        circuits.open_circuit(
            conn,
            who.workspace_id,
            project,
            "codex",
            "quota",
            retry_at=None,
            cooldown_seconds=900,
        )
        assert circuits.open_identities(conn, who.workspace_id, project) == ["codex"]
    with api.db.transaction() as conn:
        other = conn.execute(
            "SELECT count(*) AS n FROM provider_circuits WHERE workspace_id <> %s",
            (who.workspace_id,),
        ).fetchone()["n"]
    assert other == 0
