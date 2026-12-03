"""2026-10-19: a provider refusing for capacity names no reset time. Such a
run is a quota refusal with a fixed cooldown: an implement is held and its
unclassified sequence reset; a pre-review attempt is refunded and the PR
held. Only runtime-owned evidence counts, never the agent's prose."""

from __future__ import annotations

import pytest

from atc.flows import implement_quota
from tests.conftest import requires_db
from tests.test_implement_unclassified import KEY, _fail
from tests.test_implement_unclassified import fast_poll as fast_poll
from tests.test_implement_unclassified import impl as impl
from tests.test_review_runtime import pre as pre
from tests.test_review_runtime import pre_block
from tests.world import SHA, run

CAPACITY = (
    "runtime error: {'message': 'Selected model is at capacity. "
    "Please try a different model.'}"
)


@pytest.mark.parametrize(
    "fields",
    [
        {"errors": [CAPACITY]},
        {"terminal_reason": "The model is overloaded right now"},
        {"stderr_tail": "HTTP 429 Too Many Requests"},
        {"errors": ["service temporarily unavailable"], "subtype": "success"},
    ],
)
def test_runtime_owned_capacity_evidence_is_a_refusal(fields):
    assert implement_quota.capacity_refusal(run(False, **fields))


@pytest.mark.parametrize(
    "fields",
    [
        {"result": "I hit capacity and gave up"},  # agent prose never counts
        {"errors": ["invalid api key (model at capacity)"]},  # a login fault
        {"errors": [CAPACITY], "pr": "12"},
        {"errors": [CAPACITY], "subtype": "error_max_turns"},
        {"errors": ["context window exceeded; at capacity"]},
        {},
    ],
)
def test_other_endings_are_not_capacity_refusals(fields):
    assert not implement_quota.capacity_refusal(run(False, **fields))
    assert not implement_quota.capacity_refusal(run(True, errors=[CAPACITY]))
    assert not implement_quota.capacity_refusal(None)


@requires_db
def test_an_implement_refused_for_capacity_waits_without_blame(impl, api):
    world = impl
    _fail(world, api)
    assert world.counter(KEY) == 1
    refused = {
        "run": run(False, errors=[CAPACITY], turns=4),
        "branch": "feat/issue-7",
    }
    assert _fail(world, api, refused) == "failed"
    assert world.counter(KEY) == 0
    stopped = world.create("implement", issue=7)
    assert (stopped["state"], stopped["note"]) == ("skipped", implement_quota.NOTE)
    assert {"name": "needs-human"} not in api.fake.issues[("acme/app", 7)]["labels"]
    with api.db.transaction() as conn:
        conn.execute("UPDATE retry_state SET cooldown_until = CURRENT_TIMESTAMP")
    assert _fail(world, api) == "failed"
    assert world.counter(KEY) == 1


@requires_db
def test_a_pre_review_repair_refused_for_capacity_spends_no_attempt(pre, api):
    job = pre.job("pre_review", pr=12)
    assert pre.counter("pre_review:acme/app#12") == 1  # the claim's charge
    outcome = pre_block(
        result="fix_failed",
        fix={"ok": False, "run": run(False, errors=[CAPACITY], turns=3)},
        run=run(False, subtype="success", turns=5),
    )
    pre.report(job, outcome, "fail")
    assert pre.counter("pre_review:acme/app#12") == 0
    stopped = pre.create("pre_review", pr=12)
    assert (stopped["state"], stopped["note"]) == ("skipped", implement_quota.NOTE)
    pull = api.fake.pulls[("acme/app", 12)]
    assert {"name": "needs-human"} not in pull["labels"]
    with api.db.transaction() as conn:
        conn.execute("UPDATE retry_state SET cooldown_until = CURRENT_TIMESTAMP")
    assert pre.create("pre_review", pr=12)["state"] != "skipped"
    assert SHA
