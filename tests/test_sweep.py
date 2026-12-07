"""The board sweep and the scheduler against the fake GitHub: pick and claim
within the project's slots, blockers, the Ready-for-Review backstop, merged
cards, stale PRs, stranded drafts, epic finalize, ownership re-verification,
reconciliation of `reconciling` jobs, retros, and retention."""

from __future__ import annotations

import contextlib
import copy
import datetime as dt
import logging
import time
from concurrent.futures import ThreadPoolExecutor

import httpx
import pytest

from atc import scheduler
from atc.api import runner_v1
from atc.flows import epic_findings, reconcile, release_ready
from atc.flows import sweep as sweeps
from atc.github import queries
from atc.github.client import GitHubError, GitHubUnavailable
from atc.store import WorkspaceStore, counters, intake
from tests.conftest import requires_db
from tests.world import ACME, APP, CONTROL, SHA, World, run

pytestmark = requires_db

MOVED = "e" * 40
SCHEDULED = {
    "agents": {"flows": {"pr_review": {"runtime": "claude"}}},
    "scheduler": {"poll_minutes": 15, "max_agents": 1},
}
API_REPO = {
    "id": 8811,
    "full_name": "acme/api",
    "private": True,
    "node_id": "R_api",
    "default_branch": "main",
}
WEB_REPO = {
    "id": 8812,
    "full_name": "acme/web",
    "private": True,
    "node_id": "R_web",
    "default_branch": "main",
}


@pytest.fixture(autouse=True)
def fast_poll(monkeypatch):
    monkeypatch.setattr(runner_v1, "CLAIM_POLL_SECONDS", 0.05)


def issue(number, *labels, state="open", body="x", title="x", autop=True):
    return {
        "number": number,
        "state": state,
        "body": body,
        "title": title,
        # Every board card here opts in to Autop; `autop=False` is a
        # person's own card.
        "labels": [{"name": n} for n in dict.fromkeys((*labels, *("autop",) * autop))],
        "node_id": f"I_{number}",
    }


def jobs(api, kind=None):
    with api.db.transaction() as conn:
        rows = conn.execute(
            "SELECT kind, target, state, packet FROM jobs ORDER BY created_at"
        ).fetchall()
    return [dict(r) for r in rows if kind is None or r["kind"] == kind]


def run_sweep(world):
    svc = world.api.app.state.services
    project = WorkspaceStore(world.api.db, world.workspace_id).project(world.project)
    report = sweeps.run(svc, project)
    world.run_actions()
    return report


def test_removed_refusal_text_gets_the_generic_explanation():
    refusal = "epic-base: direct story blocks a sibling in another repository"
    explanation = sweeps.Sweep._epic_base_explanation(refusal)
    assert refusal in explanation
    assert "Correct the epic relationship" in explanation
    assert "Remove the cross-repository blocker" not in explanation


@pytest.fixture
def world(api):
    return World(api, SCHEDULED)


def _release_ready_family(
    api, *, labelled=False, with_pull=True, sibling_status: str | None = None
):
    world = World(api, SCHEDULED)
    fake = api.fake
    epic = issue(1, "epic", body="Direct repositories: acme/app")
    epic["repository_url"] = "https://api.github.test/repos/acme/control"
    labels = ("P1", "release-ready") if labelled else ("P1",)
    story = issue(2, *labels)
    fake.issues[("acme/control", 1)] = epic
    fake.issues[("acme/app", 2)] = story
    fake.parents[("acme/app", 2)] = epic
    fake.subs[("acme/control", 1)] = [{"number": 2, "state": "open"}]
    fake.add_card("acme", 1, "acme/control", 1, status="Todo")
    fake.add_card("acme", 1, "acme/app", 2, status="Ready for Review")
    if sibling_status is not None:
        sibling = issue(3, "P1", body="Blocked-by: #2")
        fake.issues[("acme/app", 3)] = sibling
        fake.add_card("acme", 1, "acme/app", 3, status=sibling_status)
    if with_pull:
        pull = fake.add_pull("acme/app", 20, sha=SHA, ref="feat/issue-2", labels=())
        pull["closes"] = [2]
        fake.reviews[("acme/app", 20)] = [
            {
                "state": "APPROVED",
                "user": {"login": "autop-reviewer[bot]"},
                "commit_id": SHA,
            }
        ]
    return world


def _ready_label_writes(fake):
    return [
        write
        for write in fake.writes
        if write["what"] == "labels"
        and write["repo"] == "acme/app"
        and write["number"] == 2
        and "release-ready" in write["body"].get("labels", [])
    ]


@pytest.fixture
def two_repository_release_ready_epic(api):
    world = World(api, SCHEDULED, extra_repos=(API_REPO, WEB_REPO))
    fake = api.fake
    epic = issue(
        1,
        "epic",
        body="Direct repositories: acme/api, acme/web",
    )
    epic["repository_url"] = "https://api.github.test/repos/acme/control"
    blocker = issue(2, "P1")
    blocker["repository_url"] = "https://api.github.test/repos/acme/api"
    sibling = issue(3, "P1", body="Blocked-by: acme/api#2")
    sibling["repository_url"] = "https://api.github.test/repos/acme/web"
    fake.issues[("acme/control", 1)] = epic
    fake.issues[("acme/api", 2)] = blocker
    fake.issues[("acme/web", 3)] = sibling
    fake.parents[("acme/api", 2)] = epic
    fake.parents[("acme/web", 3)] = epic
    fake.subs[("acme/control", 1)] = [blocker, sibling]
    fake.add_card("acme", 1, "acme/control", 1, status="Todo")
    fake.add_card("acme", 1, "acme/api", 2, status="Ready for Review")
    fake.add_card("acme", 1, "acme/web", 3, status="Todo")
    pull = fake.add_pull("acme/api", 20, sha=SHA, ref="feat/issue-2", labels=())
    pull["closes"] = [2]
    fake.reviews[("acme/api", 20)] = [
        {
            "state": "APPROVED",
            "user": {"login": "autop-reviewer[bot]"},
            "commit_id": SHA,
        }
    ]
    return world


def test_sweep_labels_approved_direct_story_once(api, monkeypatch):
    world = _release_ready_family(api)
    calls = []
    detail = release_ready.targetmerge.detail

    def counted(*args, **kwargs):
        calls.append((args[2], args[3]))
        return detail(*args, **kwargs)

    monkeypatch.setattr(release_ready.targetmerge, "detail", counted)
    report = run_sweep(world)
    assert calls == [("acme/app", 20)]
    assert (
        _ready_label_writes(api.fake) and "acme/app#2: release-ready" in report["notes"]
    )
    assert {x["name"] for x in api.fake.issues[("acme/app", 2)]["labels"]} >= {
        "release-ready"
    }

    run_sweep(world)
    assert calls == [("acme/app", 20)]  # labelled stories cost no detail read
    assert len(_ready_label_writes(api.fake)) == 1


def test_sweep_skips_label_when_detail_unreadable(api, monkeypatch):
    world = _release_ready_family(api)
    monkeypatch.setattr(release_ready.targetmerge, "detail", lambda *_a, **_k: None)
    report = run_sweep(world)
    assert _ready_label_writes(api.fake) == []
    assert "acme/app#2: release-ready check unreadable" in report["notes"]


def test_sweep_skips_approved_pr_targeting_non_default_branch(api):
    world = _release_ready_family(api)
    api.fake.pulls[("acme/app", 20)]["base"]["ref"] = "develop"

    run_sweep(world)

    assert _ready_label_writes(api.fake) == []
    assert "release-ready" not in {
        label["name"] for label in api.fake.issues[("acme/app", 2)]["labels"]
    }


@pytest.mark.parametrize("still_approved", [True, False])
def test_sweep_reapplies_removed_label_only_while_approved(api, still_approved):
    world = _release_ready_family(api)
    run_sweep(world)
    assert len(_ready_label_writes(api.fake)) == 1
    with api.db.transaction() as conn:
        original = conn.execute(
            "SELECT id, state FROM plane_actions WHERE dedup_key LIKE 'release-ready:%'"
        ).fetchone()
    assert original["state"] == "done"

    story = api.fake.issues[("acme/app", 2)]
    story["labels"] = [x for x in story["labels"] if x["name"] != "release-ready"]
    if not still_approved:
        api.fake.reviews[("acme/app", 20)][0]["state"] = "CHANGES_REQUESTED"

    run_sweep(world)
    assert ("release-ready" in {x["name"] for x in story["labels"]}) is still_approved
    assert len(_ready_label_writes(api.fake)) == 1 + int(still_approved)
    with api.db.transaction() as conn:
        rows = conn.execute(
            "SELECT id, state FROM plane_actions WHERE dedup_key LIKE 'release-ready:%'"
        ).fetchall()
    assert rows == [original]  # reuse the completed action for the unchanged head

    run_sweep(world)
    assert len(_ready_label_writes(api.fake)) == 1 + int(still_approved)


def test_sweep_cross_repository_pr_number_collision(
    api, two_repository_release_ready_epic
):
    world = two_repository_release_ready_epic
    fake = api.fake
    unrelated = fake.pulls[("acme/api", 20)]
    unrelated["closes"] = []
    unrelated["head"]["ref"] = "feat/unrelated"
    linked = fake.add_pull("acme/web", 20, sha=SHA, ref="feat/cross-repo", labels=())
    linked["closes"] = ["acme/api#2"]

    run_sweep(world)
    story = fake.issues[("acme/api", 2)]
    assert "release-ready" not in {x["name"] for x in story["labels"]}
    assert fake.card("acme", 1, "acme/web", 3)["status"] == "Blocked"

    fake.reviews[("acme/web", 20)] = copy.deepcopy(fake.reviews[("acme/api", 20)])
    run_sweep(world)
    assert "release-ready" in {x["name"] for x in story["labels"]}


