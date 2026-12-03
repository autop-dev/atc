"""Unchanged `needs_human` implement terminals are fingerprinted, suppressed
while nothing changed, charged to their own capped sequence, and coalesced.

Ported from the core's tests/test_implement_suppression.py and the
test_dispatcher / test_scheduler / test_jobs cases of ca2c722 (#509), 1d78186
(#518) and b24bb7f (#520), adapted to the split: the runner reports the local
half in its terminal report, the sweep re-reads the issue half from the board
snapshot and the remote branch head from GitHub, and the baseline is seeded
by the first sweep after the plane's own hand-off.
"""

from __future__ import annotations

import pytest

from atc.api import runner_v1
from atc.flows import followups, implement, suppression
from atc.flows import sweep as sweeps
from atc.store import WorkspaceStore
from tests.conftest import requires_db
from tests.world import APP, SHA, World, run

pytestmark = requires_db

MOVED = "e" * 40
BRANCH = "feat/issue-7"
SCHEDULED = {
    "agents": {"flows": {"pr_review": {"runtime": "claude"}}},
    "scheduler": {"poll_minutes": 15, "max_agents": 1},
}
UNCHANGED = (
    f"unchanged: branch='{BRANCH}'; worktree='/w/app--feat-issue-7'; "
    f"remote_branch=present; expected_sha={SHA}; observed_remote_sha={SHA}; "
    f"pre_run_sha={SHA}; pr=absent"
)
LOCAL = {
    "branch": BRANCH,
    "branch_sha": SHA,
    "remote_branch_sha": SHA,
    "worktree_status": "clean:" + "b" * 64,
}
COUNTER = "impl:acme/app#7:unchanged"
RECORD = "impl-suppress:acme/app#7"


@pytest.fixture(autouse=True)
def fast_poll(monkeypatch):
    monkeypatch.setattr(runner_v1, "CLAIM_POLL_SECONDS", 0.05)


@pytest.fixture
def world(api):
    fake = api.fake
    fake.issues[("acme/app", 7)] = {
        "number": 7,
        "state": "open",
        "body": "Do the thing",
        "labels": [{"name": "P1"}, {"name": "autop"}],
        "node_id": "I_7",
    }
    fake.add_card("acme", 1, "acme/app", 7, status="Todo")
    fake.branch_heads[("acme/app", BRANCH)] = SHA
    return World(api, SCHEDULED)


def unchanged(local=LOCAL, result=UNCHANGED):
    outcome = {
        "run": run(False, subtype="publication_failed", result=result, headline=result),
        "branch": BRANCH,
        "pr": None,
        "head_sha": SHA,
    }
    if local is not None:
        outcome["local_fingerprint"] = local
    return outcome


def terminal(world, outcome=None, *, hand_off=True):
    """One implement run ending as `outcome`; its hand-off then fails to hold
    (the label never landed, the card went back to Todo) — the live loop."""
    job = world.job("implement", issue=7)
    r = world.report(job, outcome or unchanged(), "fail")
    assert r.status_code == 200, r.text
    if hand_off:
        world.run_actions()
    fake = world.api.fake
    issue = fake.issues[("acme/app", 7)]
    issue["labels"] = [x for x in issue["labels"] if x["name"] != "needs-human"]
    fake.card("acme", 1, "acme/app", 7)["status"] = "Todo"
    return job


def sweep(world):
    svc = world.api.app.state.services
    project = WorkspaceStore(world.api.db, world.workspace_id).project(world.project)
    return sweeps.run(svc, project)


def implements(api):
    with api.db.transaction() as conn:
        rows = conn.execute(
            "SELECT id, state, note, packet FROM jobs WHERE kind = 'implement' "
            "ORDER BY created_at"
        ).fetchall()
    return [dict(r) for r in rows]


def record(api) -> dict:
    with api.db.transaction() as conn:
        row = conn.execute(
            "SELECT evidence FROM retry_state WHERE state_key = %s", (RECORD,)
        ).fetchone()
    return dict(row["evidence"]) if row else {}


# ── the terminal ─────────────────────────────────────────────────────────────


def test_an_unchanged_needs_human_is_charged_and_recorded(world, api):
    job = terminal(world)
    assert world.state(job["job_id"])["state"] == "needs_human"
    assert world.counter(COUNTER) == 1
    kept = record(api)
    assert kept["job_id"] == job["job_id"]
    assert kept["terminal_local_fingerprint"] == LOCAL
    assert kept["terminal_pr_present"] is False
    assert kept["suppressed_repeats"] == 0 and "fingerprint" not in kept


