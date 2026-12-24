"""`human-task` on an epic holds every sub-issue (core 5484f86, #433).

Ported from the core's `tests/test_boardsweep.py` (details query, card
parent labels, pick, finalize), `tests/test_receiver.py` (P0, question
resume, issue comment) and `tests/test_epic_flow_fixes.py` (the issue-closed
finalize), adapted to App deliveries and the plane's epic builder.
"""

from __future__ import annotations

import pytest

from atc.db import Rejected
from atc.flows import boardrules as rules
from atc.flows import implement
from atc.github import boardreads
from atc.store import WorkspaceStore
from tests.conftest import requires_db
from tests.test_boardrules import _details, card, epic_family
from tests.test_intake import fast_poll, issue, jobs, send, world  # noqa: F401
from tests.world import APP

EPIC = {
    "number": 40,
    "state": "open",
    "labels": [{"name": "epic"}, {"name": "human-task"}],
    "repository_url": "https://api.github.test/repos/acme/app",
    "body": "Integration branch: `epic/x`",
}


# ── the sweep (pure) ─────────────────────────────────────────────────────────


def test_details_query_requests_parent_labels():
    """The parent's labels ride along with the parent ref so the pick can
    honour a `human-task` epic without a second lookup per card."""
    q = boardreads._details_query(["o/r#1"])
    assert (
        "parent { number repository { nameWithOwner }"
        " labels(first: 30) { nodes { name } } parent { number } }"
    ) in q


def test_card_from_reads_parent_labels():
    item = {"card_id": "c5", "status": "Todo", "repo": "o/r", "number": 5}
    node = _details(
        parent={
            "number": 9,
            "repository": {"nameWithOwner": "o/r"},
            "labels": {"nodes": [{"name": "epic"}, {"name": "human-task"}]},
            "parent": None,
        }
    )
    c = rules.card_from(item, node)
    assert c["parent"] == "o/r#9"
    assert c["parent_labels"] == {"epic", "human-task"}
    # No parent → empty set, never a missing key.
    assert rules.card_from(item, _details(parent=None))["parent_labels"] == set()


def test_pick_skips_sub_issues_of_human_task_epic():
    """The label on the epic covers every sub-issue: none is pickable while
    it stays, whatever the sub-issue's own labels."""
    held = card(
        number=5, labels={"P0"}, parent="o/r#9", parent_labels={"epic", "human-task"}
    )
    free = card(number=6, labels={"P2"}, parent="o/r#8", parent_labels={"epic"})
    picks, todo_left, trace = rules.pick_with_trace(
        [held, free], working=set(), slots=2
    )
    assert [p[2] for p in picks] == [6]
    assert todo_left == 0
    assert trace[0]["reason"] == "parent epic o/r#9 labeled human-task"


def test_missing_parent_labels_keep_todays_pick():
    """Missing parent data fails open (a card built before the field)."""
    c = card(number=5, labels={"P1"}, parent="o/r#9")
    assert [p[2] for p in rules.pick_with_trace([c], working=set(), slots=1)[0]] == [5]


def test_finalize_epic_skips_human_task_epic():
    """A person owns a `human-task` epic end to end — the plane never opens
    its finalizing PR, even once every sub-issue is closed."""
    family = epic_family()
    family[0]["labels"] = {"epic", "human-task"}
    assert rules.rule_finalize_epic(family) == [
        ("note", "o/r#9: human-task epic — skipped finalize")
    ]


# ── webhooks (the root epic is read from GitHub) ─────────────────────────────


def _outcome(api, delivery):
    with api.db.transaction() as conn:
        return conn.execute(
            "SELECT outcome FROM webhook_deliveries WHERE delivery_id = %s",
            (delivery,),
        ).fetchone()["outcome"]


@requires_db
def test_p0_issue_under_human_task_epic_never_starts_implement(world, api):  # noqa: F811
    api.fake.issues[("acme/app", 7)] = issue(labels=("P0",))
    api.fake.add_card("acme", 1, "acme/app", 7, status="Todo")
    api.fake.parents[("acme/app", 7)] = EPIC
    send(
        api,
        "issues",
        {"action": "opened", "issue": issue(labels=("P0",))},
        delivery="ht-p0",
    )
    assert jobs(api) == []
    assert "issue acme/app#7 belongs to human-task epic acme/app#40" in _outcome(
        api, "ht-p0"
    )
    assert api.fake.card("acme", 1, "acme/app", 7)["status"] == "Todo"


@requires_db
def test_question_label_removal_under_human_task_epic_is_ignored(world, api):  # noqa: F811
    api.fake.issues[("acme/app", 7)] = issue()
    api.fake.parents[("acme/app", 7)] = EPIC
    send(
        api,
        "issues",
        {
            "action": "unlabeled",
            "label": {"name": "blocked-on-question"},
            "issue": issue(),
        },
    )
    assert jobs(api) == []
    assert world.counter("question:acme/app#7") == 0