def test_sweep_picks_sibling_of_release_ready_blocker(
    api, monkeypatch, two_repository_release_ready_epic
):
    world = two_repository_release_ready_epic
    dispatched = []

    def record_dispatch(_sweep, picks):
        dispatched.append(picks)

    monkeypatch.setattr(sweeps.Sweep, "_dispatch_picks", record_dispatch)

    first = run_sweep(world)
    assert dispatched == [[]]
    assert "acme/web#3" not in first["unblocked"]
    assert api.fake.card("acme", 1, "acme/web", 3)["status"] == "Blocked"
    assert {x["name"] for x in api.fake.issues[("acme/api", 2)]["labels"]} >= {
        "release-ready"
    }

    second = run_sweep(world)
    assert "acme/web#3" in second["unblocked"]
    assert [pick[1:5] for pick in dispatched[1]] == [
        ("acme/web", 3, "P1", "acme/control#1")
    ]


def test_sweep_clears_label_without_open_pr(api):
    world = _release_ready_family(api, labelled=True, with_pull=False)
    run_sweep(world)
    writes = [
        write
        for write in api.fake.writes
        if write["what"] == "unlabel"
        and write["repo"] == "acme/app"
        and write["number"] == 2
    ]
    assert len(writes) == 1 and writes[0]["body"] == {"label": "release-ready"}
    assert "release-ready" not in {
        x["name"] for x in api.fake.issues[("acme/app", 2)]["labels"]
    }


def test_deploy_gate_counts_ready_blocker_of_epic_as_open(api):
    world = _release_ready_family(api, labelled=True)
    epic = api.fake.issues[("acme/control", 1)]
    epic["body"] += "\nBlocked-by: acme/app#9"
    api.fake.issues[("acme/app", 9)] = issue(9, "release-ready")
    run_sweep(world)
    statuses = [
        status
        for status in api.fake.statuses[("acme/app", SHA)]
        if status["context"] == "Autop / deploy-blockers"
    ]
    assert len(statuses) == 1
    assert statuses[0]["state"] == "pending"
    assert "acme/app#9" in statuses[0]["description"]


def test_the_top_priority_todo_card_is_claimed_and_implemented(world, api):
    fake = api.fake
    fake.issues[("acme/app", 1)] = issue(1, "P2")
    fake.issues[("acme/app", 2)] = issue(2, "P0")
    fake.add_card("acme", 1, "acme/app", 1, status="Todo")
    fake.add_card("acme", 1, "acme/app", 2, status="Todo")
    report = run_sweep(world)
    assert report["state"] == "succeeded"
    assert [j["target"] for j in jobs(api, "implement")] == ["acme/app#2"]
    assert fake.card("acme", 1, "acme/app", 2)["status"] == "In Progress"
    assert fake.card("acme", 1, "acme/app", 1)["status"] == "Todo"  # one slot
    trace = {t["ref"]: t["decision"] for t in report["trace"]}
    assert trace == {"acme/app#2": "picked", "acme/app#1": "deferred"}
    # The live implement job fills the slot: the next sweep picks nothing.
    run_sweep(world)
    assert len(jobs(api, "implement")) == 1


def test_a_todo_card_without_the_autop_label_is_never_claimed(world, api):
    """example-co/support-manual#11: a person's unlabelled issue dragged to
    Todo was claimed and implemented; the label is the opt-in."""
    fake = api.fake
    fake.issues[("acme/app", 1)] = issue(1, "P0", autop=False)
    fake.issues[("acme/app", 2)] = issue(2, "P2")
    fake.add_card("acme", 1, "acme/app", 1, status="Todo")
    fake.add_card("acme", 1, "acme/app", 2, status="Todo")
    report = run_sweep(world)
    assert [j["target"] for j in jobs(api, "implement")] == ["acme/app#2"]
    assert fake.card("acme", 1, "acme/app", 1)["status"] == "Todo"
    trace = {t["ref"]: (t["decision"], t["reason"]) for t in report["trace"]}
    assert trace["acme/app#1"] == ("skipped", "no autop label")


def test_a_retro_proposal_card_waits_for_its_triage(world, api):
    """Constitution V: a proposal the board add put in Todo is not started
    until a person gives it a priority."""
    fake = api.fake
    fake.issues[("acme/app", 3)] = issue(3, "retro-proposal", "autop")
    fake.add_card("acme", 1, "acme/app", 3, status="Todo")
    report = run_sweep(world)
    assert jobs(api, "implement") == []
    assert fake.card("acme", 1, "acme/app", 3)["status"] == "Todo"
    (row,) = [t for t in report["trace"] if t["ref"] == "acme/app#3"]
    assert row["reason"] == "retro-proposal awaiting triage (no priority label)"
    fake.issues[("acme/app", 3)] = issue(3, "retro-proposal", "autop", "P2")
    run_sweep(world)
    assert [j["target"] for j in jobs(api, "implement")] == ["acme/app#3"]


def test_a_pick_whose_live_issue_is_held_creates_no_job(world, api, monkeypatch):
    """Spec 026 S2.2 / FR-008: the sweep picks from its board snapshot; a hold
    added before the builder's live issue read refuses the pick (a trace, no
    claim or job), like the console re-run and the P0 intake path."""
    fake = api.fake
    fake.issues[("acme/app", 2)] = issue(2, "P0")
    fake.add_card("acme", 1, "acme/app", 2, status="Todo")
    gh = api.app.state.services.github
    read = gh.request

    def labelled_live(method, path, **kw):
        if method == "GET" and path == "/repos/acme/app/issues/2":
            fake.issues[("acme/app", 2)] = issue(2, "P0", "needs-human")
        return read(method, path, **kw)

    monkeypatch.setattr(gh, "request", labelled_live)
    report = run_sweep(world)
    assert report["state"] == "succeeded"
    assert fake.card("acme", 1, "acme/app", 2)["status"] == "Todo"
    assert {t["ref"]: (t["decision"], t["reason"]) for t in report["trace"]} == {
        "acme/app#2": (
            "refused",
            "#2 carries the needs-human label — remove it and return the card "
            "to Todo before re-running",
        )
    }
    assert (
        "implement 2 refused: #2 carries the needs-human label — remove it and "
        "return the card to Todo before re-running" in report["notes"]
    )
    assert jobs(api, "implement") == []


def test_open_blockers_block_todo_and_closing_them_unblocks(world, api):
    fake = api.fake
    fake.issues[("acme/app", 5)] = issue(5, "P1", body="Blocked-by: #6")
    fake.issues[("acme/app", 6)] = issue(6, "P3", "human-task")
    fake.add_card("acme", 1, "acme/app", 5, status="Todo")
    run_sweep(world)
    assert fake.card("acme", 1, "acme/app", 5)["status"] == "Blocked"
    assert jobs(api, "implement") == []
    fake.issues[("acme/app", 6)]["state"] = "closed"
    run_sweep(world)
    # Unblocked this sweep and picked in the same sweep (the core's view).
    assert fake.card("acme", 1, "acme/app", 5)["status"] == "In Progress"
    assert [j["target"] for j in jobs(api, "implement")] == ["acme/app#5"]


def test_a_deleted_blocker_does_not_hold_other_cards(world, api):
    """A `Blocked-by:` naming a deleted issue is GitHub's NOT_FOUND for its
    alias alone: the other Blocked cards still see their closed blockers."""
    fake = api.fake
    fake.issues[("acme/app", 5)] = issue(5, "P1", body="Blocked-by: #6")
    fake.issues[("acme/app", 6)] = issue(6, "P3", state="closed")
    fake.issues[("acme/app", 7)] = issue(7, "P1", body="Blocked-by: #8")
    fake.add_card("acme", 1, "acme/app", 5, status="Blocked")
    fake.add_card("acme", 1, "acme/app", 7, status="Blocked")
    run_sweep(world)
    assert fake.card("acme", 1, "acme/app", 5)["status"] != "Blocked"
    assert fake.card("acme", 1, "acme/app", 7)["status"] == "Blocked"


def test_a_freeform_blocked_card_does_not_acquire_human_label(world, api):
    fake = api.fake
    fake.issues[("acme/app", 5)] = issue(5, "P1", body="waiting on legal")
    fake.add_card("acme", 1, "acme/app", 5, status="Blocked")
    run_sweep(world)
    run_sweep(world)
    explanations = [
        c
        for c in fake.comments.get(("acme/app", 5), [])
        if "Blocked-card policy" in c["body"]
    ]
    assert explanations == []
    assert {"name": "needs-human"} not in fake.issues[("acme/app", 5)]["labels"]
    assert fake.card("acme", 1, "acme/app", 5)["status"] == "Blocked"


