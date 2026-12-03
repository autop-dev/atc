"""The timeout-draft hand-off record (core eef7e7b, #482, spec 302).

The pure half is ported from the core's `tests/test_boardsweep.py` (the
repair rule, its fail-closed cases, the stranded-draft exclusion) and
`tests/test_pre_review.py` (a queued pre-review cannot publish a held
draft); the store half checks the record's life cycle through the implement
settle, the outbox's live re-check, the pre-review gate and the sweep.
"""

from __future__ import annotations

import datetime as _dt

import pytest

from atc.flows import boardrules as rules
from atc.flows import timeout_handoff as th
from atc.store import WorkspaceStore
from tests.conftest import requires_db
from tests.test_boardrules import CODER_BOT, _stranded_row, card, pr
from tests.world import SHA, World, run

MARKED = "Closes #1112\n\n<!-- autop:timeout-wip -->"


def _handoff(*, issue=1112, pr_number=1114, branch="feat/issue-1112"):
    return {"repo": "o/r", "issue": issue, "pr": pr_number, "branch": branch}


def _timeout_pr(**over):
    return pr(
        **{
            "number": 1114,
            "is_draft": True,
            "head": "feat/issue-1112",
            "labels": {"autop"},
            "labels_complete": True,
            "body": MARKED,
            **over,
        }
    )


# ── pure ─────────────────────────────────────────────────────────────────────


def test_timeout_handoff_retries_blocked_from_complete_current_evidence():
    """The incident-shaped draft is a board repair, not a recovery candidate;
    Blocked is not a source state, so a landed move is never repeated."""
    held = card(
        number=1112,
        status="Ready for Review",
        labels={"needs-human"},
        prs=[_timeout_pr()],
    )
    assert th.rule_repairs([held], [_handoff()]) == [
        ("set_status", held["card_id"], "Blocked")
    ]
    assert th.rule_repairs([{**held, "status": "In Progress"}], [_handoff()]) == [
        ("set_status", held["card_id"], "Blocked")
    ]
    assert th.rule_repairs([{**held, "status": "Blocked"}], [_handoff()]) == []


@pytest.mark.parametrize(
    ("card_change", "pr_change", "handoff_change"),
    [
        ({"status": "Todo"}, {}, {}),
        ({"status": "Done"}, {}, {}),
        ({"state": "CLOSED"}, {}, {}),
        ({"labels": set()}, {}, {}),
        ({}, {"is_draft": False}, {}),
        ({}, {"body": "ordinary draft"}, {}),
        ({}, {"head": "feat/issue-9999"}, {}),
        ({}, {"labels": set()}, {}),
        ({}, {"labels_complete": False}, {}),
        ({}, {"state": "CLOSED"}, {}),
        ({}, {}, {"pr": 9999}),
    ],
)
def test_timeout_handoff_repair_fails_closed_on_incomplete_or_superseded_evidence(
    card_change, pr_change, handoff_change
):
    held = card(
        **{
            "number": 1112,
            "status": "Ready for Review",
            "labels": {"needs-human"},
            "prs": [_timeout_pr(**pr_change)],
            **card_change,
        }
    )
    assert th.rule_repairs([held], [{**_handoff(), **handoff_change}]) == []


def test_two_matching_drafts_are_no_proof():
    held = card(
        number=1112,
        status="In Progress",
        labels={"needs-human"},
        prs=[_timeout_pr(), _timeout_pr()],
    )
    assert th.rule_repairs([held], [_handoff()]) == []


def test_timeout_handoff_excludes_only_the_verified_timeout_draft_from_pre_review():
    now = _dt.datetime(2026, 9, 4, 12, 0, tzinfo=_dt.UTC)
    timeout_row = {**_stranded_row(1114), "body": MARKED}
    ordinary_row = _stranded_row(1115)
    # Still held while the card sits in Todo: a human has not released it.
    held = card(number=1112, status="Todo", labels={"needs-human"}, prs=[_timeout_pr()])
    effects = rules.rule_pre_review_stranded_drafts(
        {"o/r": [timeout_row, ordinary_row]},
        now=now,
        grace_minutes=10,
        coder_bot=CODER_BOT,
        timeout_drafts=th.held_draft_refs([held], [_handoff()]),
    )
    assert effects == [("pre_review", "o/r", 1115)]


def test_pr_rows_carry_the_body_for_the_marker():
    row = {**_stranded_row(7), "body": MARKED}
    assert rules.pr_from_open_row("o/r", row)["body"] == MARKED
    assert rules.pr_from_open_row("o/r", {**row, "body": None})["body"] == ""


@pytest.mark.parametrize(
    "value",
    [
        None,
        {**_handoff(), "issue": "1112"},
        {**_handoff(), "pr": 0},
        {**_handoff(), "pr": True},
        {**_handoff(), "branch": "main"},
        {**_handoff(), "repo": "o/r#1"},
    ],
)
def test_a_malformed_record_is_no_proof(value):
    assert th.normalise(value) is None


# ── store and GitHub ─────────────────────────────────────────────────────────

PRE_REVIEW = {
    "agents": {
        "flows": {
            "pr_review": {"runtime": "claude"},
            "pre_review": {"runtime": "codex", "model": "gpt-5.6-sol"},
        }
    },
    "scheduler": {"poll_minutes": 15, "max_agents": 1},
}
BODY = "Closes #7\n\n<!-- autop:timeout-wip -->\n\nThe runner pushed ..."
TIMEOUT = {
    "run": run(False, subtype="timeout", elapsed_seconds=3600, pushed=True, pr="30"),
    "pr": 30,
    "branch": "feat/issue-7",
    "timeout_publication": {
        "state": "published",
        "comment": "<!-- autop -->\nWall-clock timeout after 3600s.",
        "escalation": {
            "policy_id": "implement-timeout-published",
            "reason": "Wall-clock timeout publication opened PR #30.",
        },
    },
}


