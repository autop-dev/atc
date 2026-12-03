"""A runner's provider login state opens, counts and resolves one escalation
per runner and runtime (spec 029 US1, FR-002 … FR-004)."""

from __future__ import annotations

import dataclasses

import pytest

from atc.api import runner_v1
from atc.store import JobStore
from atc.store.runner_auth import REASON
from tests import factories as f
from tests.conftest import requires_db
from tests.runnerworld import API_REPO, BOB_REPO, BOBCO, _runner, _tenant

pytestmark = requires_db

OK = {"state": "ok", "checked_at": "2026-10-09T09:00:00Z"}


def _failed(detail="HTTP 401 Unauthorized"):
    return {"state": "failed", "checked_at": "2026-10-09T08:00:00Z", "detail": detail}


@pytest.fixture(autouse=True)
def fast_poll(monkeypatch):
    monkeypatch.setattr(runner_v1, "CLAIM_POLL_SECONDS", 0.05)


def _report(runner, runtime_auth, runtimes=("claude",)):
    r = runner.register(
        protocol_max=18,
        # The control repo ready too: no runtime-less prepare_repo is planned.
        repos_ready=["acme/api", "acme/control"],
        runtimes_ready=list(runtimes),
        runtime_auth=runtime_auth,
    )
    assert r.status_code == 200, r.text
    return r.json()


def _rows(api):
    with api.db.transaction() as conn:
        return conn.execute(
            "SELECT * FROM escalations WHERE reason = %s ORDER BY scope", (REASON,)
        ).fetchall()


def _audits(api, action):
    with api.db.transaction() as conn:
        return conn.execute(
            "SELECT detail FROM audit_log WHERE action = %s", (action,)
        ).fetchall()


def test_a_failed_report_opens_one_escalation_with_an_audit_event(runner_world):
    api, alice, _ = runner_world
    info, runner = _runner(api, alice, "mini")
    _report(runner, {"claude": OK, "codex": _failed()})
    [row] = _rows(api)
    assert row["status"] == "open" and row["project_id"] is None
    assert row["scope"] == f"runner:{info['id']}/runtime:codex"
    ev = row["evidence"]
    assert ev["reason"] == "HTTP 401 Unauthorized"
    assert (ev["runner_id"], ev["runner_name"], ev["runtime"]) == (
        info["id"],
        "mini",
        "codex",
    )
    assert ev["failed_since"] and ev["count"] == 1
    [audit] = _audits(api, "runner_auth_escalation_opened")
    assert audit["detail"] == {
        "runner_id": info["id"],
        "runner_name": "mini",
        "runtime": "codex",
    }
    assert "HTTP 401" not in str(audit["detail"])


def test_a_repeated_failure_counts_and_opens_nothing_new(runner_world):
    api, alice, _ = runner_world
    _info, runner = _runner(api, alice, "mini")
    _report(runner, {"codex": _failed("first")})
    [first] = _rows(api)
    _report(runner, {"codex": _failed("second")})
    [row] = _rows(api)
    assert row["status"] == "open"
    assert row["evidence"]["count"] == 2
    assert row["evidence"]["reason"] == "second"
    assert row["evidence"]["failed_since"] == first["evidence"]["failed_since"]
    assert row["created_at"] == first["created_at"]
    assert len(_audits(api, "runner_auth_escalation_opened")) == 1


def test_an_ok_report_resolves_with_an_audit_event(runner_world):
    api, alice, _ = runner_world
    _info, runner = _runner(api, alice, "mini")
    _report(runner, {"codex": _failed()})
    body = _report(runner, {"codex": OK}, runtimes=("claude", "codex"))
    assert body["capabilities"]["runtimes"] == ["claude", "codex"]
    [row] = _rows(api)
    assert row["status"] == "resolved" and row["resolved_at"] is not None
    assert len(_audits(api, "runner_auth_escalation_resolved")) == 1
    # A second ok report has nothing left to resolve.
    _report(runner, {"codex": OK}, runtimes=("claude", "codex"))
    assert len(_audits(api, "runner_auth_escalation_resolved")) == 1
    # A new failure re-opens the row as a fresh escalation.
    _report(runner, {"codex": _failed()})
    [row] = _rows(api)
    assert row["status"] == "open" and row["evidence"]["count"] == 1
    assert len(_audits(api, "runner_auth_escalation_opened")) == 2