def test_handed_off_blocked_card_is_not_escalated_as_freeform(world, api):
    """Spec 026 S1.3: the needs-human card an unverified-hold ending handed
    off stays Blocked without a freeform escalation; a card a person moved
    to Blocked without a blocker or a label is also preserved without escalation."""
    fake = api.fake
    fake.issues[("acme/app", 5)] = issue(5, "P1")
    fake.add_card("acme", 1, "acme/app", 5, status="In Progress")
    job = world.job("implement", issue=5)
    blocked = run(
        False,
        subtype="implementation_blocked",
        result="could not verify implementation holds",
        headline="gh auth failed",
    )
    world.report(job, {"run": blocked, "head_sha": SHA}, "fail")
    world.run_actions()
    assert {"name": "needs-human"} in fake.issues[("acme/app", 5)]["labels"]
    assert fake.card("acme", 1, "acme/app", 5)["status"] == "Blocked"
    fake.issues[("acme/app", 6)] = issue(6, "P1", body="waiting on legal")
    fake.add_card("acme", 1, "acme/app", 6, status="Blocked")
    run_sweep(world)

    def freeform(number):
        return [
            c
            for c in fake.comments.get(("acme/app", number), [])
            if "Blocked-card policy" in c["body"]
        ]

    assert not freeform(5)
    assert len(fake.comments[("acme/app", 5)]) == 1
    assert fake.card("acme", 1, "acme/app", 5)["status"] == "Blocked"
    assert not freeform(6)
    assert {"name": "needs-human"} not in fake.issues[("acme/app", 6)]["labels"]


def test_a_blocked_card_whose_blockers_were_removed_is_released(world, api):
    """atc#10: a person removed the native blockers ATC had blocked the card
    on; the card goes back to Todo (and is picked), never needs-human."""
    fake = api.fake
    fake.issues[("acme/app", 5)] = issue(5, "P1", body="re-scoped")
    fake.add_card("acme", 1, "acme/app", 5, status="Blocked")
    fake.timelines[("acme/app", 5)] = [
        {"event": "blocked_by_added"},
        {"event": "blocked_by_removed"},
    ]
    run_sweep(world)
    assert fake.card("acme", 1, "acme/app", 5)["status"] == "In Progress"
    assert {"name": "needs-human"} not in fake.issues[("acme/app", 5)]["labels"]
    assert not any(
        "Blocked-card policy" in c["body"]
        for c in fake.comments.get(("acme/app", 5), [])
    )


def test_a_failed_blocker_read_does_not_escalate_a_blocked_card(world, api):
    fake = api.fake
    fake.issues[("acme/app", 5)] = issue(5, "P1", body="x")
    fake.add_card("acme", 1, "acme/app", 5, status="Blocked")
    real = fake._dependencies
    fake._dependencies = lambda *a, **k: httpx.Response(503, json={"message": "x"})
    try:
        run_sweep(world)
    finally:
        fake._dependencies = real
    assert fake.card("acme", 1, "acme/app", 5)["status"] == "Blocked"
    assert {"name": "needs-human"} not in fake.issues[("acme/app", 5)]["labels"]


def test_an_in_progress_card_with_a_ready_pr_moves_to_ready_for_review(world, api):
    fake = api.fake
    fake.issues[("acme/app", 7)] = issue(7, "P1")
    fake.add_card("acme", 1, "acme/app", 7, status="In Progress")
    pull = fake.add_pull("acme/app", 21, sha=SHA, ref="feat/issue-7")
    pull["closes"] = [7]
    api.db.execute(
        "INSERT INTO jobs (id, workspace_id, project_id, idempotency_key, kind, "
        "target, priority, state) VALUES (gen_random_uuid(), %s, %s, 'x', "
        "'implement', 'acme/app#7', 'P1', 'leased')",
        (world.workspace_id, world.project),
    )
    run_sweep(world)
    assert fake.card("acme", 1, "acme/app", 7)["status"] == "Ready for Review"


def test_a_card_whose_prs_all_merged_is_closed_and_done(world, api):
    fake = api.fake
    fake.issues[("acme/app", 7)] = issue(7, "P1")
    fake.add_card("acme", 1, "acme/app", 7, status="Ready for Review")
    pull = fake.add_pull("acme/app", 21, sha=SHA, ref="feat/issue-7", base="epic/x")
    pull.update(closes=[7], merged=True, state="closed")
    run_sweep(world)
    assert fake.issues[("acme/app", 7)]["state"] == "closed"
    assert fake.card("acme", 1, "acme/app", 7)["status"] == "Done"
    assert "merged via acme/app#21" in fake.comments[("acme/app", 7)][0]["body"]


def test_a_dirty_autop_pr_gets_a_conflict_fix(world, api):
    fake = api.fake
    pull = fake.add_pull("acme/app", 30, sha=SHA, ref="feat/issue-9")
    pull["merge_state"] = "DIRTY"
    other = fake.add_pull("acme/app", 31, sha=SHA, ref="feat/y", labels=())
    other["merge_state"] = "DIRTY"
    report = run_sweep(world)
    assert [j["target"] for j in jobs(api, "conflict_fix")] == ["acme/app#30"]
    assert "acme/app#31: not autop-labeled" in report["notes"]


def test_a_dirty_pr_whose_branch_is_busy_waits_for_the_next_sweep(world, api):
    pull = api.fake.add_pull("acme/app", 30, sha=SHA, ref="feat/issue-9")
    pull["merge_state"] = "DIRTY"
    api.db.execute(
        "INSERT INTO jobs (id, workspace_id, project_id, idempotency_key, kind, "
        "target, priority, state, repo_id, mutating, packet) VALUES "
        "(gen_random_uuid(), %s, %s, 'x', 'address_review', 'acme/app#30', 'P1', "
        "'leased', %s, true, '{\"branch\": \"feat/issue-9\"}')",
        (world.workspace_id, world.project, APP["id"]),
    )
    report = run_sweep(world)
    assert jobs(api, "conflict_fix") == []
    assert (
        "conflict_fix 30 refused: a live address_review job holds feat/issue-9"
        in report["notes"]
    )
    api.db.execute("UPDATE jobs SET state = 'succeeded' WHERE kind = 'address_review'")
    run_sweep(world)
    assert [j["target"] for j in jobs(api, "conflict_fix")] == ["acme/app#30"]


def test_a_stranded_coder_draft_gets_its_pre_review(api):
    fake = api.fake
    world = World(
        api,
        {
            **SCHEDULED,
            "agents": {
                "flows": {
                    "pr_review": {"runtime": "claude"},
                    "pre_review": {"runtime": "codex", "model": "gpt-5.6-sol"},
                }
            },
        },
    )
    draft = fake.add_pull("acme/app", 40, sha=SHA, ref="feat/issue-3", draft=True)
    draft.update(
        author={"login": "autop-coder", "__typename": "Bot"},
        created_at="2026-01-01T00:00:00Z",
    )
    run_sweep(world)
    assert [j["target"] for j in jobs(api, "pre_review")] == ["acme/app#40"]


def test_a_live_pr_job_covers_its_in_progress_card(world, api):
    """C25 (atc#7): under draft-first the card stays In Progress while its
    draft is pre-reviewed in the same worktree; an implement picked beside
    that job was abandoned on the busy tree and escalated as needs-human."""
    fake = api.fake
    fake.issues[("acme/app", 3)] = issue(3, "P1")
    fake.add_card("acme", 1, "acme/app", 3, status="In Progress")
    draft = fake.add_pull("acme/app", 40, sha=SHA, ref="feat/issue-3", draft=True)
    draft["closes"] = [3]
    world.create("pr_review", pr=40)  # any live job on the card's open PR
    report = run_sweep(world)
    assert jobs(api, "implement") == []
    trace = {t["ref"]: t["reason"] for t in report["trace"]}
    assert trace["acme/app#3"] == "already being worked (lock held)"
    # An unlinked draft (no closing reference) is matched by its head branch.
    draft["closes"] = []
    report = run_sweep(world)
    assert jobs(api, "implement") == []
    trace = {t["ref"]: t["reason"] for t in report["trace"]}
    assert trace["acme/app#3"] == "already being worked (lock held)"
    # Once the PR job is gone the card is pickable again.
    api.db.execute("UPDATE jobs SET state = 'succeeded' WHERE kind = 'pr_review'")
    run_sweep(world)
    assert [j["target"] for j in jobs(api, "implement")] == ["acme/app#3"]


def _escalations(api, reason):
    with api.db.transaction() as conn:
        rows = conn.execute(
            "SELECT scope, status, evidence FROM escalations WHERE reason = %s",
            (reason,),
        ).fetchall()
    return {r["scope"]: (r["status"], r["evidence"]["reason"]) for r in rows}


def test_a_persons_draft_behind_a_ready_card_needs_a_human(world, api):
    """C30 (atc PR #29): nothing automatic moves a person's draft whose card is
    Ready for Review; the console lists it until the draft is marked ready."""
    from atc.flows.boardrules import HUMAN_DRAFT_REASON

    fake = api.fake
    fake.issues[("acme/app", 18)] = issue(18, "P1")
    fake.add_card("acme", 1, "acme/app", 18, status="Ready for Review")
    draft = fake.add_pull("acme/app", 29, sha=SHA, ref="feat/issue-18", draft=True)
    draft.update(author={"login": "example-user", "__typename": "User"})
    coder = fake.add_pull("acme/app", 30, sha=SHA, ref="feat/issue-19", draft=True)
    coder.update(author={"login": "autop-coder", "__typename": "Bot"})
    fake.issues[("acme/app", 19)] = issue(19, "P1")
    fake.add_card("acme", 1, "acme/app", 19, status="Ready for Review")
    report = run_sweep(world)
    assert report["human_draft_holds"] == ["acme/app#29"]
    ((status, reason),) = _escalations(api, HUMAN_DRAFT_REASON).values()
    assert status == "open" and "mark the PR ready for review" in reason
    assert list(_escalations(api, HUMAN_DRAFT_REASON)) == ["pr:acme/app#29"]
    run_sweep(world)  # still a draft: one row, still open
    assert _escalations(api, HUMAN_DRAFT_REASON)["pr:acme/app#29"][0] == "open"
    draft["draft"] = False
    run_sweep(world)
    assert _escalations(api, HUMAN_DRAFT_REASON)["pr:acme/app#29"][0] == "resolved"
    assert not any(c for c in fake.comments.get(("acme/app", 29), []))