@pytest.mark.parametrize(
    "local",
    [
        None,
        {**LOCAL, "branch": "feat/issue-8"},
        {**LOCAL, "worktree_status": "clean:not-a-digest"},
        {**LOCAL, "remote_branch_sha": "unknown"},
    ],
    ids=("absent", "other-branch", "bad-digest", "bad-remote"),
)
def test_incomplete_local_evidence_charges_but_never_suppresses(world, api, local):
    terminal(world, unchanged(local=local))
    assert world.counter(COUNTER) == 1
    assert record(api) == {}
    sweep(world)
    assert len(implements(api)) == 2  # dispatched again, fail open


def test_other_endings_are_neither_charged_nor_recorded(world, api):
    # A needs_human hand-off that is not "unchanged" keeps its own semantics.
    unpublished = "unpublished_work: branch='feat/issue-7'; pr=absent"
    terminal(world, unchanged(result=unpublished))
    assert world.counter(COUNTER) == 0 and record(api) == {}
    # A plain `failed` (no known subtype) is not an unchanged terminal in the
    # core's classification either: it is neither charged nor suppressed.
    terminal(world, {"run": run(False, result="it broke"), "branch": BRANCH})
    assert implements(api)[-1]["state"] == "failed"
    assert world.counter(COUNTER) == 0 and record(api) == {}


# ── the sweep gate ───────────────────────────────────────────────────────────


def test_matching_picks_are_suppressed_and_counted(world, api):
    terminal(world)
    first = sweep(world)
    assert len(implements(api)) == 1  # no re-dispatch
    assert first["suppressed"] == ["acme/app#7"]
    assert {t["ref"]: t["decision"] for t in first["trace"]} == {
        "acme/app#7": "suppressed"
    }
    assert api.fake.card("acme", 1, "acme/app", 7)["status"] == "Todo"  # no claim
    assert first["suppressed_implement_repeats"] == 0  # the seed poll
    assert record(api)["fingerprint"] == {
        "updated_at": "2026-01-01T00:00:00Z",
        "labels": ["P1", "autop"],
        "latest_comment": record(api)["fingerprint"]["latest_comment"],
        "pr_present": False,
        "remote_branch_sha": SHA,
    }
    sweep(world)
    third = sweep(world)
    assert len(implements(api)) == 1
    assert third["suppressed_implement_repeats"] == 2
    assert world.counter(COUNTER) == 1  # suppression charges nothing


def _comment(api):
    api.fake.comments.setdefault(("acme/app", 7), []).append(
        {"id": 999, "body": "try again", "user": {"login": "bob"}}
    )
    api.fake.issues[("acme/app", 7)]["updated_at"] = "2026-01-01T00:05:00Z"


def _label(api):
    api.fake.issues[("acme/app", 7)]["labels"].append({"name": "docs"})
    api.fake.issues[("acme/app", 7)]["updated_at"] = "2026-01-01T00:05:00Z"


def _push(api):
    api.fake.branch_heads[("acme/app", BRANCH)] = MOVED


def _pr(api):
    api.fake.add_pull("acme/app", 30, sha=SHA, ref=BRANCH, draft=True, labels=())


def _comment_same_second(api):
    # A different latest comment re-arms even when `updatedAt` did not move.
    api.fake.comments.setdefault(("acme/app", 7), []).append(
        {"id": 998, "body": "same second", "user": {"login": "bob"}}
    )


CHANGES = [_comment, _label, _push, _pr, _comment_same_second]
IDS = ("comment", "label", "push", "pr-presence", "same-second-comment")


@pytest.mark.parametrize("change", CHANGES, ids=IDS)
def test_any_change_after_the_baseline_re_arms(world, api, change):
    terminal(world)
    sweep(world)
    assert len(implements(api)) == 1
    change(api)
    report = sweep(world)
    assert len(implements(api)) == 2, report["notes"]
    assert implements(api)[-1]["state"] == "queued"
    assert world.counter(COUNTER) == 0 and record(api) == {}


@pytest.mark.parametrize("change", [_comment, _label, _push, _pr], ids=IDS[:4])
def test_a_change_before_the_first_sweep_is_never_the_baseline(world, api, change):
    terminal(world)
    change(api)
    if change in (_comment, _label):
        api.fake.issues[("acme/app", 7)]["updated_at"] = "2099-01-01T00:00:00Z"
    sweep(world)
    assert len(implements(api)) == 2
    assert world.counter(COUNTER) == 0 and record(api) == {}


