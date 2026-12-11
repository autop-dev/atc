"""Live implement holds at the publication outbox boundary (spec 005 US2).

A published implement plans label → (pre-review enqueue | ready → reviewers
→ card Ready for Review). Those last actions run later, outside the settle
transaction, so each re-reads the worked issue first: a confirmed hold (a
`blocked-on-question` / `needs-human` / `human-task` label, an open native
blocker or an open `Blocked-by:` body ref) fails the action, which skips the
rest of its group and blocks the card; an unreadable one retries within the
outbox's attempt bound and then ends the same way.
"""

from __future__ import annotations

import pytest

from atc import actions
from atc.api import runner_v1
from atc.flows import implementation_hold
from atc.protocol import PROTOCOL_MAX
from atc.store import actions as store
from tests.conftest import requires_db
from tests.test_outcomes import _legacy_local_review
from tests.world import SHA, World, run

pytestmark = requires_db

ISSUE = ("acme/app", 7)
# No automated final review, so the humans are requested at ready (C15) and
# that request is part of the guarded publication group.
REVIEWERS = {"obligatory_reviewers": {"acme/app": ["bob"]}}
PRE_REVIEW = {
    "agents": {
        "flows": {
            "pr_review": {"runtime": "claude"},
            "pre_review": {"runtime": "codex", "model": "gpt-5.6-sol"},
        }
    }
}


@pytest.fixture(autouse=True)
def fast_poll(monkeypatch):
    monkeypatch.setattr(runner_v1, "CLAIM_POLL_SECONDS", 0.05)


def _settled(api, monkeypatch, config=REVIEWERS, *, local_review=False, then=None):
    """A published implement whose settle is committed while its publication
    actions are still queued (the outbox is drained by `world.run_actions`).
    `local_review`: a protocol-9 packet (queued before C15) whose runner
    reports an approved head; `then`: the project config at settle time (a legacy packet, built
    before its pre-review route was configured)."""
    fake = api.fake
    fake.issues[ISSUE] = {
        "number": 7,
        "id": 7007,
        "body": "Do the thing",
        "state": "open",
        "labels": [{"name": "P1"}],
    }
    fake.add_card("acme", 1, "acme/app", 7, status="In Progress")
    fake.add_pull("acme/app", 21, sha=SHA, ref="feat/issue-7", draft=True, labels=())
    world = World(api, config)
    if local_review:
        world.runner.register(
            protocol_max=PROTOCOL_MAX,
            repos_ready=["acme/app", "acme/control"],
            runtimes_ready=["claude", "codex"],
        )
        created = world.create("implement", issue=7)
        _legacy_local_review(api, created["id"])
        job = world.runner.claim(protocol_max=PROTOCOL_MAX).json()["job"]
        assert job["job_id"] == created["id"]
    else:
        job = world.job("implement", issue=7)
    if then is not None:
        response = world.who.patch(
            world.who.ws(f"/projects/{world.project}"), json={"config": then}
        )
        assert response.status_code == 200, response.text
    with monkeypatch.context() as held_back:
        held_back.setattr(actions, "run_due", lambda *a, **k: 0)
        outcome = {"run": run(True, pr="21"), "pr": 21, "head_sha": SHA}
        if local_review:
            outcome["pre_review"] = {"verdict": "APPROVE", "head_sha": SHA}
        assert world.report(job, outcome).json()["job_state"] == "succeeded"
    return world, job


def _label(name):
    def hold(fake):
        fake.issues[ISSUE]["labels"].append({"name": name})

    return hold


def _native(fake):
    fake.dependencies[ISSUE] = [{"number": 9, "state": "open", "labels": []}]


def _body(fake):
    fake.issues[("acme/app", 9)] = {"number": 9, "state": "open", "labels": []}
    fake.issues[ISSUE]["body"] += "\n\nBlocked-by: acme/app#9"


def _issue_gone(fake):
    del fake.issues[ISSUE]


def _partial_labels(fake):
    fake.issues[ISSUE]["labels"].append("unreadable")


def _partial_native(fake):
    fake.dependencies[ISSUE] = [{"id": 5}]


