"""A reviewer that could not run is retried once, then reported as an
`error` that is not a code verdict (control C90, shop-web#344)."""

from __future__ import annotations

import pytest

from atc.api import runner_v1
from atc.flows import review_infra
from atc.github import issues
from tests.conftest import requires_db
from tests.world import SHA, World, run

# The run shop-web#344's second review reported (runner macmini-1, 0.2.35).
STALL_COMMAND = (
    'find ~ -maxdepth 6 -type d -name "2050-phone-fallback*" 2>/dev/null | head'
)
STALL = run(
    False,
    result="shell phase stalled",
    subtype="phase_stall",
    turns=11,
    returncode=-9,
    elapsed_seconds=393,
    phase_stall_seconds=300,
    phase_stall_command=STALL_COMMAND,
    headline="Shell phase stalled after 300s without observable command output "
    f"— stopped `{STALL_COMMAND}`. No command output was captured.",
)


def stalled(**over):
    return {
        "note": "review chunk 1/1 failed: rc=-9 (SIGKILL): no diagnostic; "
        "Shell phase stalled after 300s without observable command output",
        "head_moved": False,
        "reviewer_healthy": False,
        "run": STALL,
    } | over


@pytest.fixture(autouse=True)
def fast_poll(monkeypatch):
    monkeypatch.setattr(runner_v1, "CLAIM_POLL_SECONDS", 0.05)


@pytest.fixture
def world(api):
    # The conventional branch binds issue #7; parent confirmation reads it.
    api.fake.issues[("acme/app", 7)] = {"number": 7, "state": "open", "body": ""}
    api.fake.add_pull("acme/app", 12, sha=SHA, ref="feat/issue-7")
    return World(api)


def _review_statuses(world):
    context = issues.status_context("pr_review")
    return [s for s in world.statuses() if s["context"] == context]


# ── the classifier ───────────────────────────────────────────────────────────


@pytest.mark.parametrize("subtype", sorted(review_infra.RUNTIME_FAULTS))
def test_every_runtime_fault_subtype_is_a_fault(subtype):
    assert review_infra.fault("failed", stalled(run=run(False, subtype=subtype)))


@pytest.mark.parametrize(
    ("outcome", "over"),
    [
        ("succeeded", {}),
        ("failed", {"head_moved": True}),
        ("failed", {"abort": {"reason": "diff_coverage"}}),
        ("failed", {"run": run(False, subtype="error_max_turns", exhausted=True)}),
        ("failed", {"run": run(False, subtype="provider_auth_fault")}),
        ("failed", {"run": run(False, subtype="spec_unresolvable")}),
        ("failed", {"run": run(True)}),
        ("failed", {"run": None}),
        ("failed", {"run": "phase_stall"}),
    ],
)
def test_a_concluded_or_otherwise_typed_ending_is_not_a_fault(outcome, over):
    assert review_infra.fault(outcome, stalled(**over)) == ""


def test_descriptions_fit_a_commit_status_and_disclaim_a_verdict():
    for cause in set(review_infra.RUNTIME_FAULTS.values()):
        for template in (
            review_infra.RETRY_DESCRIPTION,
            review_infra.ERROR_DESCRIPTION,
        ):
            text = template.format(cause=cause)
            assert len(text) <= 140 and "not a code verdict" in text
    assert "@autop review" in review_infra.ERROR_DESCRIPTION


# ── the flow ─────────────────────────────────────────────────────────────────


@requires_db
def test_a_stalled_review_is_retried_once_then_reported_as_an_error(world, api):
    first = world.job("pr_review", pr=12)
    reply = world.report(first, stalled(), "fail").json()
    assert reply["job_state"] == "queued"
    state = world.state(first["job_id"])
    assert state["state"] == "queued"
    assert state["note"].startswith(
        review_infra.RETRY_DESCRIPTION.format(cause="shell phase stalled")
    )
    last = _review_statuses(world)[-1]
    assert last["state"] == "pending"
    assert "retrying once" in last["description"]
    assert "not a code verdict" in last["description"]
    assert not any(s["state"] == "failure" for s in _review_statuses(world))

    # The same job is claimed again (on any runner) and stalls again.
    again = world.runner.claim().json()["job"]
    assert again["job_id"] == first["job_id"]
    assert again["attempt_id"] != first["attempt_id"]
    reply = world.report(again, stalled(), "fail").json()
    assert reply["job_state"] == "failed"
    last = _review_statuses(world)[-1]
    assert last["state"] == "error"
    assert last["description"] == review_infra.ERROR_DESCRIPTION.format(
        cause="shell phase stalled"
    )
    assert not any(s["state"] == "failure" for s in _review_statuses(world))
    # No review was posted, so the PR's review-round cap is untouched.
    assert not api.fake.reviews.get(("acme/app", 12))
    assert world.runner.claim().json()["job"] is None


@requires_db
def test_a_retry_that_reviews_posts_the_verdict(world, api):
    first = world.job("pr_review", pr=12)
    assert world.report(first, stalled(), "fail").json()["job_state"] == "queued"
    again = world.runner.claim().json()["job"]
    verdict = {
        "verdict": {
            "repo": "acme/app",
            "pr": 12,
            "head_sha": SHA,
            "verdict": "APPROVE",
            "findings": "",
            "range_start": None,
            "oversized": [],
            "invocations": 1,
        },
        "reviewer_healthy": True,
    }
    assert world.report(again, verdict).json()["job_state"] == "succeeded"
    assert _review_statuses(world)[-1]["state"] == "success"


@requires_db
def test_a_zero_turn_startup_fault_is_an_error_without_a_second_retry(world, api):
    """The runner already retried it in the job and `review_runtime` owns the
    recovery requeue: no plane retry on top, but no verdict-like failure."""
    job = world.job("pr_review", pr=12)
    startup = run(False, subtype="error_during_execution", turns=0, elapsed_seconds=1)
    reply = world.report(job, stalled(run=startup), "fail").json()
    assert reply["job_state"] == "failed"
    last = _review_statuses(world)[-1]
    assert last["state"] == "error"
    assert "runtime execution error" in last["description"]


@requires_db
def test_a_review_that_concluded_keeps_the_failure_status(world, api):
    job = world.job("pr_review", pr=12)
    capped = run(False, subtype="error_max_turns", turns=9, exhausted=True)
    reply = world.report(job, stalled(run=capped, note="8-turn cap reached"), "fail")
    assert reply.json()["job_state"] == "failed"
    assert _review_statuses(world)[-1]["state"] == "failure"
