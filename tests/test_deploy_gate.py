"""The final epic PR's deploy gate (spec 300 with D94 item 4's narrower rule).

The final PR opens while every open `Blocked-by:` blocker is a `human-task`
(any other open blocker still defers it), carries a pending
`Autop / deploy-blockers` status and ONE marked comment listing the open
blockers, turns success when they close (the sweep reconciles), follows
head changes, and holds automerge while pending.
"""

from __future__ import annotations

import pytest

from atc.api import runner_v1
from atc.flows import boardrules as rules
from atc.flows import deploy_gate as gate
from atc.flows import sweep as sweeps
from atc.store import WorkspaceStore, counters
from tests.conftest import requires_db
from tests.world import APP, SHA, World, run

MOVED = "e" * 40
CONTEXT = "Autop / deploy-blockers"
WEB = {"id": 8803, "full_name": "acme/web", "private": True, "node_id": "R_web"}
SHOP = {
    "id": 8804,
    "full_name": "acme/shop",
    "private": True,
    "node_id": "R_shop",
}


# ── pure half ────────────────────────────────────────────────────────────────


def test_only_known_human_tasks_stop_deferring():
    assert gate.deferring(["o/r#1", "o/r#2"], {"o/r#1"}) == ["o/r#2"]
    assert gate.deferring(["o/r#1"], {"o/r#1"}) == []
    # An unreadable blocker has no labels: it defers (fail closed).
    assert gate.deferring(["o/r#3"], set()) == ["o/r#3"]


def _card(number, *, labels=(), body="", status="Todo", prs=(), parent=None):
    return {
        "ref": f"o/r#{number}",
        "repo": "o/r",
        "number": number,
        "card_id": f"C{number}",
        "state": "OPEN",
        "status": status,
        "labels": set(labels),
        "body": body,
        "parent": parent,
        "prs": list(prs),
        "subs_total": 1 if parent is None else 0,
        "subs_closed": 1 if parent is None else 0,
        "prs_complete": True,
    }


def _family(body="Integration branch: `epic/x`\nBlocked-by: #22", labels=("epic",)):
    epic = _card(9, labels=labels, body=body)
    sub = _card(10, parent="o/r#9", status="Done")
    sub["state"] = "CLOSED"
    return [epic, sub]


def test_all_human_task_blockers_let_the_final_pr_open():
    fx = rules.rule_finalize_epic(
        _family(), blockers={"o/r#9": ("o/r#22",)}, human_tasks={"o/r#22"}
    )
    assert fx == [("epic_finalize", "o/r", 9, "epic/x", "C9")]


def test_any_other_open_blocker_still_defers_it():
    fx = rules.rule_finalize_epic(
        _family(),
        blockers={"o/r#9": ("o/r#22", "o/r#23")},
        human_tasks={"o/r#22"},
    )
    assert fx == [("note", "o/r#9: finalize deferred — open blockers: o/r#23")]


def test_a_direct_ship_epic_never_closes_past_a_human_task_blocker():
    """Spec 300 D7: no final PR to gate, so the close waits as before."""
    epic = _card(9, labels=("epic",), body="Blocked-by: #22")
    sub = _card(10, parent="o/r#9", status="Done")
    sub.update(
        state="CLOSED",
        prs=[{"state": "MERGED", "base": "main", "head": "feat/a", "number": 5}],
    )
    fx = rules.rule_finalize_epic(
        [epic, sub], blockers={"o/r#9": ("o/r#22",)}, human_tasks={"o/r#22"}
    )
    assert all(effect[0] == "note" for effect in fx)
    assert "no `Integration branch:`" in fx[0][1]


def _row(number, head, base="main", sha=SHA):
    return {
        "number": number,
        "state": "OPEN",
        "headRefName": head,
        "baseRefName": base,
        "headRefOid": sha,
    }


def test_the_final_pr_is_found_by_its_integration_branch_whatever_the_status():
    cards = _family()
    cards[0]["status"] = "Ready for Review"
    rows = {"o/r": [_row(40, "feat/a", base="epic/x"), _row(41, "epic/x")]}
    assert [(c["ref"], n, s) for c, n, s in gate.candidates(cards, rows)] == [
        ("o/r#9", 41, SHA)
    ]
    # A human-task epic is a person's (D85); a missing PR list is no evidence.
    assert gate.candidates(_family(labels=("epic", "human-task")), rows) == []
    assert gate.candidates(cards, {}) == []