def _unreadable_blocker(fake):
    fake.issues[ISSUE]["body"] += "\nBlocked-by: #99"


def _foreign_blocker(fake):
    fake.issues[ISSUE]["body"] += "\nBlocked-by: elsewhere/app#3"


CONFIRMED = [
    (_label("blocked-on-question"), "blocked-on-question hold on issue #7"),
    (_label("needs-human"), "needs-human hold on issue #7"),
    (_label("human-task"), "human-task hold on issue #7"),
    (_native, "open native implementation dependency"),
    (_body, "open implementation dependency acme/app#9"),
]
UNREADABLE = [
    _issue_gone,
    _partial_labels,
    _partial_native,
    _unreadable_blocker,
    _foreign_blocker,
]


def _states(world, job):
    return {
        a["dedup_key"].rsplit(":", 1)[-1]: (a["state"], a["last_error"] or "")
        for a in world.actions(job["job_id"])
    }


def _unpublished(world):
    fake = world.api.fake
    assert fake.pulls[("acme/app", 21)]["draft"] is True
    assert not world.writes("ready") and not world.writes("requested_reviewers")
    assert fake.card("acme", 1, "acme/app", 7)["status"] != "Ready for Review"


def _retry(world):
    world.api.db.execute("UPDATE plane_actions SET not_before = CURRENT_TIMESTAMP")
    return world.run_actions()


@pytest.mark.parametrize(("hold", "cause"), CONFIRMED)
def test_unknown_or_late_hold_blocks_publication_and_ready(
    api, monkeypatch, hold, cause
):
    """Scenario 3: a hold added between the settle and the queued ready."""
    world, job = _settled(api, monkeypatch)
    hold(api.fake)
    labels = list(api.fake.issues[ISSUE]["labels"])
    world.run_actions()
    _unpublished(world)
    states = _states(world, job)
    assert states["ready"] == ("failed", cause)
    assert states["reviewers"][0] == states["card-ready"][0] == "skipped"
    # The plane owns the Blocked hand-off; it never removes a hold, and adds
    # none of its own to one a person already placed.
    assert api.fake.card("acme", 1, "acme/app", 7)["status"] == "Blocked"
    assert "escalate" not in states and ISSUE not in api.fake.comments
    assert api.fake.issues[ISSUE]["labels"] == labels and not world.writes("unlabel")


@pytest.mark.parametrize("unreadable", UNREADABLE)
def test_an_unreadable_hold_retries_within_the_outbox_bound_then_fails_closed(
    api, monkeypatch, unreadable
):
    """Scenario 3: an unknown read is never clear. It retries on the outbox's
    own bounded schedule and then fails the group, with its cause kept."""
    world, job = _settled(api, monkeypatch)
    unreadable(api.fake)
    world.run_actions()
    # A deleted issue cannot be natively linked either: the critical link
    # ahead of `ready` (spec 007) waits and fails first, on the same bound.
    gate, cause = (
        ("link", "native links unreadable")
        if unreadable is _issue_gone
        else ("ready", implementation_hold.UNKNOWN)
    )
    for _ in range(store.MAX_ATTEMPTS - 1):
        _unpublished(world)
        state, error = _states(world, job)[gate]
        assert state == "pending" and error.startswith(cause)
        assert api.fake.card("acme", 1, "acme/app", 7)["status"] == "In Progress"
        _retry(world)
    _unpublished(world)
    states = _states(world, job)
    assert states[gate][0] == "failed" and states[gate][1].startswith(cause)
    if unreadable is _issue_gone:
        assert states["ready"][0] == "skipped"
        assert states["reviewers"][0] == states["card-ready"][0] == "skipped"
        assert api.fake.card("acme", 1, "acme/app", 7)["status"] == "In Progress"
        return
    assert states["reviewers"][0] == states["card-ready"][0] == "skipped"
    if unreadable is _partial_labels:
        # No readable labels to hand off on: the escalation fails, and the
        # card move behind it is skipped.
        assert states["escalate"][0] == "failed"
        return
    # Nobody placed a hold a person can see: the plane says why it stopped.
    assert states["escalate"][0] == states["card-blocked"][0] == "done"
    assert api.fake.card("acme", 1, "acme/app", 7)["status"] == "Blocked"
    assert {"name": "needs-human"} in api.fake.issues[ISSUE]["labels"]
    (comment,) = api.fake.comments[ISSUE]
    assert "could not verify the holds on issue #7" in comment["body"]