def test_an_epic_whose_sub_issues_all_closed_is_finalized(world, api):
    fake = api.fake
    fake.issues[("acme/app", 50)] = issue(
        50, "epic", body="Integration branch: `epic/x`"
    )
    fake.issues[("acme/app", 51)] = issue(51, "P1", state="closed")
    fake.subs[("acme/app", 50)] = [{"number": 51, "state": "closed"}]
    fake.branches.add(("acme/app", "epic/x"))
    fake.add_card("acme", 1, "acme/app", 50, status="Todo")
    run_sweep(world)
    (job,) = jobs(api, "epic_finalize")
    assert job["target"] == "acme/app#50" and job["packet"]["branch"] == "epic/x"
    assert isinstance(job["packet"]["epic_title"], str)
    assert isinstance(job["packet"]["epic_excerpt"], str)
    # An epic is never implemented directly.
    assert jobs(api, "implement") == []


def test_single_repo_finalize_waits_on_an_unfiled_finding(world, api):
    fake = api.fake
    fake.issues[("acme/app", 50)] = issue(
        50, "epic", body="Integration branch: `epic/x`"
    )
    fake.subs[("acme/app", 50)] = [{"number": 51, "state": "closed"}]
    fake.branches.add(("acme/app", "epic/x"))
    fake.add_card("acme", 1, "acme/app", 50, status="Todo")
    with api.db.transaction() as conn:
        counters.set_evidence(
            conn,
            world.workspace_id,
            world.project,
            epic_findings.record_key("acme/app#50"),
            {"findings": {"fp": {"repo": "acme/app", "issue": None}}},
        )
    report = run_sweep(world)
    assert jobs(api, "epic_finalize") == []
    assert (
        "acme/app#50: finalize of `acme/app` waits on 1 finding(s) being filed"
        in report["notes"]
    )


def test_an_unreadable_findings_record_builds_no_finalize(world, api):
    fake = api.fake
    fake.issues[("acme/app", 50)] = issue(
        50, "epic", body="Integration branch: `epic/x`"
    )
    fake.subs[("acme/app", 50)] = [{"number": 51, "state": "closed"}]
    fake.branches.add(("acme/app", "epic/x"))
    fake.add_card("acme", 1, "acme/app", 50, status="Todo")
    with api.db.transaction() as conn:
        counters.set_evidence(
            conn,
            world.workspace_id,
            world.project,
            epic_findings.record_key("acme/app#50"),
            {"findings": "unreadable"},
        )
    report = run_sweep(world)
    assert jobs(api, "epic_finalize") == []
    assert (
        "acme/app#50: finalize of `acme/app` waits — findings record unreadable"
        in report["notes"]
    )


def test_a_filed_open_finding_defers_finalize_as_before(world, api):
    fake = api.fake
    fake.issues[("acme/app", 50)] = issue(
        50, "epic", body="Integration branch: `epic/x`"
    )
    bug = issue(51, "bug", title="Open finding")
    fake.issues[("acme/app", 51)] = bug
    fake.subs[("acme/app", 50)] = [{"number": 51, "state": "open"}]
    fake.dependencies[("acme/app", 50)] = [{"id": 51}]
    fake.branches.add(("acme/app", "epic/x"))
    fake.add_card("acme", 1, "acme/app", 50, status="Todo")
    with api.db.transaction() as conn:
        counters.set_evidence(
            conn,
            world.workspace_id,
            world.project,
            epic_findings.record_key("acme/app#50"),
            {"findings": {"fp": {"repo": "acme/app", "issue": 51}}},
        )
    run_sweep(world)
    assert jobs(api, "epic_finalize") == []


def test_a_live_sub_issue_run_covers_its_whole_epic(world, api):
    fake = api.fake
    fake.issues[("acme/app", 60)] = issue(
        60, "epic", body="Integration branch: epic/lock-test"
    )
    fake.branches.add(("acme/app", "epic/lock-test"))
    for n in (61, 62):
        fake.issues[("acme/app", n)] = issue(n, "P1")
        fake.parents[("acme/app", n)] = fake.issues[("acme/app", 60)]
        fake.add_card("acme", 1, "acme/app", n, status="Todo")
    fake.subs[("acme/app", 60)] = [{"number": 61}, {"number": 62}]
    world.api.db.execute(
        "UPDATE projects SET config = jsonb_set(config, '{scheduler,max_agents}', '2')"
    )
    run_sweep(world)
    implemented = [j["target"] for j in jobs(api, "implement")]
    assert implemented == ["acme/app#61"]  # 62 waits for its sibling's lock
    assert jobs(api, "implement")[0]["packet"]["epic"] == "acme/app#60"


def test_a_low_graphql_budget_skips_the_sweep(world, api):
    api.fake.graphql_remaining = 10
    report = run_sweep(world)
    assert report["state"] == "skipped" and "rate-limited" in report["notes"]


# ── the scheduler ────────────────────────────────────────────────────────────


def _sweep_state(api, world):
    with api.db.transaction() as conn:
        row = conn.execute(
            "SELECT payload FROM project_runtime_state "
            "WHERE workspace_id = %s AND project_id = %s AND state_key = 'sweep'",
            (world.workspace_id, world.project),
        ).fetchone()
    return dict(row["payload"]) if row else None


def _sweep_run_count(api, world):
    with api.db.transaction() as conn:
        return conn.execute(
            "SELECT count(*) AS n FROM sweep_runs "
            "WHERE workspace_id = %s AND project_id = %s",
            (world.workspace_id, world.project),
        ).fetchone()["n"]


def test_sweep_now_runs_one_sweep_for_a_manual_only_project(api):
    world = World(api, {"scheduler": {"poll_minutes": 0}})
    world.runner.register(
        repos_ready=[APP["full_name"], CONTROL["full_name"]],
        runtimes_ready=["claude", "codex"],
    )
    api.fake.issues[("acme/app", 1)] = issue(1, "P1")
    api.fake.add_card("acme", 1, "acme/app", 1, status="Todo")
    svc = api.app.state.services

    assert scheduler.sweep_due(svc) is None
    assert _sweep_run_count(api, world) == 0
    scheduler.request_sweep(svc, world.workspace_id, world.project)
    report = scheduler.sweep_due(svc)
    assert report["state"] == "succeeded" and report["project"] == world.project
    assert _sweep_run_count(api, world) == 1
    assert [job["target"] for job in jobs(api, "implement")] == ["acme/app#1"]
    assert "requested" not in _sweep_state(api, world)
    for _ in range(10):
        assert scheduler.sweep_due(svc) is None
    assert _sweep_run_count(api, world) == 1


def test_a_request_during_a_running_sweep_runs_once_after_it(api):
    world = World(api, {"scheduler": {"poll_minutes": 0}})
    svc = api.app.state.services
    scheduler.request_sweep(svc, world.workspace_id, world.project)
    assert scheduler._acquire(svc, world.workspace_id, world.project, 0)

    scheduler.request_sweep(svc, world.workspace_id, world.project)
    assert scheduler.sweep_due(svc) is None
    assert _sweep_state(api, world)["requested"] is True
    scheduler._release(svc, world.workspace_id, world.project)
    assert scheduler.sweep_due(svc)["state"] == "succeeded"
    assert "requested" not in _sweep_state(api, world)
    assert _sweep_run_count(api, world) == 1


def test_two_ticks_that_selected_one_manual_request_acquire_it_only_once(api):
    world = World(api, {"scheduler": {"poll_minutes": 0}})
    svc = api.app.state.services
    scheduler.request_sweep(svc, world.workspace_id, world.project)
    first = scheduler._candidates(svc)[0]
    second = scheduler._candidates(svc)[0]

    assert scheduler._acquire(svc, world.workspace_id, world.project, first["poll"])
    scheduler._release(svc, world.workspace_id, world.project)
    assert not scheduler._acquire(
        svc, world.workspace_id, world.project, second["poll"]
    )
    assert "requested" not in _sweep_state(api, world)


def test_two_requests_before_a_tick_run_one_sweep(api):
    world = World(api, {"scheduler": {"poll_minutes": 0}})
    svc = api.app.state.services

    scheduler.request_sweep(svc, world.workspace_id, world.project)
    scheduler.request_sweep(svc, world.workspace_id, world.project)
    assert scheduler.sweep_due(svc)["state"] == "succeeded"
    assert scheduler.sweep_due(svc) is None
    assert _sweep_run_count(api, world) == 1
    assert "requested" not in _sweep_state(api, world)