def test_a_non_epic_card_with_the_branch_line_claims_no_pr():
    card = _card(11, labels=("bug",), body="Integration branch: `epic/x`")
    assert gate.candidates([card], {"o/r": [_row(41, "epic/x")]}) == []


def test_release_candidates_come_from_epics_only():
    epic = _card(9, labels=("epic",), body="Integration branch: `epic/x`")
    story = _card(10, labels=("bug",), body="Integration branch: `epic/x`")
    found = gate.release_candidates(
        [story, epic], {"o/r": [], "o/web": [_row(41, "epic/x")]}
    )
    assert [(card["ref"], repo, pr) for card, repo, pr, _sha in found] == [
        ("o/r#9", "o/web", 41)
    ]


def test_direct_candidates_come_from_epics_only():
    body = "Direct repositories: o/web"
    epic = _card(9, labels=("epic",), body=body)
    story = _card(10, labels=("bug",), body=body)
    epic_sub = _card(
        11,
        parent=epic["ref"],
        prs=({"state": "OPEN", "number": 41},),
    )
    story_sub = _card(
        12,
        parent=story["ref"],
        prs=({"state": "OPEN", "number": 42},),
    )
    epic_sub.update(repo="o/web", ref="o/web#11")
    story_sub.update(repo="o/web", ref="o/web#12")
    found = gate.direct_candidates(
        [story, story_sub, epic, epic_sub],
        {"o/web": [_row(41, "feat/epic"), _row(42, "feat/story")]},
    )
    assert [(card["ref"], repo, pr) for card, repo, pr, _sha in found] == [
        ("o/r#9", "o/web", 41)
    ]


def test_an_unknown_blocker_state_leaves_the_gate_alone():
    epic = _family()[0]
    assert gate.open_refs(epic, {}, {"o/r#22": "OPEN"}) == ["o/r#22"]
    assert gate.open_refs(epic, {}, {"o/r#22": "CLOSED"}) == []
    assert gate.open_refs(epic, {}, {}) is None


def test_the_comment_lists_refs_and_carries_the_marker():
    body = gate.comment_body(["acme/app#52"])
    assert body.startswith(gate.MARKER) and "- [ ] acme/app#52" in body
    assert "autopilot" not in body.lower()
    assert gate.MARKER in gate.comment_body([]) and "cleared" in gate.comment_body([])


# ── against the fake GitHub ──────────────────────────────────────────────────

SCHEDULED = {
    "agents": {"flows": {"pr_review": {"runtime": "claude"}}},
    "scheduler": {"poll_minutes": 15, "max_agents": 1},
}


@pytest.fixture(autouse=True)
def fast_poll(monkeypatch):
    monkeypatch.setattr(runner_v1, "CLAIM_POLL_SECONDS", 0.05)


def issue(number, *labels, state="open", body="x"):
    return {
        "number": number,
        "state": state,
        "body": body,
        "labels": [{"name": n} for n in labels],
        "node_id": f"I_{number}",
    }


def _jobs(api, kind):
    with api.db.transaction() as conn:
        rows = conn.execute(
            "SELECT target, state, packet FROM jobs WHERE kind = %s", (kind,)
        ).fetchall()
    return [dict(r) for r in rows]


def _sweep(world):
    svc = world.api.app.state.services
    project = WorkspaceStore(world.api.db, world.workspace_id).project(world.project)
    report = sweeps.run(svc, project)
    world.run_actions()
    return report


def _epic(fake, blockers="Blocked-by: #52"):
    fake.issues[("acme/app", 50)] = issue(
        50, "epic", body=f"Integration branch: `epic/x`\n{blockers}"
    )
    fake.issues[("acme/app", 51)] = issue(51, "P1", state="closed")
    fake.subs[("acme/app", 50)] = [{"number": 51, "state": "closed"}]
    fake.branches.add(("acme/app", "epic/x"))
    fake.issues[("acme/app", 52)] = issue(52, "human-task")
    fake.issues[("acme/app", 53)] = issue(53, "P2")