def test_unreadable_evidence_fails_open_and_keeps_the_sequence(world, api, monkeypatch):
    from atc.github import reads

    terminal(world)
    sweep(world)
    monkeypatch.setattr(reads, "branch_head", lambda *a, **k: None)
    sweep(world)
    assert len(implements(api)) == 2
    # An unavailable read is no proof of new input: nothing is re-armed.
    assert world.counter(COUNTER) == 1
    assert record(api)["fingerprint"]


def test_a_newer_different_result_drops_the_record_but_not_the_sequence(world, api):
    terminal(world)
    terminal(world, {"run": run(False, result="it broke"), "branch": BRANCH})
    sweep(world)
    assert len(implements(api)) == 3
    assert record(api) == {}
    assert world.counter(COUNTER) == 1


def test_the_pick_waits_while_the_terminal_hand_off_is_in_flight(world, api):
    job = terminal(world, hand_off=False)
    # The report runs its actions promptly; hold one back as still queued.
    api.db.execute(
        "UPDATE plane_actions SET state = 'pending', not_before = "
        "CURRENT_TIMESTAMP + INTERVAL '1 hour' WHERE job_id = %s AND kind = 'card'",
        (job["job_id"],),
    )
    report = sweep(world)
    assert len(implements(api)) == 1
    assert suppression.HANDOFF_PENDING in report["notes"]
    assert "fingerprint" not in record(api)


def test_pr_presence_needs_a_complete_snapshot():
    card = {
        "number": 7,
        "repo": "acme/app",
        "labels": {"P1"},
        "labels_complete": True,
        "updated_at": "2026-01-01T00:00:00Z",
        "latest_comment": "",
        "prs_complete": True,
    }
    rows = {"acme/app": [{"state": "OPEN", "headRefName": BRANCH}]}
    assert suppression.issue_state(card, rows, True)["pr_present"] is True
    assert suppression.issue_state(card, {"acme/app": []}, True)["pr_present"] is False
    for state in (
        suppression.issue_state(card, rows, False),
        suppression.issue_state({**card, "prs_complete": False}, rows, True),
        suppression.issue_state(card, {}, True),
        suppression.issue_state({**card, "labels_complete": False}, rows, True),
        suppression.issue_state({**card, "latest_comment": None}, rows, True),
        suppression.issue_state({**card, "updated_at": "yesterday"}, rows, True),
    ):
        assert suppression.issue_fingerprint(state) is None


# ── the cap and the coalesced incident (1d78186) ─────────────────────────────


def test_the_unchanged_cap_stops_before_another_agent_and_coalesces(world, api):
    for _ in range(3):
        terminal(world, unchanged(local=None))
    assert world.counter(COUNTER) == 3
    stopped = world.create("implement", issue=7)
    assert (stopped["state"], stopped["note"]) == (
        "needs_human",
        suppression.UNCHANGED_CAP_NOTE,
    )
    assert stopped["incident_count"] == 1
    assert world.runner.claim().json()["job"] is None
    again = world.create("implement", issue=7)
    assert again["id"] == stopped["id"] and again["incident_count"] == 2
    capped = [j for j in implements(api) if j["note"] == suppression.UNCHANGED_CAP_NOTE]
    assert len(capped) == 1
    # A capped stop is itself an unchanged terminal: a record stays valid.
    assert suppression.terminal_unchanged("needs_human", capped[0]["note"])


def test_the_direct_p0_path_is_not_capped(world, api):
    for _ in range(3):
        terminal(world, unchanged(local=None))
    svc = api.app.state.services
    project = WorkspaceStore(api.db, world.workspace_id).project(world.project)
    job = implement.build_job(svc, project, APP["id"], 7, "P0", direct=True)
    assert job.packet["direct"] is True
    assert followups.create(svc, project, job).state == "queued"


def test_a_proven_change_re_arms_the_cap(world, api):
    for _ in range(2):
        terminal(world, unchanged(local=None))
    terminal(world)
    assert world.counter(COUNTER) == 3
    sweep(world)  # seeds
    _push(api)
    sweep(world)
    assert world.counter(COUNTER) == 0
    assert implements(api)[-1]["state"] == "queued"