def test_inconclusive_changes_nothing(runner_world):
    api, alice, _ = runner_world
    _info, runner = _runner(api, alice, "mini")
    _report(runner, {"claude": {"state": "inconclusive", "detail": "HTTP 503"}})
    assert _rows(api) == []
    _report(runner, {"codex": _failed()})
    [before] = _rows(api)
    _report(runner, {"codex": {"state": "inconclusive", "detail": "HTTP 503"}})
    [after] = _rows(api)
    assert after["status"] == "open"
    assert after["evidence"] == before["evidence"]
    assert len(_audits(api, "runner_auth_escalation_opened")) == 1
    assert _audits(api, "runner_auth_escalation_resolved") == []
    # Nor does it restart the failure's first-seen time.
    _report(runner, {"codex": _failed()})
    [again] = _rows(api)
    assert again["evidence"]["failed_since"] == before["evidence"]["failed_since"]
    assert again["evidence"]["count"] == 2


def test_an_omitted_report_keeps_the_open_failures_first_seen_time(runner_world):
    api, alice, _ = runner_world
    info, runner = _runner(api, alice, "mini")
    _report(runner, {"codex": _failed()})
    [before] = _rows(api)
    _report(runner, None)
    _report(runner, {"codex": _failed()})
    [after] = _rows(api)
    since = before["evidence"]["failed_since"]
    assert after["status"] == "open" and after["evidence"]["count"] == 2
    assert after["evidence"]["failed_since"] == since
    with api.db.transaction() as conn:
        inventory = conn.execute(
            "SELECT inventory FROM runner_capabilities WHERE runner_id = %s",
            (info["id"],),
        ).fetchone()["inventory"]
    assert inventory["runtime_auth"]["codex"]["failed_since"] == since


def test_every_runtime_failed_leaves_the_runner_online_with_no_claimable_runtime(
    runner_world,
):
    api, alice, project = runner_world
    info, runner = _runner(api, alice, "mini")
    # Only acme/api is cloned: the plane plans a runtime-less prepare_repo of
    # acme/control for this runner, which it must not claim either.
    r = runner.register(
        protocol_max=18,
        repos_ready=["acme/api"],
        runtimes_ready=["claude", "codex"],
        runtime_auth={"claude": _failed(), "codex": _failed()},
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["capabilities"]["runtimes"] == []
    listed = alice.get(alice.ws("/runners")).json()[0]
    assert listed["status"] == "online"
    assert listed["capabilities"]["runtimes"] == []
    jobs = JobStore(api.db, alice.workspace_id)
    for runtime in ("claude", "codex"):
        jobs.create_job(
            dataclasses.replace(
                f.job(project, repo_id=API_REPO["id"], runtime=runtime), kind="noop"
            )
        )
    jobs.create_job(dataclasses.replace(f.job(project), kind="noop"))  # no runtime
    with api.db.transaction() as conn:
        prepares = conn.execute(
            "SELECT state FROM jobs WHERE kind = 'prepare_repo' "
            "AND packet->>'runner_id' = %s",
            (info["id"],),
        ).fetchall()
    assert [p["state"] for p in prepares] == ["queued"]
    assert runner.claim(protocol_max=18).json()["job"] is None
    with api.db.transaction() as conn:
        claimed = conn.execute("SELECT count(*) AS n FROM attempts").fetchone()["n"]
    assert claimed == 0
    rows = _rows(api)
    assert [r["evidence"]["runtime"] for r in rows] == ["claude", "codex"]
    assert all(r["status"] == "open" for r in rows)


def test_list_escalations_carries_runner_name_and_runtime(runner_world):
    api, alice, _ = runner_world
    info, runner = _runner(api, alice, "mini")
    _report(runner, {"codex": _failed()})
    [row] = [
        e
        for e in alice.get(alice.ws("/escalations")).json()
        if e["policy_id"] == REASON
    ]
    assert row["target"] == f"runner:{info['id']}/runtime:codex"
    assert (row["runner_name"], row["runtime"]) == ("mini", "codex")
    assert row["reason"] == "HTTP 401 Unauthorized"
    assert row["project_id"] is None and row["status"] == "open"


def test_a_foreign_workspace_cannot_read_the_escalation(runner_world):
    api, alice, _ = runner_world
    bob, _bob_project = _tenant(api, "bob", 43, BOBCO, [BOB_REPO], "PVT_b")
    _info, runner = _runner(api, alice, "mini")
    _report(runner, {"codex": _failed()})
    assert [
        e for e in bob.get(bob.ws("/escalations")).json() if e["policy_id"] == REASON
    ] == []
    assert bob.get(alice.ws("/escalations")).status_code in (403, 404)
    assert bob.get(alice.ws("/runners")).status_code in (403, 404)