def _statuses(fake, sha=SHA, repo="acme/app"):
    return [s for s in fake.statuses.get((repo, sha), []) if s["context"] == CONTEXT]


def _gate_comments(fake, pr=41, repo="acme/app"):
    return [c for c in fake.comments.get((repo, pr), []) if gate.MARKER in c["body"]]


def _record(world, pr=41, repo="acme/app"):
    with world.api.db.transaction() as conn:
        return counters.evidence(
            conn, world.workspace_id, world.project, gate.key(repo, pr)
        )


def _seed_gate(world, *, repo="acme/app", repo_id=APP["id"], pr=41, refs=()):
    with world.api.db.transaction() as conn:
        if not refs:
            gate.reconcile(
                conn,
                world.workspace_id,
                world.project,
                repo_id=repo_id,
                repo=repo,
                pr=pr,
                epic=50,
                refs=["acme/app#52"],
                head=SHA,
            )
        gate.reconcile(
            conn,
            world.workspace_id,
            world.project,
            repo_id=repo_id,
            repo=repo,
            pr=pr,
            epic=50,
            refs=refs,
            head=SHA,
        )


def _second_epic(fake, *, blockers=""):
    suffix = f"\n{blockers}" if blockers else ""
    fake.issues[("acme/app", 54)] = issue(
        54, "epic", body=f"Integration branch: `epic/x`{suffix}"
    )


def _branch_story(fake, repo="acme/shop", number=60):
    fake.issues[(repo, number)] = issue(
        number, "bug", body="Integration branch: `epic/x`"
    )
    fake.parents[(repo, number)] = fake.issues[("acme/app", 50)]


@pytest.fixture
def world(api):
    return World(api, SCHEDULED)


@requires_db
def test_the_sweep_finalizes_past_a_human_task_blocker_only(world, api):
    _epic(api.fake)
    api.fake.add_card("acme", 1, "acme/app", 50, status="Todo")
    _sweep(world)
    (job,) = _jobs(api, "epic_finalize")
    assert job["packet"]["deploy_blockers"] == ["acme/app#52"]


@requires_db
def test_an_open_human_task_sub_that_blocks_the_epic_finalizes_gated(world, api):
    # mail-web#1388: the deploy-time task was also a sub-issue, which
    # held the finalize forever; the gate, not the sub count, holds it now.
    fake = api.fake
    _epic(fake)
    fake.subs[("acme/app", 50)].append({"number": 52, "state": "open"})
    fake.parents[("acme/app", 52)] = fake.issues[("acme/app", 50)]
    fake.add_card("acme", 1, "acme/app", 50, status="Todo")
    fake.add_card("acme", 1, "acme/app", 52, status="Todo")
    _sweep(world)
    (job,) = _jobs(api, "epic_finalize")
    assert job["packet"]["deploy_blockers"] == ["acme/app#52"]


@requires_db
def test_an_open_human_task_sub_without_the_blocker_line_still_holds(world, api):
    fake = api.fake
    _epic(fake, blockers="")
    fake.subs[("acme/app", 50)].append({"number": 52, "state": "open"})
    fake.parents[("acme/app", 52)] = fake.issues[("acme/app", 50)]
    fake.add_card("acme", 1, "acme/app", 50, status="Todo")
    fake.add_card("acme", 1, "acme/app", 52, status="Todo")
    _sweep(world)
    assert _jobs(api, "epic_finalize") == []


@requires_db
def test_a_plain_open_blocker_still_defers_the_sweep_and_the_builder(world, api):
    _epic(api.fake, blockers="Blocked-by: #52, #53")
    api.fake.add_card("acme", 1, "acme/app", 50, status="Todo")
    report = _sweep(world)
    assert _jobs(api, "epic_finalize") == []
    assert "finalize deferred — open blockers: acme/app#53" in report["notes"]
    r = world.who.post(
        world.who.ws(f"/projects/{world.project}/jobs"),
        json={"kind": "epic_finalize", "repo_id": APP["id"], "issue": 50},
    )
    assert r.status_code >= 400 and "acme/app#53" in r.text