def test_a_hold_read_that_recovers_publishes(api, monkeypatch):
    world, job = _settled(api, monkeypatch)
    _partial_labels(api.fake)
    world.run_actions()
    _unpublished(world)
    api.fake.issues[ISSUE]["labels"].remove("unreadable")
    _retry(world)
    assert api.fake.pulls[("acme/app", 21)]["draft"] is False
    assert world.writes("requested_reviewers")
    assert api.fake.card("acme", 1, "acme/app", 7)["status"] == "Ready for Review"
    assert {s for s, _ in _states(world, job).values()} == {"done"}


@pytest.mark.parametrize("kind", ["reviewers", "card-ready"])
def test_a_hold_landing_mid_group_stops_the_remaining_best_effort_actions(
    api, monkeypatch, kind
):
    """`reviewers` and `card` are best effort, yet a hold fails them: recorded
    as done they would let a held PR collect reviewers or a ready card."""
    world, job = _settled(api, monkeypatch)
    before = "ready" if kind == "reviewers" else "reviewers"
    handler = actions.HANDLERS[before]

    def then_hold(ctx, a):
        result = handler(ctx, a)
        _label("needs-human")(api.fake)
        return result

    monkeypatch.setitem(actions.HANDLERS, before, then_hold)
    world.run_actions()
    states = _states(world, job)
    assert states[kind] == ("failed", "needs-human hold on issue #7")
    assert api.fake.card("acme", 1, "acme/app", 7)["status"] == "Blocked"
    assert bool(world.writes("requested_reviewers")) is (kind == "card-ready")


def test_a_failing_blocked_move_still_records_the_hold(api, monkeypatch):
    world, job = _settled(api, monkeypatch)
    _label("needs-human")(api.fake)

    def broken(*_a, **_k):
        raise KeyError("card_id")

    monkeypatch.setitem(actions.HANDLERS, "card", broken)
    world.run_actions()
    _unpublished(world)
    states = _states(world, job)
    assert states["ready"] == ("failed", "needs-human hold on issue #7")
    assert states["reviewers"][0] == states["card-ready"][0] == "skipped"
    assert states["card-blocked"][0] == "failed"


def test_a_late_hold_stops_the_pre_review_enqueue(api, monkeypatch):
    """A legacy packet (no local pre-review) still enqueues the draft review."""
    world, job = _settled(api, monkeypatch, then=PRE_REVIEW)
    _label("needs-human")(api.fake)
    world.run_actions()
    assert _states(world, job)["pre_review"] == (
        "failed",
        "needs-human hold on issue #7",
    )
    with api.db.transaction() as conn:
        queued = conn.execute("SELECT 1 FROM jobs WHERE kind = 'pre_review'").fetchone()
    assert queued is None
    assert api.fake.pulls[("acme/app", 21)]["draft"] is True
    assert api.fake.card("acme", 1, "acme/app", 7)["status"] == "Blocked"


def test_a_late_hold_stops_a_locally_pre_reviewed_publication(api, monkeypatch):
    """Protocol-9 local pre-review: an approved head is published by the same
    guarded ready → card group, and a hold after the settle still stops it."""
    world, job = _settled(api, monkeypatch, PRE_REVIEW, local_review=True)
    guarded = {
        a["dedup_key"].rsplit(":", 1)[-1]: a["payload"]
        for a in world.actions(job["job_id"])
        if a["payload"].get("hold_issue") == 7
    }
    assert set(guarded) == {"ready", "card-ready"}
    assert guarded["ready"]["approved_head"] == SHA
    assert guarded["card-ready"]["approved_head"] == SHA
    _label("needs-human")(api.fake)
    world.run_actions()
    _unpublished(world)
    states = _states(world, job)
    assert states["ready"] == ("failed", "needs-human hold on issue #7")
    assert states["card-ready"][0] == "skipped"
    assert api.fake.card("acme", 1, "acme/app", 7)["status"] == "Blocked"
    with api.db.transaction() as conn:
        queued = conn.execute("SELECT 1 FROM jobs WHERE kind = 'pre_review'").fetchone()
    assert queued is None