def test_a_manual_only_project_is_announced_once_per_config_version(api, caplog):
    world = World(api, {"scheduler": {"poll_minutes": 0}})
    svc = api.app.state.services
    caplog.set_level(logging.INFO, logger="atc.scheduler")

    for _ in range(3):
        assert scheduler.sweep_due(svc) is None
    announcements = [
        r.message
        for r in caplog.records
        if r.name == "atc.scheduler" and r.message.startswith("automatic sweeps off")
    ]
    assert len(announcements) == 1
    assert world.project in announcements[0] and "(p)" in announcements[0]

    url = world.who.ws(f"/projects/{world.project}")
    response = world.who.patch(url, json={"config": {"scheduler": {"poll_minutes": 0}}})
    assert response.status_code == 200, response.text
    assert response.json()["config_version"] == 2
    assert scheduler.sweep_due(svc) is None
    announcements = [
        r.message
        for r in caplog.records
        if r.name == "atc.scheduler" and r.message.startswith("automatic sweeps off")
    ]
    assert len(announcements) == 2

    caplog.clear()
    response = world.who.patch(
        url, json={"config": {"scheduler": {"poll_minutes": 15}}}
    )
    assert response.status_code == 200, response.text
    assert scheduler.sweep_due(svc)["state"] == "succeeded"
    assert "automatic sweeps off" not in caplog.text


def test_the_scheduler_sweeps_a_due_project_then_waits_for_its_cadence(world, api):
    api.fake.issues[("acme/app", 1)] = issue(1, "P1")
    api.fake.add_card("acme", 1, "acme/app", 1, status="Todo")
    svc = api.app.state.services
    first = scheduler.sweep_due(svc)
    assert first["state"] == "succeeded" and first["project"] == world.project
    assert scheduler.sweep_due(svc) is None  # next one is 15 minutes out
    scheduler.request_sweep(svc, world.workspace_id, world.project)
    assert scheduler.sweep_due(svc)["state"] == "succeeded"
    sweeps_listed = world.who.get(
        world.who.ws(f"/projects/{world.project}/sweeps")
    ).json()
    assert len(sweeps_listed) == 2


def test_a_lost_ownership_pauses_the_project_instead_of_sweeping(world, api):
    api.fake.set_role("acme", "alice", "member")
    result = scheduler.sweep_due(api.app.state.services)
    assert result["state"] == "paused"
    project = world.who.get(world.who.ws(f"/projects/{world.project}")).json()
    assert (project["status"], project["paused_reason"]) == ("paused", "ownership_lost")


REVIEWER_INSTALLATION = 8812  # World's base installation + 2


def _control_rows(api, app):
    with api.db.transaction() as conn:
        return conn.execute(
            "SELECT count(*) AS n FROM installation_repos ir JOIN app_installations i "
            "ON i.installation_id = ir.installation_id WHERE i.app = %s "
            "AND ir.repo_id = %s",
            (app, CONTROL["id"]),
        ).fetchone()["n"]


def _assert_paused_for_coverage(world, api, result):
    assert result == {
        "project": world.project,
        "state": "paused",
        "notes": "control repository not covered",
    }
    project = world.who.get(world.who.ws(f"/projects/{world.project}")).json()
    assert (project["status"], project["paused_reason"]) == (
        "paused",
        "control_repo_uncovered",
    )
    with api.db.transaction() as conn:
        runs = conn.execute("SELECT count(*) AS n FROM sweep_runs").fetchone()["n"]
    assert runs == 0
    assert jobs(api) == []
    assert scheduler.sweep_due(api.app.state.services) is None  # no longer due


def test_sweep_due_pauses_a_project_whose_control_repo_lost_coverage_and_runs_nothing(
    world, api
):
    """Spec 032 US2 S2.6: GitHub removed the control repo from Reviewer's
    selection and no delivery reached the plane; the sweep re-reads coverage
    from GitHub after ownership, before the sweep runs."""
    api.fake.issues[("acme/app", 1)] = issue(1, "P1")
    api.fake.add_card("acme", 1, "acme/app", 1, status="Todo")
    api.fake.installations[REVIEWER_INSTALLATION].repos = [APP]  # GitHub only
    assert _control_rows(api, "reviewer") == 1
    _assert_paused_for_coverage(world, api, scheduler.sweep_due(api.app.state.services))
    assert _control_rows(api, "reviewer") == 0  # the stored facts followed


def test_sweep_due_records_an_installation_github_no_longer_knows_as_deleted(
    world, api
):
    svc = api.app.state.services
    del api.fake.installations[REVIEWER_INSTALLATION]
    svc.apps["reviewer"].forget(REVIEWER_INSTALLATION)  # its cached token expired
    _assert_paused_for_coverage(world, api, scheduler.sweep_due(svc))
    with api.db.transaction() as conn:
        status = conn.execute(
            "SELECT status FROM app_installations WHERE installation_id = %s",
            (REVIEWER_INSTALLATION,),
        ).fetchone()["status"]
    assert status == "deleted"


def test_sweep_due_refreshes_a_selection_that_left_all_repositories(world, api):
    """FR-008: Reviewer was installed on all repositories; GitHub switched
    it to selected ones without the control repo and the delivery was lost.
    The stale `all` must not keep the project covered."""
    api.fake.issues[("acme/app", 1)] = issue(1, "P1")
    api.fake.add_card("acme", 1, "acme/app", 1, status="Todo")
    with api.db.transaction() as conn:
        conn.execute(
            "UPDATE app_installations SET repository_selection = 'all' "
            "WHERE installation_id = %s",
            (REVIEWER_INSTALLATION,),
        )
    reviewer = api.fake.installations[REVIEWER_INSTALLATION]
    reviewer.selection, reviewer.repos = "selected", [APP]  # GitHub only
    _assert_paused_for_coverage(world, api, scheduler.sweep_due(api.app.state.services))
    with api.db.transaction() as conn:
        selection = conn.execute(
            "SELECT repository_selection FROM app_installations "
            "WHERE installation_id = %s",
            (REVIEWER_INSTALLATION,),
        ).fetchone()["repository_selection"]
    assert selection == "selected"
    assert _control_rows(api, "reviewer") == 0


def test_sweep_due_pauses_a_deleted_control_repo_under_all_repositories(world, api):
    """FR-008: all three Apps select all repositories; the control repo was
    deleted (or transferred) and the delivery was lost, so its organisation
    binding is stale. The re-read listings omit it: it is recorded absent and
    the project pauses. A later listing that names it clears the record."""
    api.fake.issues[("acme/app", 1)] = issue(1, "P1")
    api.fake.add_card("acme", 1, "acme/app", 1, status="Todo")
    base = REVIEWER_INSTALLATION - 2
    with api.db.transaction() as conn:
        conn.execute(
            "UPDATE app_installations SET repository_selection = 'all' "
            "WHERE installation_id = ANY(%s)",
            ([base, base + 1, base + 2],),
        )
    for offset in range(3):
        installation = api.fake.installations[base + offset]
        installation.selection, installation.repos = "all", [APP]  # GitHub only
    _assert_paused_for_coverage(world, api, scheduler.sweep_due(api.app.state.services))

    def absent():
        with api.db.transaction() as conn:
            return conn.execute(
                "SELECT absent_since IS NOT NULL AS absent FROM github_repos "
                "WHERE id = %s",
                (CONTROL["id"],),
            ).fetchone()["absent"]

    assert absent()
    with api.db.transaction() as conn:
        app_absent = conn.execute(
            "SELECT absent_since FROM github_repos WHERE id = %s", (APP["id"],)
        ).fetchone()["absent_since"]
    assert app_absent is None  # the listing named it
    reply = api.webhook(
        "reviewer",
        "installation_repositories",
        {
            "action": "added",
            "installation": {
                "id": REVIEWER_INSTALLATION,
                "account": ACME,
                "repository_selection": "all",
            },
            "repositories_added": [CONTROL],
            "repositories_removed": [],
        },
    )
    assert reply.status_code == 200, reply.text
    assert not absent()
    project = world.who.get(world.who.ws(f"/projects/{world.project}")).json()
    assert (project["status"], project["paused_reason"]) == ("active", None)


def _all_repositories(api):
    base = REVIEWER_INSTALLATION - 2
    with api.db.transaction() as conn:
        conn.execute(
            "UPDATE app_installations SET repository_selection = 'all' "
            "WHERE installation_id = ANY(%s)",
            ([base, base + 1, base + 2],),
        )
    for offset in range(3):
        installation = api.fake.installations[base + offset]
        installation.selection, installation.repos = "all", [APP, CONTROL]


def _assert_control_present_and_covered(world, api, result):
    assert result["state"] != "paused", result
    with api.db.transaction() as conn:
        absent = conn.execute(
            "SELECT absent_since FROM github_repos WHERE id = %s", (CONTROL["id"],)
        ).fetchone()["absent_since"]
    assert absent is None
    project = world.who.get(world.who.ws(f"/projects/{world.project}")).json()
    assert (project["status"], project["paused_reason"]) == ("active", None)


def test_an_earlier_all_repositories_listing_cannot_mark_a_later_named_repo_absent(
    world, api, monkeypatch
):
    """FR-008: the listings are read one after another. The control repo is
    created after the first all-repositories listing (which omits it) and
    before the others (which name it): it exists, and the project stays
    covered."""
    _all_repositories(api)
    read = queries.installation_repositories
    calls = []

    def sequential_read(apps, client, app, installation_id):
        calls.append(installation_id)
        repos = read(apps, client, app, installation_id)
        if len(calls) == 1:  # read before the control repo existed
            return [r for r in repos if r["id"] != CONTROL["id"]]
        return repos

    monkeypatch.setattr(queries, "installation_repositories", sequential_read)
    result = scheduler.sweep_due(api.app.state.services)
    assert len(calls) == 3
    _assert_control_present_and_covered(world, api, result)