@requires_db
def test_issue_comment_under_human_task_epic_is_ignored(world, api):  # noqa: F811
    api.fake.issues[("acme/app", 7)] = issue()
    api.fake.parents[("acme/app", 7)] = EPIC
    api.fake.issue_comment_by_id[("acme/app", 501)] = {
        "id": 501,
        "body": "please also do y",
        "issue_url": "https://api.github.test/repos/acme/app/issues/7",
    }
    send(
        api,
        "issue_comment",
        {
            "action": "created",
            "issue": issue(),
            "comment": {
                "id": 501,
                "body": "please also do y",
                "user": {"login": "bob"},
                "author_association": "MEMBER",
            },
        },
    )
    assert jobs(api) == []


@requires_db
def test_closing_the_last_sub_issue_of_a_human_task_epic_does_not_finalize(
    world,  # noqa: F811
    api,
):
    fake = api.fake
    fake.issues[("acme/app", 40)] = issue(
        40, labels=("epic", "human-task"), body="Integration branch: `epic/x`"
    )
    fake.branches.add(("acme/app", "epic/x"))
    fake.parents[("acme/app", 7)] = EPIC
    fake.subs[("acme/app", 40)] = [{"number": 7, "state": "closed"}]
    send(api, "issues", {"action": "closed", "issue": issue(state="closed")})
    assert jobs(api, "epic_finalize") == []


@requires_db
@pytest.mark.parametrize("labels", [("epic",), ("epic", "needs-human")])
def test_an_ordinary_epic_still_lets_its_sub_issues_run(world, api, labels):  # noqa: F811
    """Only `human-task` on the epic holds; the P0 still starts."""
    api.fake.branches.add(("acme/app", "epic/x"))
    api.fake.issues[("acme/app", 7)] = issue(labels=("P0",))
    api.fake.add_card("acme", 1, "acme/app", 7, status="Todo")
    api.fake.parents[("acme/app", 7)] = {
        **EPIC,
        "labels": [{"name": n} for n in labels],
    }
    send(api, "issues", {"action": "opened", "issue": issue(labels=("P0",))})
    assert [j["kind"] for j in jobs(api)] == ["implement"]


@requires_db
def test_human_task_epic_in_another_repository_refuses_the_build(world, api):  # noqa: F811
    fake = api.fake
    fake.enforce_repository_scope = True
    fake.issues[("acme/app", 7)] = issue()
    parent = {
        **EPIC,
        "repository_url": "https://api.github.test/repos/acme/control",
    }
    fake.issues[("acme/control", 40)] = parent
    fake.parents[("acme/app", 7)] = parent
    project = WorkspaceStore(api.db, world.workspace_id).project(world.project)
    with pytest.raises(Rejected, match="human-task epic acme/control#40"):
        implement.build_job(api.app.state.services, project, APP["id"], 7, "P1")


@requires_db
def test_hidden_parent_is_an_unverified_hold(world, api):  # noqa: F811
    fake = api.fake
    fake.enforce_repository_scope = True
    fake.issues[("acme/app", 7)] = issue()
    fake.parents[("acme/app", 7)] = {
        "number": 40,
        "repository_url": "https://api.github.test/repos/other/private",
    }
    project = WorkspaceStore(api.db, world.workspace_id).project(world.project)
    with pytest.raises(Rejected, match="parent not readable"):
        implement.build_job(api.app.state.services, project, APP["id"], 7, "P1")


# ── the epic_finalize builder (console, sweep and webhook paths) ─────────────


@requires_db
def test_the_epic_builder_refuses_a_human_task_epic(world, api):  # noqa: F811
    api.fake.issues[("acme/app", 40)] = issue(
        40, labels=("epic", "human-task"), body="Integration branch: `epic/x`"
    )
    api.fake.branches.add(("acme/app", "epic/x"))
    r = world.who.post(
        world.who.ws(f"/projects/{world.project}/jobs"),
        json={"kind": "epic_finalize", "repo_id": APP["id"], "issue": 40},
    )
    assert r.status_code == 422 and "human-task epic" in r.text


@requires_db
def test_the_sweep_leaves_a_human_task_epics_sub_issue_alone(api):
    from atc.flows import sweep as sweeps
    from atc.store import WorkspaceStore
    from tests.world import World

    fake = api.fake
    fake.issues[("acme/app", 7)] = issue(labels=("P1",))
    fake.add_card("acme", 1, "acme/app", 7, status="Todo")
    fake.parents[("acme/app", 7)] = EPIC
    w = World(api, {"scheduler": {"poll_minutes": 15, "max_agents": 1}})
    project = WorkspaceStore(api.db, w.workspace_id).project(w.project)
    report = sweeps.run(api.app.state.services, project)
    assert jobs(api, "implement") == []
    assert fake.card("acme", 1, "acme/app", 7)["status"] == "Todo"
    (entry,) = [t for t in report["trace"] if t["ref"] == "acme/app#7"]
    assert entry["reason"] == "parent epic acme/app#40 labeled human-task"