def _publish(world, api):
    """The epic_finalize job, reported with its PR (#41 from epic/x)."""
    api.fake.add_card("acme", 1, "acme/app", 50, status="Todo")
    api.fake.add_pull("acme/app", 41, sha=SHA, ref="epic/x", draft=True, labels=())
    job = world.job("epic_finalize", issue=50)
    assert job["packet"]["deploy_blockers"] == ["acme/app#52"]
    world.report(job, {"run": run(True), "pr": 41, "issue": 50})
    return job


@requires_db
def test_the_published_pr_carries_a_pending_status_and_one_comment(world, api):
    fake = api.fake
    _epic(fake)
    job = _publish(world, api)
    (status,) = _statuses(fake)
    assert status["state"] == "pending" and status["app"] == "atc"
    assert "acme/app#52" in status["description"]
    (comment,) = _gate_comments(fake)
    assert "- [ ] acme/app#52" in comment["body"]
    assert comment["user"]["login"] == "autop-atc[bot]"
    assert _record(world)["state"] == "pending"
    # The gate lands before the label that makes the PR automergeable.
    kinds = [a["kind"] for a in world.actions(job["job_id"])]
    assert kinds.index("status") < kinds.index("label")
    assert fake.pulls[("acme/app", 41)]["draft"] is False


@requires_db
def test_the_sweep_reconciles_head_moves_closure_and_reopening(world, api):
    fake = api.fake
    _epic(fake)
    _publish(world, api)
    fake.card("acme", 1, "acme/app", 50)["status"] = "Ready for Review"
    fake.pulls[("acme/app", 41)]["closes"] = [50]
    _sweep(world)
    _sweep(world)
    # Settled state, repeated sweeps: the sweep only learns the real head.
    assert len(_statuses(fake)) == 2 and len(_gate_comments(fake)) == 1
    assert _jobs(api, "epic_finalize")[0]["state"] == "succeeded"
    # A new head gets the pending status at once, via the sweep too.
    fake.pulls[("acme/app", 41)]["head"]["sha"] = MOVED
    _sweep(world)
    assert [s["state"] for s in _statuses(fake, MOVED)] == ["pending"]
    # The human closes the deploy task: success, the same comment edited.
    fake.issues[("acme/app", 52)]["state"] = "closed"
    _sweep(world)
    _sweep(world)
    assert [s["state"] for s in _statuses(fake, MOVED)] == ["pending", "success"]
    (comment,) = _gate_comments(fake)
    assert "cleared" in comment["body"] and _record(world)["state"] == "success"
    # Reopened: pending again, still one comment, no second finalize.
    fake.issues[("acme/app", 52)]["state"] = "open"
    _sweep(world)
    assert _statuses(fake, MOVED)[-1]["state"] == "pending"
    (comment,) = _gate_comments(fake)
    assert "- [ ] acme/app#52" in comment["body"]
    assert len(_jobs(api, "epic_finalize")) == 1


@requires_db
def test_a_blocker_added_after_the_pr_opened_gates_it(world, api):
    fake = api.fake
    _epic(fake, blockers="")
    api.fake.add_card("acme", 1, "acme/app", 50, status="Ready for Review")
    fake.add_pull("acme/app", 41, sha=SHA, ref="epic/x")
    _sweep(world)
    assert _statuses(fake) == [] and _gate_comments(fake) == []
    assert _record(world) == {}  # FR-004: never gated, never touched
    fake.issues[("acme/app", 50)]["body"] += "\nBlocked-by: #53"
    _sweep(world)
    assert [s["state"] for s in _statuses(fake)] == ["pending"]
    (comment,) = _gate_comments(fake)
    assert "acme/app#53" in comment["body"]


@requires_db
def test_an_open_sub_issue_in_a_sibling_repo_does_not_clear_a_control_epics_gate(
    api,
):
    world = World(api, SCHEDULED, extra_repos=(WEB, SHOP))
    fake = api.fake
    _epic(fake)
    _branch_story(fake)
    fake.add_card("acme", 1, "acme/app", 50, status="Ready for Review")
    fake.add_card("acme", 1, "acme/shop", 60, status="Todo")
    fake.add_pull("acme/web", 57, sha=SHA, ref="epic/x")
    _seed_gate(world, repo="acme/web", repo_id=WEB["id"], pr=57, refs=("acme/app#52",))

    _sweep(world)

    assert _record(world, 57, "acme/web")["state"] == "pending"
    assert _record(world, 57, "acme/web")["refs"] == ["acme/app#52"]
    assert _statuses(fake, repo="acme/web") == []
    assert _gate_comments(fake, 57, "acme/web") == []