def test_a_repo_a_delivery_wrote_after_the_listings_began_is_not_marked_absent(
    world, api, monkeypatch
):
    """FR-008: every all-repositories listing was read before the control
    repo reached the organisation; its delivery is handled before the
    refresh writes. The listings cannot prove it absent."""
    _all_repositories(api)
    read = queries.installation_repositories
    calls = []

    def racing_read(apps, client, app, installation_id):
        calls.append(installation_id)
        repos = read(apps, client, app, installation_id)
        if len(calls) == 3:  # the control repo is transferred in meanwhile
            reply = api.webhook(
                "atc",
                "repository",
                {
                    "action": "transferred",
                    "repository": {**CONTROL, "owner": ACME},
                    "installation": {"id": REVIEWER_INSTALLATION - 2},
                },
            )
            assert reply.status_code == 200, reply.text
        return [r for r in repos if r["id"] != CONTROL["id"]]

    monkeypatch.setattr(queries, "installation_repositories", racing_read)
    result = scheduler.sweep_due(api.app.state.services)
    assert len(calls) == 3
    _assert_control_present_and_covered(world, api, result)


def test_a_transfer_out_during_the_refresh_keeps_the_new_organisation(
    world, api, monkeypatch
):
    """Constitution I: the control repo is transferred to another
    organisation after the listings were read, and that delivery is handled
    before the refresh writes. The stale listing still names it; the refresh
    must not move it back, so the original organisation's project pauses."""
    other = {"id": 991, "login": "elsewhere", "type": "Organization"}
    api.fake.issues[("acme/app", 1)] = issue(1, "P1")
    api.fake.add_card("acme", 1, "acme/app", 1, status="Todo")
    read = queries.installation_repositories
    calls = []

    def racing_read(apps, client, app, installation_id):
        calls.append(installation_id)
        repos = read(apps, client, app, installation_id)
        if len(calls) == 3:  # every listing named it; now it leaves
            reply = api.webhook(
                "atc",
                "repository",
                {
                    "action": "transferred",
                    "repository": {
                        **CONTROL,
                        "full_name": "elsewhere/control",
                        "owner": other,
                    },
                    "installation": {"id": REVIEWER_INSTALLATION - 2},
                },
            )
            assert reply.status_code == 200, reply.text
        return repos

    monkeypatch.setattr(queries, "installation_repositories", racing_read)
    _assert_paused_for_coverage(world, api, scheduler.sweep_due(api.app.state.services))
    assert len(calls) == 3
    with api.db.transaction() as conn:
        row = conn.execute(
            "SELECT account_id, full_name FROM github_repos WHERE id = %s",
            (CONTROL["id"],),
        ).fetchone()
    assert (row["account_id"], row["full_name"]) == (other["id"], "elsewhere/control")
    assert _control_rows(api, "reviewer") == 0  # not linked to acme's install


def test_a_transfer_begun_before_the_refresh_fence_keeps_the_new_organisation(
    world, api, monkeypatch
):
    """Constitution I: the transfer's delivery transaction begins before the
    refresh takes its fence and writes the move only after every listing was
    read. The row is stamped when it is written, not when its transaction
    began, so the stale listings cannot move it back."""
    other = {"id": 992, "login": "faraway", "type": "Organization"}
    api.fake.issues[("acme/app", 1)] = issue(1, "P1")
    api.fake.add_card("acme", 1, "acme/app", 1, status="Todo")
    with api.db.transaction() as conn:
        intake.upsert_account(conn, other)

    def transfer():
        return api.webhook(
            "atc",
            "repository",
            {
                "action": "transferred",
                "repository": {
                    **CONTROL,
                    "full_name": "faraway/control",
                    "owner": other,
                },
                "installation": {"id": REVIEWER_INSTALLATION - 2},
            },
        )

    read = queries.installation_repositories
    calls = []
    with ThreadPoolExecutor(1) as pool, contextlib.ExitStack() as held:
        # The delivery records itself (its transaction has begun), then waits
        # on the account row before it moves the repository.
        lock = held.enter_context(api.db.transaction())
        lock.execute(
            "SELECT 1 FROM github_accounts WHERE id = %s FOR UPDATE", (other["id"],)
        )
        moved = pool.submit(transfer)
        _await_lock_waiter(api)

        def racing_read(apps, client, app, installation_id):
            calls.append(installation_id)
            repos = read(apps, client, app, installation_id)
            if len(calls) == 3:  # every listing named it; now the move lands
                held.close()
                assert moved.result(timeout=10).status_code == 200
            return repos

        monkeypatch.setattr(queries, "installation_repositories", racing_read)
        _assert_paused_for_coverage(
            world, api, scheduler.sweep_due(api.app.state.services)
        )
    assert len(calls) == 3
    with api.db.transaction() as conn:
        row = conn.execute(
            "SELECT account_id, full_name FROM github_repos WHERE id = %s",
            (CONTROL["id"],),
        ).fetchone()
    assert (row["account_id"], row["full_name"]) == (other["id"], "faraway/control")
    assert _control_rows(api, "reviewer") == 0


def test_a_deletion_during_the_refresh_records_the_control_repo_absent(
    world, api, monkeypatch
):
    """FR-008: all three Apps select all repositories and every fresh listing
    omits the control repo, whose `repository` *deleted* delivery is handled
    while the refresh reads. The delivery's row postdates the fence, so the
    refresh cannot mark it absent: the deletion records the absence itself,
    and the project pauses instead of sweeping."""
    api.fake.issues[("acme/app", 1)] = issue(1, "P1")
    api.fake.add_card("acme", 1, "acme/app", 1, status="Todo")
    _all_repositories(api)
    read = queries.installation_repositories
    calls = []

    def racing_read(apps, client, app, installation_id):
        calls.append(installation_id)
        repos = read(apps, client, app, installation_id)
        if len(calls) == 1:  # the control repo is deleted meanwhile
            reply = api.webhook(
                "atc",
                "repository",
                {
                    "action": "deleted",
                    "repository": {**CONTROL, "owner": ACME},
                    "installation": {"id": REVIEWER_INSTALLATION - 2},
                },
            )
            assert reply.json() == {"outcome": "applied"}
        return [r for r in repos if r["id"] != CONTROL["id"]]

    monkeypatch.setattr(queries, "installation_repositories", racing_read)
    _assert_paused_for_coverage(world, api, scheduler.sweep_due(api.app.state.services))
    assert len(calls) == 3
    with api.db.transaction() as conn:
        row = conn.execute(
            "SELECT archived, absent_since FROM github_repos WHERE id = %s",
            (CONTROL["id"],),
        ).fetchone()
    assert row["archived"] and row["absent_since"] is not None


def _await_lock_waiter(api) -> None:
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        with api.db.transaction() as conn:
            waiting = conn.execute(
                "SELECT count(*) AS n FROM pg_stat_activity "
                "WHERE datname = current_database() AND wait_event_type = 'Lock'"
            ).fetchone()["n"]
        if waiting:
            return
        time.sleep(0.02)
    raise AssertionError("the delivery never queued on the account row")


def _assert_held_unverified(world, api, result):
    assert result == {
        "project": world.project,
        "state": "skipped",
        "notes": "control repository coverage not verified",
    }
    with api.db.transaction() as conn:
        runs = conn.execute("SELECT count(*) AS n FROM sweep_runs").fetchone()["n"]
    assert runs == 0
    assert jobs(api) == []
    assert _control_rows(api, "reviewer") == 1  # stored facts untouched
    project = world.who.get(world.who.ws(f"/projects/{world.project}")).json()
    assert project["status"] == "active"


@pytest.mark.parametrize("status", [503, 0])
def test_an_unavailable_coverage_read_holds_the_sweep(world, api, monkeypatch, status):
    """FR-008: GitHub answers 503 (or the connection fails) on Reviewer's
    grant, and the removal of the control repo was a lost delivery. The
    stored facts are not proof of access: nothing is written, no sweep or
    job runs, and the next sweep reads again."""
    read = queries.installation_repositories

    def unavailable(apps, client, app, installation_id):
        if app == "reviewer":
            raise GitHubUnavailable(status, "GET /installation/repositories")
        return read(apps, client, app, installation_id)

    api.fake.issues[("acme/app", 1)] = issue(1, "P1")
    api.fake.add_card("acme", 1, "acme/app", 1, status="Todo")
    monkeypatch.setattr(queries, "installation_repositories", unavailable)
    api.fake.installations[REVIEWER_INSTALLATION].repos = [APP]  # GitHub only
    _assert_held_unverified(world, api, scheduler.sweep_due(api.app.state.services))
    monkeypatch.setattr(queries, "installation_repositories", read)
    scheduler.request_sweep(api.app.state.services, world.workspace_id, world.project)
    _assert_paused_for_coverage(world, api, scheduler.sweep_due(api.app.state.services))


def _revoke_cached_token(api, app, installation_id):
    """GitHub revokes the token the plane cached; the cache still holds it."""
    token = api.app.state.services.apps[app].installation_token(installation_id)
    del api.fake.inst_tokens[token.token]