def test_the_hold_read_stays_inside_the_project_scope(api, monkeypatch):
    """FR-010: an action of a project whose organisation is no longer
    verified is skipped before any hold is read on its behalf."""
    world, job = _settled(api, monkeypatch)
    api.db.execute("UPDATE workspace_orgs SET role = 'member'")
    monkeypatch.setattr(
        implementation_hold,
        "check",
        lambda *a, **k: pytest.fail("a hold was read outside the project's scope"),
    )
    world.run_actions()
    assert _states(world, job)["ready"][0] == "skipped"
    _unpublished(world)


def test_a_superseded_claim_cannot_record_over_the_current_one(api, monkeypatch):
    """FR-010: the outbox fence is unchanged — a hold found by an executor
    whose claim lapsed neither fails the row nor skips its group."""
    world, job = _settled(api, monkeypatch)
    _label("needs-human")(api.fake)
    svc = api.app.state.services
    db = svc.database()
    stale = store.claim_due(db, 1)[0]
    while stale.kind != "ready":  # the status and label ahead of it
        store.finish(db, stale, "done")
        stale = store.claim_due(db, 1)[0]
    api.db.execute(
        "UPDATE plane_actions SET attempts = attempts + 1 WHERE id = %s", (stale.id,)
    )
    assert actions.execute(svc, stale) == "failed"
    states = _states(world, job)
    assert states["ready"][0] == "running"
    assert states["reviewers"][0] == states["card-ready"][0] == "pending"
    _unpublished(world)
    # No hand-off either: the card is the current claim's to move.
    assert "card-blocked" not in states
    assert api.fake.card("acme", 1, "acme/app", 7)["status"] == "In Progress"


def test_only_the_marked_publication_actions_are_hold_gated(api, monkeypatch):
    """The status and the `autop` label state facts about an existing PR and
    run whatever the holds; only the four marked actions are guarded."""
    world, job = _settled(api, monkeypatch)
    guarded = {
        a["dedup_key"].rsplit(":", 1)[-1]
        for a in world.actions(job["job_id"])
        if a["payload"].get("hold_issue") == 7
    }
    assert guarded == {"ready", "reviewers", "card-ready"}
    _label("needs-human")(api.fake)
    world.run_actions()
    states = _states(world, job)
    assert states["label"][0] == "done"
    assert {"name": "autop"} in api.fake.pulls[("acme/app", 21)]["labels"]


def test_resolved_hold_continues_preserved_branch(api, monkeypatch):
    """Scenario 4: once a person lifts the hold, the next implement of the
    issue publishes the same branch; the plane filed no blocker and removed
    no label on the way."""
    world, job = _settled(api, monkeypatch)
    fake = api.fake
    _label("blocked-on-question")(fake)
    _label("another-hold")(fake)
    world.run_actions()
    _unpublished(world)
    fake.issues[ISSUE]["labels"] = [
        x for x in fake.issues[ISSUE]["labels"] if x["name"] != "blocked-on-question"
    ]
    fake.card("acme", 1, "acme/app", 7)["status"] = "In Progress"
    again = world.job("implement", issue=7)
    assert again["packet"]["branch"] == job["packet"]["branch"] == "feat/issue-7"
    outcome = {"run": run(True, pr="21"), "pr": 21, "head_sha": SHA}
    assert world.report(again, outcome).json()["job_state"] == "succeeded"
    assert fake.pulls[("acme/app", 21)]["draft"] is False
    assert fake.card("acme", 1, "acme/app", 7)["status"] == "Ready for Review"
    assert {"name": "another-hold"} in fake.issues[ISSUE]["labels"]
    assert not world.writes("unlabel") and not world.writes("create_issue")
    assert not world.writes("blocked_by")
