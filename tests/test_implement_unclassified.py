"""D94 item 1: an implement that ends unpublished with no known subtype is
bounded. Three consecutive such endings for one issue become one
`implement-unclassified-failure-cap` hand-off (needs-human, card Blocked);
any published run or other classified ending resets the sequence; a bare
crash and a runless refusal are neutral (the D76 `:unhandled` counter owns
the crash)."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from atc.api import runner_v1
from atc.flows import implement_quota, outcomes_implement
from tests.conftest import requires_db
from tests.world import SHA, World, run

pytestmark = requires_db

KEY = "impl:acme/app#7:unclassified"


@pytest.fixture(autouse=True)
def fast_poll(monkeypatch):
    monkeypatch.setattr(runner_v1, "CLAIM_POLL_SECONDS", 0.05)


@pytest.fixture
def impl(api):
    fake = api.fake
    fake.issues[("acme/app", 7)] = {
        "number": 7,
        "id": 7007,
        "body": "Do the thing",
        "state": "open",
        "labels": [{"name": "P1"}],
    }
    fake.add_card("acme", 1, "acme/app", 7, status="In Progress")
    return World(api)


def _fail(world, api, outcome=None, action="fail"):
    job = world.job("implement", issue=7)
    body = outcome or {
        "run": run(False, headline="Agent exited: tool loop"),
        "branch": "feat/issue-7",
    }
    state = world.report(job, body, action).json()["job_state"]
    # Put the card back where a fresh pick finds it: the sweep would.
    api.fake.card("acme", 1, "acme/app", 7)["status"] = "In Progress"
    return state


def test_three_unclassified_endings_hand_off_once(impl, api):
    states = [_fail(impl, api) for _ in range(2)]
    assert states == ["failed", "failed"]
    assert impl.counter(KEY) == 2
    assert not api.fake.comments.get(("acme/app", 7))
    job = impl.job("implement", issue=7)
    token = "ghs_" + "A" * 36
    outcome = {
        "run": run(False, headline=f"Agent exited: bad auth {token}"),
        "branch": "feat/issue-7",
    }
    assert impl.report(job, outcome, "fail").json()["job_state"] == "needs_human"
    assert impl.counter(KEY) == 0
    comments = api.fake.comments[("acme/app", 7)]
    assert len(comments) == 1
    body = comments[0]["body"]
    assert "3 consecutive implement runs" in body
    assert "Agent exited: bad auth" in body and token not in body
    assert {"name": "needs-human"} in api.fake.issues[("acme/app", 7)]["labels"]
    assert api.fake.card("acme", 1, "acme/app", 7)["status"] == "Blocked"
    with impl.api.db.transaction() as conn:
        row = conn.execute("SELECT reason FROM escalations").fetchone()
    assert row["reason"] == "implement-unclassified-failure-cap"


def test_the_last_runner_note_is_bounded(impl, api):
    long = {"run": run(False, headline="x" * 5000), "branch": "feat/issue-7"}
    for _ in range(3):
        _fail(impl, api, long)
    body = api.fake.comments[("acme/app", 7)][-1]["body"]
    assert "x" * 500 in body and "x" * 501 not in body


def test_a_turn_cap_ending_counts_like_any_generic_failure(impl, api):
    capped = {
        "run": run(False, subtype="error_max_turns", turns=40, exhausted=True),
        "branch": "feat/issue-7",
    }
    assert _fail(impl, api, capped) == "exhausted"
    assert impl.counter(KEY) == 1


@pytest.mark.parametrize(
    "outcome, action",
    [
        # published: an ok run with its PR
        ({"run": run(True, pr="21"), "pr": 21, "head_sha": SHA}, "complete"),
        # published by recovery although the agent failed (no subtype change)
        ({"run": run(False, pushed=True, pr="21"), "pr": 21}, "fail"),
        # a healthy non-PR ending
        ({"run": run(True, subtype="completed_no_pr")}, "complete"),
        # a classified hand-off
        (
            {
                "run": run(False, subtype="unpublished_work"),
                "branch": "feat/issue-7",
                "preserved_branch": "feat/issue-7",
            },
            "fail",
        ),
    ],
)
def test_a_published_or_classified_ending_resets(impl, api, outcome, action):
    api.fake.add_pull("acme/app", 21, sha=SHA, ref="feat/issue-7", draft=True)
    _fail(impl, api)
    _fail(impl, api)
    assert impl.counter(KEY) == 2
    _fail(impl, api, outcome, action)
    assert impl.counter(KEY) == 0


def test_a_bare_crash_and_a_runless_refusal_are_neutral(impl, api):
    """The crash belongs to the D76 `:unhandled` sequence; charging it here
    too would double-count one event. Neither resets this sequence, so an
    alternation of crash and generic failure still reaches a cap."""
    _fail(impl, api)
    _fail(impl, api, {"error": "KeyError"})
    assert impl.counter(KEY) == 1
    assert impl.counter("implement:acme/app#7:unhandled") == 1
    _fail(impl, api, {"note": "repo not cloned on this runner"})
    assert impl.counter(KEY) == 1
    _fail(impl, api)
    assert impl.counter(KEY) == 2


def test_the_classified_subtypes_are_the_implement_tails_own():
    known = outcomes_implement.CLASSIFIED_SUBTYPES
    assert known >= outcomes_implement.PRESERVE_SUBTYPES
    for subtype in (
        "paused-on-question",
        "completed_no_pr",
        "spec_unresolvable",
        "publication_check_auth_failed",
        "cancelled",
        "credential_invalid",
    ):
        assert subtype in known
    for generic in ("", "error_during_execution", "error_max_turns", "spawn_failed"):
        assert generic not in known


def test_a_provider_auth_fault_is_classified(impl, api):
    """Spec 029 US4: a login fault is settled before this tail and never
    counts toward the unclassified-failure cap."""
    assert "provider_auth_fault" in outcomes_implement.CLASSIFIED_SUBTYPES
    fault = run(False, subtype="provider_auth_fault", provider="claude")
    for _ in range(3):
        job = impl.job("implement", issue=7)
        body = {"run": fault, "branch": "feat/issue-7", "runner_name": "mini"}
        impl.report(job, body, "fail")
        impl.run_actions()
        assert impl.counter(KEY) == 0
    assert api.fake.card("acme", 1, "acme/app", 7)["status"] == "In Progress"


def test_weekly_quota_refusals_reset_the_unclassified_sequence(impl, api):
    _fail(impl, api)
    _fail(impl, api)
    assert impl.counter(KEY) == 2
    refused = {
        "run": run(
            False,
            subtype="success",
            returncode=1,
            terminal_reason="api_error",
            provider_retry_at=1792162800,
            result="You've hit your weekly limit",
        ),
        "branch": "feat/issue-7",
    }
    assert _fail(impl, api, refused) == "failed"
    assert impl.counter(KEY) == 0
    for _ in range(4):
        stopped = impl.create("implement", issue=7)
        assert (stopped["state"], stopped["note"]) == ("skipped", implement_quota.NOTE)
    assert impl.runner.claim().json()["job"] is None
    assert not api.fake.comments.get(("acme/app", 7))
    assert {"name": "needs-human"} not in api.fake.issues[("acme/app", 7)]["labels"]
    # Expiry releases the hold; a later unrelated failure starts its own sequence.
    with api.db.transaction() as conn:
        conn.execute("UPDATE retry_state SET cooldown_until = CURRENT_TIMESTAMP")
    assert _fail(impl, api) == "failed"
    assert impl.counter(KEY) == 1


@pytest.mark.parametrize(
    "fields",
    [
        {"provider_retry_at": None},
        {"provider_retry_at": True},
        {"provider_retry_at": 0},
        {"provider_retry_at": -1},
        {"provider_retry_at": "nan"},
        {"provider_retry_at": "inf"},
        {"provider_retry_at": {}},
        {"provider_retry_at": "garbage"},
        {"provider_retry_at": 1792162800, "subtype": "error_max_turns"},
        {"provider_retry_at": 1792162800, "subtype": "spawn_failed"},
        {"provider_retry_at": 1792162800, "ok": True},
        {"result": "quota exceeded", "headline": "Provider rate limit reached"},
    ],
)
def test_only_runtime_reset_evidence_exempts_a_generic_failure(fields):
    assert not implement_quota.retry_at({"ok": False, "subtype": "success", **fields})


def test_an_earlier_fallback_exhaustion_does_not_exempt_the_final_failure(impl, api):
    detail = {
        "run": run(False, subtype="error_during_execution"),
        "provider_exhausted": [
            {"route": "claude", "reason": "rate_limit", "provider_retry_at": 1792162800}
        ],
    }
    assert _fail(impl, api, detail) == "failed"
    assert impl.counter(KEY) == 1


def test_quota_cooldown_is_scoped_bounded_and_released_by_routing_changes(impl, api):
    route = {"full": {"provider": "claude"}, "fallbacks": [], "open_circuits": []}
    job = SimpleNamespace(
        workspace_id=impl.workspace_id,
        project_id=impl.project,
        repo="acme/app",
        number=7,
        packet={"route": route},
    )
    with api.db.transaction() as conn:
        assert implement_quota.record(conn, job, run(False, provider_retry_at=1e100))
        assert implement_quota.held(conn, job)
        row = conn.execute(
            "SELECT EXTRACT(EPOCH FROM cooldown_until - CURRENT_TIMESTAMP) AS delay "
            "FROM retry_state WHERE workspace_id = %s AND state_key = %s",
            (impl.workspace_id, "impl:acme/app#7:provider-quota"),
        ).fetchone()
        assert row["delay"] == 86400
        route["open_circuits"] = ["claude"]
        assert implement_quota.held(conn, job)
        route["fallbacks"] = [{"provider": "codex"}]
        assert not implement_quota.held(conn, job)
        route["fallbacks"] = []
        job.number = 8
        assert not implement_quota.held(conn, job)
        job.number = 7
        job.workspace_id = "00000000-0000-0000-0000-000000000000"
        assert not implement_quota.held(conn, job)
        job.workspace_id = impl.workspace_id
        job.packet["recover"] = {"sha": SHA}
        assert not implement_quota.held(conn, job)
        assert not implement_quota.record(
            conn, job, run(False, provider_retry_at=1e100)
        )


def test_past_quota_timestamp_still_backs_off_for_one_minute(impl, api):
    job = SimpleNamespace(
        workspace_id=impl.workspace_id,
        project_id=impl.project,
        repo="acme/app",
        number=7,
        packet={},
    )
    with api.db.transaction() as conn:
        assert implement_quota.record(conn, job, run(False, provider_retry_at=1))
        row = conn.execute(
            "SELECT EXTRACT(EPOCH FROM cooldown_until - CURRENT_TIMESTAMP) AS delay "
            "FROM retry_state WHERE workspace_id = %s AND state_key = %s",
            (impl.workspace_id, "impl:acme/app#7:provider-quota"),
        ).fetchone()
        assert row["delay"] == 60