def test_a_revoked_cached_token_is_revalidated_before_the_sweep(world, api):
    """FR-008: the cached Reviewer token was revoked and GitHub dropped the
    control repo without a delivery. The listing's 401 is not "unchanged":
    a freshly minted token re-reads the grant and the project pauses."""
    api.fake.issues[("acme/app", 1)] = issue(1, "P1")
    api.fake.add_card("acme", 1, "acme/app", 1, status="Todo")
    _revoke_cached_token(api, "reviewer", REVIEWER_INSTALLATION)
    api.fake.installations[REVIEWER_INSTALLATION].repos = [APP]  # GitHub only
    _assert_paused_for_coverage(world, api, scheduler.sweep_due(api.app.state.services))
    assert _control_rows(api, "reviewer") == 0


def test_a_lost_suspension_is_read_from_github_and_pauses_the_project(world, api):
    """Spec 032 US2 S2.6: the Reviewer installation was suspended and its
    delivery lost; the cached token is revoked and a fresh mint answers 403.
    The App's own read of the installation says it is suspended, so the
    plane records that, pauses the project with the reason and runs nothing."""
    api.fake.issues[("acme/app", 1)] = issue(1, "P1")
    api.fake.add_card("acme", 1, "acme/app", 1, status="Todo")
    _revoke_cached_token(api, "reviewer", REVIEWER_INSTALLATION)
    api.fake.installations[REVIEWER_INSTALLATION].suspended = True
    _assert_paused_for_coverage(world, api, scheduler.sweep_due(api.app.state.services))
    with api.db.transaction() as conn:
        status = conn.execute(
            "SELECT status FROM app_installations WHERE installation_id = %s",
            (REVIEWER_INSTALLATION,),
        ).fetchone()["status"]
    assert status == "suspended"


def test_a_listing_github_refuses_to_a_fresh_token_holds_the_sweep(
    world, api, monkeypatch
):
    """FR-008: the installation is active by the App's read, but its
    repository listing is refused even to a freshly minted token. The plane
    cannot re-verify coverage, so the project neither sweeps nor keeps its
    stale facts as proof; nothing is written and the next sweep reads again."""
    read = queries.installation_repositories

    def refused(apps, client, app, installation_id):
        if app == "reviewer":
            raise GitHubError(403, "GET /installation/repositories")
        return read(apps, client, app, installation_id)

    api.fake.issues[("acme/app", 1)] = issue(1, "P1")
    api.fake.add_card("acme", 1, "acme/app", 1, status="Todo")
    monkeypatch.setattr(queries, "installation_repositories", refused)
    api.fake.installations[REVIEWER_INSTALLATION].repos = [APP]  # GitHub only
    _assert_held_unverified(world, api, scheduler.sweep_due(api.app.state.services))


def test_a_listing_404_holds_the_sweep_and_keeps_the_installation(
    world, api, monkeypatch
):
    """FR-008: the App's read says the Reviewer installation is active, but
    a token mint or the listing answers 404. That is not a deletion: nothing
    is written, the installation stays active (in the next refresh) and the
    sweep is held until a read succeeds."""
    read = queries.installation_repositories

    def not_found(apps, client, app, installation_id):
        if app == "reviewer":
            raise GitHubError(404, "POST /app/installations/{id}/access_tokens")
        return read(apps, client, app, installation_id)

    api.fake.issues[("acme/app", 1)] = issue(1, "P1")
    api.fake.add_card("acme", 1, "acme/app", 1, status="Todo")
    monkeypatch.setattr(queries, "installation_repositories", not_found)
    _assert_held_unverified(world, api, scheduler.sweep_due(api.app.state.services))
    with api.db.transaction() as conn:
        status = conn.execute(
            "SELECT status FROM app_installations WHERE installation_id = %s",
            (REVIEWER_INSTALLATION,),
        ).fetchone()["status"]
    assert status == "active"
    monkeypatch.setattr(queries, "installation_repositories", read)
    scheduler.request_sweep(api.app.state.services, world.workspace_id, world.project)
    result = scheduler.sweep_due(api.app.state.services)
    assert result["project"] == world.project and result["state"] == "succeeded"


def test_a_listing_without_its_selection_keeps_all_repositories(
    world, api, monkeypatch
):
    """FR-003: Reviewer is installed on all repositories and the listing
    omits `repository_selection`. The selection comes from the App's read
    of the installation, so `all` (coverage of repos recorded later) stays."""
    with api.db.transaction() as conn:
        conn.execute(
            "UPDATE app_installations SET repository_selection = 'all' "
            "WHERE installation_id = %s",
            (REVIEWER_INSTALLATION,),
        )
    api.fake.installations[REVIEWER_INSTALLATION].selection = "all"
    listing = api.fake._installation_repos

    def without_selection(bearer, url):
        response = listing(bearer, url)
        body = response.json()
        body.pop("repository_selection", None)
        return httpx.Response(response.status_code, json=body)

    monkeypatch.setattr(api.fake, "_installation_repos", without_selection)
    result = scheduler.sweep_due(api.app.state.services)
    assert result["project"] == world.project and result["state"] == "succeeded"
    with api.db.transaction() as conn:
        selection = conn.execute(
            "SELECT repository_selection FROM app_installations "
            "WHERE installation_id = %s",
            (REVIEWER_INSTALLATION,),
        ).fetchone()["repository_selection"]
    assert selection == "all"


def test_a_delivery_between_the_coverage_read_and_write_keeps_its_newer_facts(
    world, api, monkeypatch
):
    read = queries.installation_repositories

    def racing_read(apps, client, app, installation_id):
        grant = read(apps, client, app, installation_id)
        if app == "reviewer":
            # GitHub drops the control repo, and its delivery is handled
            # before the sweep's refresh writes what it read before.
            api.fake.installations[REVIEWER_INSTALLATION].repos = [APP]
            api.webhook(
                "reviewer",
                "installation_repositories",
                {
                    "action": "removed",
                    "installation": {
                        "id": REVIEWER_INSTALLATION,
                        "account": ACME,
                        "repository_selection": "selected",
                    },
                    "repositories_added": [],
                    "repositories_removed": [CONTROL],
                },
            )
        return grant

    monkeypatch.setattr(queries, "installation_repositories", racing_read)
    result = scheduler.sweep_due(api.app.state.services)
    # The stale read (control still listed) did not undo the removal.
    assert _control_rows(api, "reviewer") == 0
    assert result == {
        "project": world.project,
        "state": "paused",
        "notes": "control repository not covered",
    }


def test_retros_run_once_a_day_after_their_hour(api):
    world = World(api, {**SCHEDULED, "scheduler": {"poll_minutes": 0, "retro_hour": 2}})
    svc = api.app.state.services
    assert scheduler.retros_due(svc, dt.datetime(2026, 9, 27, 1, tzinfo=dt.UTC)) == 0
    now = dt.datetime.now(dt.UTC).replace(hour=3)
    assert scheduler.retros_due(svc, now) == 1
    assert scheduler.retros_due(svc, now) == 0
    assert [j["kind"] for j in jobs(api)] == ["retro"]
    assert world.project


# ── reconciliation of expired mutating work (D4) ─────────────────────────────


def _reconciling(world, api, kind, **packet):
    api.db.execute(
        "INSERT INTO jobs (id, workspace_id, project_id, idempotency_key, kind, target, "
        "priority, state, packet, repo_id, max_attempts, created_at) VALUES "
        "(gen_random_uuid(), %s, %s, %s, %s, 'acme/app#7', 'P1', 'reconciling', %s, "
        "8801, 3, CURRENT_TIMESTAMP - INTERVAL '1 hour')",
        (
            world.workspace_id,
            world.project,
            f"{kind}-rec",
            kind,
            __import__("json").dumps(packet),
        ),
    )


def test_an_implement_that_published_reconciles_to_succeeded(world, api):
    fake = api.fake
    fake.issues[("acme/app", 7)] = issue(7, "P1")
    fake.add_pull("acme/app", 21, sha=SHA, ref="feat/issue-7", draft=True, labels=())
    fake.pull_list["acme/app"] = []
    _reconciling(world, api, "implement", issue={"number": 7}, branch="feat/issue-7")
    assert reconcile.resolve(api.app.state.services) == 1
    world.run_actions()
    assert jobs(api)[0]["state"] == "succeeded"
    assert fake.pulls[("acme/app", 21)]["draft"] is False


def test_an_implement_that_published_nothing_is_requeued(world, api):
    _reconciling(world, api, "implement", issue={"number": 7}, branch="feat/issue-7")
    reconcile.resolve(api.app.state.services)
    assert jobs(api)[0]["state"] == "queued"


def test_a_fix_whose_pr_head_moved_needs_a_human(world, api):
    fake = api.fake
    fake.add_pull("acme/app", 12, sha=MOVED, ref="feat/issue-7")
    _reconciling(world, api, "ci_fix", pr=12, branch="feat/issue-7", head_sha=SHA)
    reconcile.resolve(api.app.state.services)
    world.run_actions()
    assert jobs(api)[0]["state"] == "needs_human"
    body = fake.comments[("acme/app", 12)][-1]["body"]
    assert "lost contact with the runner" in body


MIDDLE = "d" * 40


def _push(before, after, actor="autop-coder[bot]", kind="push"):
    return {
        "before": before,
        "after": after,
        "activity_type": kind,
        "actor": {"login": actor},
    }