@requires_db
def test_an_open_sub_issue_does_not_clear_the_gate_in_the_epics_own_repo(api):
    world = World(api, SCHEDULED, extra_repos=(SHOP,))
    fake = api.fake
    _epic(fake)
    _branch_story(fake)
    fake.add_card("acme", 1, "acme/app", 50, status="Ready for Review")
    fake.add_card("acme", 1, "acme/shop", 60, status="Todo")
    fake.add_pull("acme/app", 41, sha=SHA, ref="epic/x")
    _seed_gate(world, refs=("acme/app#52",))

    _sweep(world)

    assert _record(world)["state"] == "pending"
    assert _statuses(fake) == []
    assert _gate_comments(fake) == []


@requires_db
def test_a_cleared_gate_still_clears_once_when_the_last_blocker_closes(world, api):
    fake = api.fake
    _epic(fake)
    _publish(world, api)
    fake.card("acme", 1, "acme/app", 50)["status"] = "Ready for Review"
    fake.pulls[("acme/app", 41)]["closes"] = [50]
    fake.issues[("acme/app", 52)]["state"] = "closed"

    _sweep(world)
    _sweep(world)

    assert [status["state"] for status in _statuses(fake)] == ["pending", "success"]
    assert len(_gate_comments(fake)) == 1
    assert _record(world)["state"] == "success"


@requires_db
@pytest.mark.parametrize("reverse", [False, True])
def test_two_epics_on_one_branch_gate_with_the_union_in_either_order(api, reverse):
    world = World(api, SCHEDULED)
    fake = api.fake
    _epic(fake)
    _second_epic(fake)
    cards = [50, 54]
    if reverse:
        cards.reverse()
    for number in cards:
        fake.add_card("acme", 1, "acme/app", number, status="Ready for Review")
    fake.add_pull("acme/app", 41, sha=SHA, ref="epic/x")

    _sweep(world)

    assert _record(world)["state"] == "pending"
    assert _record(world)["refs"] == ["acme/app#52"]
    assert [status["state"] for status in _statuses(fake)] == ["pending"]


@requires_db
def test_an_unreadable_claimant_keeps_the_gate(api, monkeypatch):
    world = World(api, SCHEDULED)
    fake = api.fake
    _epic(fake)
    _second_epic(fake)
    fake.add_card("acme", 1, "acme/app", 50, status="Ready for Review")
    fake.add_card("acme", 1, "acme/app", 54, status="Ready for Review")
    fake.add_pull("acme/app", 41, sha=SHA, ref="epic/x")
    _seed_gate(world, refs=())
    read = gate.open_refs
    monkeypatch.setattr(
        gate,
        "open_refs",
        lambda card, native, states: (
            None if card["number"] == 54 else read(card, native, states)
        ),
    )

    report = _sweep(world)

    assert _record(world)["state"] == "success"
    assert _statuses(fake) == []
    assert "acme/app#50: deploy gate unverifiable — kept" in report["notes"]


@requires_db
def test_a_false_success_on_an_open_pr_returns_to_pending(api):
    world = World(api, SCHEDULED)
    fake = api.fake
    _epic(fake)
    fake.add_card("acme", 1, "acme/app", 50, status="Ready for Review")
    fake.add_pull("acme/app", 41, sha=SHA, ref="epic/x")
    _seed_gate(world, refs=())

    _sweep(world)

    assert _record(world)["state"] == "pending"
    assert _record(world)["refs"] == ["acme/app#52"]
    assert [status["state"] for status in _statuses(fake)] == ["pending"]
    assert "acme/app#52" in _gate_comments(fake)[0]["body"]


@requires_db
def test_automerge_waits_while_a_sub_issue_is_open(api):
    world = World(api, AUTOMERGE)
    fake = api.fake
    _epic(fake)
    _branch_story(fake, "acme/app", 60)
    fake.add_card("acme", 1, "acme/app", 50, status="Ready for Review")
    fake.add_card("acme", 1, "acme/app", 60, status="Todo")
    fake.add_pull("acme/app", 12, sha=SHA, ref="epic/x")

    _sweep(world)
    _approve(api)

    assert _record(world, 12)["state"] == "pending"
    assert not [write for write in fake.writes if write["what"] == "merge"]
    with api.db.transaction() as conn:
        snapshot = conn.execute("SELECT payload FROM pr_snapshots").fetchone()[
            "payload"
        ]
    assert "deploy-blockers-pending" in snapshot["reasons"]