@pytest.fixture
def world(api):
    fake = api.fake
    fake.issues[("acme/app", 7)] = {
        "number": 7,
        "body": "Do the thing",
        "state": "open",
        "labels": [{"name": "P1"}],
    }
    fake.add_card("acme", 1, "acme/app", 7, status="In Progress")
    draft = fake.add_pull(
        "acme/app", 30, sha=SHA, ref="feat/issue-7", draft=True, body=BODY
    )
    draft.update(
        author={"login": "autop-coder", "__typename": "Bot"},
        created_at="2026-01-01T00:00:00Z",
        closes=[7],
    )
    return World(api, PRE_REVIEW)


def _record(world):
    with world.api.db.transaction() as conn:
        return th.load(conn, world.workspace_id, world.project)


def _jobs(api, kind):
    with api.db.transaction() as conn:
        rows = conn.execute(
            "SELECT id, state, note FROM jobs WHERE kind = %s ORDER BY created_at",
            (kind,),
        ).fetchall()
    return [dict(r) for r in rows]


def _legacy_implement(world):
    # A timeout draft can only come from an already queued pre-protocol-9
    # packet. Keep exercising its handoff during the compatible rollout.
    created = world.create("implement", issue=7)
    world.api.db.execute(
        "UPDATE jobs SET packet = (packet - 'pre_review') || "
        "'{\"min_protocol\": 1}'::jsonb WHERE workspace_id = %s AND id = %s",
        (world.workspace_id, created["id"]),
    )
    job = world.runner.claim().json()["job"]
    assert job and job["job_id"] == created["id"]
    return job


def _timeout(world):
    job = _legacy_implement(world)
    assert world.report(job, TIMEOUT, "fail").json()["job_state"] == "needs_human"
    return job


@requires_db
@pytest.mark.parametrize("status", ["In Progress", "Ready for Review"])
def test_a_published_timeout_draft_is_recorded_and_its_card_blocked(world, api, status):
    api.fake.card("acme", 1, "acme/app", 7)["status"] = status
    _timeout(world)
    assert _record(world) == [
        {"repo": "acme/app", "issue": 7, "pr": 30, "branch": "feat/issue-7"}
    ]
    assert {"name": "needs-human"} in api.fake.issues[("acme/app", 7)]["labels"]
    assert api.fake.card("acme", 1, "acme/app", 7)["status"] == "Blocked"


@requires_db
def test_the_settles_move_waits_when_the_hand_off_no_longer_holds(world, api):
    """A human flipped the draft ready before the outbox ran: the move is
    deferred (the sweep would not repair it either)."""
    api.fake.pulls[("acme/app", 30)]["draft"] = False
    job = _timeout(world)
    assert api.fake.card("acme", 1, "acme/app", 7)["status"] == "In Progress"
    card_action = next(a for a in world.actions(job["job_id"]) if a["kind"] == "card")
    assert "hand-off state is released" in str(card_action["result"])


@requires_db
def test_a_queued_pre_review_of_the_draft_is_skipped_when_the_record_lands(world, api):
    job = _legacy_implement(world)
    # A sweep queued the draft's pre-review while the run was ending.
    queued = world.create("pre_review", pr=30)
    assert _jobs(api, "pre_review")[0]["state"] == "queued"
    world.report(job, TIMEOUT, "fail")
    (pre,) = _jobs(api, "pre_review")
    assert str(pre["id"]) == queued["id"]
    assert (pre["state"], pre["note"]) == ("skipped", th.HELD_NOTE)


@requires_db
def test_a_later_pre_review_is_skipped_until_a_human_releases_the_draft(world, api):
    _timeout(world)
    held = world.create("pre_review", pr=30)
    assert (held["state"], held["note"]) == ("skipped", th.HELD_NOTE)
    # The human removes the hold: a complete contrary read releases it.
    api.fake.issues[("acme/app", 7)]["labels"] = [{"name": "P1"}]
    released = world.create("pre_review", pr=30)
    assert released["state"] == "queued"


@requires_db
def test_an_unverifiable_hand_off_skips_the_pre_review(world, api):
    _timeout(world)
    del api.fake.issues[("acme/app", 7)]
    unknown = world.create("pre_review", pr=30)
    assert (unknown["state"], unknown["note"]) == ("skipped", th.UNKNOWN_NOTE)


@requires_db
def test_the_next_non_timeout_run_clears_the_record(world, api):
    _timeout(world)
    assert _record(world)
    api.fake.issues[("acme/app", 7)]["labels"] = [{"name": "P1"}]
    job = _legacy_implement(world)
    world.report(job, {"run": run(False, subtype="error_during_execution")}, "fail")
    assert _record(world) == []


@requires_db
def test_the_sweep_retries_blocked_and_never_pre_reviews_the_held_draft(world, api):
    from atc.flows import sweep as sweeps

    _timeout(world)
    # The projection was lost (a failed write, a racing backstop).
    api.fake.card("acme", 1, "acme/app", 7)["status"] = "Ready for Review"
    svc = api.app.state.services
    project = WorkspaceStore(api.db, world.workspace_id).project(world.project)
    sweeps.run(svc, project)
    world.run_actions()
    assert api.fake.card("acme", 1, "acme/app", 7)["status"] == "Blocked"
    assert _jobs(api, "pre_review") == []
    # Once Blocked the sweep leaves it; a human's Todo is authority.
    api.fake.card("acme", 1, "acme/app", 7)["status"] = "Todo"
    sweeps.run(svc, project)
    assert api.fake.card("acme", 1, "acme/app", 7)["status"] != "Blocked"
    assert _jobs(api, "pre_review") == []