def test_a_pre_review_whose_head_only_autop_coder_moved_continues(world, api):
    # shop-admin#194: the runner's machine slept after the repair pushed;
    # the moved head is Autop's own work, so no person is asked to hand it
    # back — the draft stays a draft for the sweep to pre-review its new head.
    fake = api.fake
    fake.add_pull("acme/app", 12, sha=MOVED, ref="feat/issue-7", draft=True)
    fake.activity[("acme/app", "feat/issue-7")] = [
        _push(MIDDLE, MOVED),
        _push(SHA, MIDDLE),
        _push("0" * 40, SHA, kind="branch_creation"),
    ]
    _reconciling(
        world, api, "pre_review", pr={"number": 12, "head_sha": SHA, "branch": "x"}
    )
    assert reconcile.resolve(api.app.state.services) == 1
    world.run_actions()
    assert jobs(api)[0]["state"] == "succeeded"
    with api.db.transaction() as conn:
        note = conn.execute("SELECT note FROM jobs").fetchone()["note"]
    assert "Autop Coder pushed" in note
    pull = fake.pulls[("acme/app", 12)]
    assert pull["draft"] is True
    assert "needs-human" not in [label["name"] for label in pull["labels"]]
    assert fake.comments.get(("acme/app", 12), []) == []


@pytest.mark.parametrize(
    "activity",
    [
        [_push(MIDDLE, MOVED), _push(SHA, MIDDLE, actor="octocat")],
        [_push(SHA, MOVED, kind="force_push")],
        [_push(MIDDLE, MOVED)],  # the chain never reaches the job's head
        [],
    ],
    ids=["another-pusher", "force-push", "gap", "unreadable"],
)
def test_a_head_moved_by_anything_but_coder_pushes_needs_a_human(world, api, activity):
    fake = api.fake
    fake.add_pull("acme/app", 12, sha=MOVED, ref="feat/issue-7")
    fake.activity[("acme/app", "feat/issue-7")] = activity
    _reconciling(world, api, "ci_fix", pr=12, branch="feat/issue-7", head_sha=SHA)
    reconcile.resolve(api.app.state.services)
    world.run_actions()
    assert jobs(api)[0]["state"] == "needs_human"
    assert "lost contact with the runner" in fake.comments[("acme/app", 12)][-1]["body"]


def test_a_fix_whose_pr_head_did_not_move_is_requeued(world, api):
    api.fake.add_pull("acme/app", 12, sha=SHA, ref="feat/issue-7")
    _reconciling(world, api, "ci_fix", pr=12, branch="feat/issue-7", head_sha=SHA)
    reconcile.resolve(api.app.state.services)
    assert jobs(api)[0]["state"] == "queued"


# ── retention ────────────────────────────────────────────────────────────────


def test_retention_prunes_old_deliveries_audit_and_finished_actions(world, api):
    from atc.store import retention

    api.db.execute(
        "UPDATE webhook_deliveries SET received_at = CURRENT_TIMESTAMP - INTERVAL '40 days'"
    )
    api.db.execute(
        "UPDATE audit_log SET occurred_at = CURRENT_TIMESTAMP - INTERVAL '400 days'"
    )
    counts = retention.prune(api.db, event_days=90)
    assert counts["webhook_deliveries"] >= 3 and counts["audit_log"] >= 1
    with api.db.transaction() as conn:
        assert (
            conn.execute("SELECT count(*) AS n FROM webhook_deliveries").fetchone()["n"]
            == 0
        )


def test_a_runner_claims_at_most_max_agents_implement_jobs_per_project(world, api):
    for n in (7, 8):
        api.fake.issues[("acme/app", n)] = issue(n, "P1")
        world.create("implement", issue=n)
    first = world.runner.claim().json()["job"]
    assert first["kind"] == "implement"
    api.db.execute("UPDATE runners SET max_concurrent_jobs = 4")
    api.db.execute(
        "UPDATE runner_capabilities SET inventory = inventory || "
        "'{\"max_concurrent_jobs\": 4}'::jsonb"
    )
    assert world.runner.claim().json()["job"] is None  # the project's cap is 1
    world.report(first, {"run": {"ok": True, "result": "done"}})
    assert world.runner.claim().json()["job"]["kind"] == "implement"


def test_one_bad_reconciling_job_does_not_stall_the_rest(world, api):
    _reconciling(world, api, "ci_fix", pr="not-a-number", branch="x", head_sha=SHA)
    api.db.execute(
        "UPDATE jobs SET idempotency_key = 'bad', updated_at = CURRENT_TIMESTAMP - "
        "INTERVAL '2 hours' WHERE kind = 'ci_fix'"
    )
    _reconciling(world, api, "implement", issue={"number": 7}, branch="feat/issue-7")
    assert reconcile.resolve(api.app.state.services) == 1
    states = {j["kind"]: j["state"] for j in jobs(api)}
    assert states == {"ci_fix": "reconciling", "implement": "queued"}


def test_a_malformed_max_agents_never_breaks_claims(world, api):
    api.db.execute(
        "UPDATE projects SET config = jsonb_set(config, '{scheduler,max_agents}', '\"2x\"')"
    )
    api.fake.issues[("acme/app", 7)] = issue(7, "P1")
    world.create("implement", issue=7)
    assert world.runner.claim().json()["job"]["kind"] == "implement"


# ── native issue ↔ PR links (control spec 007) ───────────────────────────────

CODER = {"login": "autop-coder", "__typename": "Bot"}


def _incident(fake, *, status="Ready for Review", draft=False, labels=("autop",)):
    """web #11 / PR #18: an open Autop PR on an epic base, `Closes #11`, and
    no native link (GitHub ignores the keyword off the default branch)."""
    fake.issues[("acme/app", 11)] = issue(11, "P1")
    fake.add_card("acme", 1, "acme/app", 11, status=status)
    pull = fake.add_pull(
        "acme/app",
        18,
        sha=SHA,
        ref="feat/issue-11",
        base="epic/006-console-design",
        draft=draft,
        labels=labels,
        body="Closes #11",
    )
    pull["author"] = CODER
    return pull


def test_sweep_repairs_existing_ready_card(world, api):
    fake = api.fake
    pull = _incident(fake)
    before = copy.deepcopy({k: pull[k] for k in ("head", "base", "draft", "state")})
    report = run_sweep(world)
    assert "native issue link repairs planned: 1" in report["notes"]
    assert pull["closes"] == [11]
    assert [w["number"] for w in world.writes("link")] == [18]
    # Nothing else moved: head, base, draft state, the issue, the card.
    assert {k: pull[k] for k in before} == before
    assert fake.issues[("acme/app", 11)]["state"] == "open"
    assert fake.card("acme", 1, "acme/app", 11)["status"] == "Ready for Review"
    # A repeated sweep accepts the native link: no second mutation.
    run_sweep(world)
    assert len(world.writes("link")) == 1


def test_link_removed_repairs_again(world, api):
    fake = api.fake
    pull = _incident(fake)
    run_sweep(world)
    pull["closes"] = []  # someone removed it from Linked pull requests
    run_sweep(world)
    assert pull["closes"] == [11]
    assert len(world.writes("link")) == 2
    repairs = [a for a in world.actions() if a["kind"] == "link_issue_pr"]
    assert len(repairs) == 2 and {a["state"] for a in repairs} == {"done"}


@pytest.mark.parametrize("held", ["needs-human", "timeout"])
def test_linking_timeout_or_held_draft_does_not_promote(world, api, held):
    import types
    import uuid

    from atc.flows import timeout_handoff

    fake = api.fake
    labels = ("autop", "needs-human") if held == "needs-human" else ("autop",)
    pull = _incident(fake, status="In Progress", draft=True, labels=labels)
    pull["created_at"] = "2026-01-01T00:00:00Z"
    if held == "timeout":
        # eef7e7b: a published timeout draft and its hand-off record.
        pull["body"] = "Closes #11\n\n<!-- autop:timeout-wip -->"
        fake.issues[("acme/app", 11)]["labels"].append({"name": "needs-human"})
        job = types.SimpleNamespace(
            id=str(uuid.uuid4()),
            workspace_id=world.workspace_id,
            project_id=world.project,
            repo_id=8801,
            repo="acme/app",
            number=11,
        )
        with api.db.transaction() as conn:
            assert timeout_handoff.record(conn, job, 18, "feat/issue-11")
    run_sweep(world)
    run_sweep(world)
    # Attached, but still a draft, never published, never Ready for Review.
    assert pull["closes"] == [11] and pull["draft"] is True
    assert world.writes("ready") == []
    assert fake.card("acme", 1, "acme/app", 11)["status"] != "Ready for Review"
    assert jobs(api, "pre_review") == []


def test_multiple_candidates_require_native_proof(world, api):
    fake = api.fake
    fake.issues[("acme/app", 7)] = issue(7, "P1")
    fake.add_card("acme", 1, "acme/app", 7, status="In Progress")
    native_draft = fake.add_pull("acme/app", 20, sha=SHA, draft=True, body="x")
    native_draft["closes"] = [7]
    inferred = fake.add_pull("acme/app", 21, sha=SHA, body="Closes #7")
    human = fake.add_pull("acme/app", 22, sha=SHA, labels=(), body="Fixes #7")
    # Inference alone never promotes: the only ready PR is not native yet.
    run_sweep(world)
    assert fake.card("acme", 1, "acme/app", 7)["status"] == "In Progress"
    # Only the eligible Autop pair was repaired; the human PR and the existing
    # native link are left as they were.
    assert native_draft["closes"] == [7] and inferred["closes"] == [7]
    assert "closes" not in human
    assert [w["number"] for w in world.writes("link")] == [21]
    # The repaired pair qualifies on the next refreshed sweep, proven live.
    run_sweep(world)
    assert fake.card("acme", 1, "acme/app", 7)["status"] == "Ready for Review"