@requires_db
def test_a_synchronize_posts_the_current_state_on_the_new_head(world, api):
    fake = api.fake
    _epic(fake)
    _publish(world, api)
    fake.pulls[("acme/app", 41)]["head"]["sha"] = MOVED
    pull = {
        "number": 41,
        "state": "open",
        "draft": False,
        "labels": [{"name": "autop"}],
        "head": {"sha": MOVED, "ref": "epic/x", "repo": {"full_name": "acme/app"}},
        "base": {"ref": "main"},
    }
    r = api.webhook(
        "atc",
        "pull_request",
        {
            "action": "synchronize",
            "pull_request": pull,
            "repository": {"id": APP["id"], "full_name": "acme/app"},
            "sender": {"login": "bob", "type": "User"},
        },
        delivery="s1",
    )
    assert r.status_code == 200, r.text
    world.run_actions()
    assert [s["state"] for s in _statuses(fake, MOVED)] == ["pending"]


AUTOMERGE = {
    "agents": {"flows": {"pr_review": {"runtime": "claude"}}},
    "automerge": {"target": [{"base": "main"}]},
}


def _pend(world, pr=12):
    with world.api.db.transaction() as conn:
        gate.reconcile(
            conn,
            world.workspace_id,
            world.project,
            repo_id=APP["id"],
            repo="acme/app",
            pr=pr,
            epic=50,
            refs=["acme/app#52"],
            head=SHA,
        )


def _approve(api, number=12):
    api.fake.reviews.setdefault(("acme/app", number), []).append(
        {
            "id": 99,
            "state": "APPROVED",
            "body": "",
            "commit_id": SHA,
            "user": {"login": "autop-reviewer[bot]"},
        }
    )
    r = api.webhook(
        "atc",
        "pull_request_review",
        {
            "action": "submitted",
            "review": {
                "id": 99,
                "state": "approved",
                "body": "",
                "user": {"login": "autop-reviewer[bot]"},
            },
            "pull_request": {
                "number": number,
                "state": "open",
                "draft": False,
                "labels": [{"name": "autop"}],
                "head": {"sha": SHA, "ref": "epic/x"},
                "base": {"ref": "main"},
            },
            "repository": {"id": APP["id"], "full_name": "acme/app"},
            "sender": {"login": "autop-reviewer[bot]", "type": "Bot"},
        },
        delivery=f"a{number}",
    )
    assert r.status_code == 200, r.text


@requires_db
@pytest.mark.parametrize("arm", [False, True])
def test_a_pending_gate_holds_automerge_even_without_its_status(api, arm):
    """The record, not the (best-effort) status, holds the merge."""
    api.fake.add_pull("acme/app", 12, sha=SHA, ref="epic/x")
    rule = {"base": "main", **({"arm_github_automerge": True} if arm else {})}
    world = World(api, {**AUTOMERGE, "automerge": {"target": [rule]}})
    _pend(world)
    _approve(api)
    assert not [w for w in api.fake.writes if w["what"] in {"merge", "auto_merge"}]
    with api.db.transaction() as conn:
        snap = conn.execute("SELECT payload FROM pr_snapshots").fetchone()["payload"]
    assert "deploy-blockers-pending" in snap["reasons"]


@requires_db
def test_a_cleared_gate_lets_the_merge_through(api):
    api.fake.add_pull("acme/app", 12, sha=SHA, ref="epic/x")
    world = World(api, AUTOMERGE)
    _pend(world)
    with api.db.transaction() as conn:
        gate.reconcile(
            conn,
            world.workspace_id,
            world.project,
            repo_id=APP["id"],
            repo="acme/app",
            pr=12,
            epic=50,
            refs=[],
            head=SHA,
        )
    _approve(api)
    assert [w["what"] for w in api.fake.writes if w["what"] == "merge"] == ["merge"]
