"""Webhook intake: signed Autop ATC deliveries → the core's job kinds, per
tenant and project, with the core's gates (app.py @48839d0 cases from
test_receiver.py, test_webhook_events.py, test_coder_mention.py,
test_approver_mention.py, test_review_ci_gate.py, test_promotion_webhooks.py,
test_target_automerge.py), adapted to App deliveries."""

from __future__ import annotations

import concurrent.futures
import threading
import time

import httpx
import pytest
from psycopg.types.json import Jsonb

from atc import actions, verdicts
from atc.api import runner_v1
from atc.flows import epic_findings, review_rounds
from atc.flows import review_context as rc
from atc.store import counters
from tests.conftest import requires_db
from tests.test_sweep import run_sweep
from tests.world import ACME, APP, CONTROL, SHA, World

pytestmark = requires_db

MOVED = "e" * 40
REPO = {"id": APP["id"], "full_name": "acme/app", "default_branch": "main"}
HUMAN = {"login": "bob", "type": "User"}


@pytest.fixture(autouse=True)
def fast_poll(monkeypatch):
    monkeypatch.setattr(runner_v1, "CLAIM_POLL_SECONDS", 0.05)


def jobs(api, kind=None):
    with api.db.transaction() as conn:
        rows = conn.execute(
            "SELECT kind, target, state, note, packet, priority FROM jobs ORDER BY created_at"
        ).fetchall()
    return [dict(r) for r in rows if kind is None or r["kind"] == kind]


def send(api, event, payload, **kw):
    r = api.webhook(
        "atc", event, {"repository": REPO, "sender": HUMAN, **payload}, **kw
    )
    assert r.status_code == 200, r.text
    return r.json()["outcome"]


def issue(number=7, labels=("P1",), state="open", **extra):
    return {
        "number": number,
        "state": state,
        "labels": [{"name": n} for n in labels],
        "body": "x",
        **extra,
    }


@pytest.fixture
def world(api):
    return World(api)


# ── issues ───────────────────────────────────────────────────────────────────


def test_a_p0_issue_is_implemented_now_and_its_card_claimed(world, api):
    api.fake.issues[("acme/app", 7)] = issue(labels=("P0",))
    api.fake.add_card("acme", 1, "acme/app", 7, status="Todo")
    send(api, "issues", {"action": "opened", "issue": issue(labels=("P0",))})
    (job,) = jobs(api, "implement")
    assert (job["target"], job["priority"], job["state"]) == (
        "acme/app#7",
        "P0",
        "queued",
    )
    assert api.fake.card("acme", 1, "acme/app", 7)["status"] == "In Progress"


@pytest.mark.parametrize(
    "labels",
    [("P1",), ("P0", "epic"), ("P0", "blocked-on-question"), ()],
)
def test_other_issues_wait_for_the_sweep(world, api, labels):
    send(api, "issues", {"action": "opened", "issue": issue(labels=labels)})
    assert jobs(api) == []


# ── spec 033 US7: `autop`-labelled issues onto the board ─────────────────────


def _board_adds(world):
    return [a for a in world.actions() if a["kind"] == "board_add"]


def _outcome(api, delivery):
    with api.db.transaction() as conn:
        return conn.execute(
            "SELECT outcome FROM webhook_deliveries WHERE delivery_id = %s",
            (delivery,),
        ).fetchone()["outcome"]


def test_an_issue_opened_with_the_autop_label_is_added_as_todo(world, api):
    labels = ("autop", "P2")
    api.fake.issues[("acme/app", 7)] = issue(labels=labels)
    send(
        api,
        "issues",
        {"action": "opened", "issue": issue(labels=labels)},
        delivery="add-1",
    )
    (add,) = _board_adds(world)
    assert add["dedup_key"] == f"board-add:add-1:{world.project}:{APP['id']}#7"
    assert (add["state"], add["result"]["note"]) == ("done", "added as Todo")
    card = api.fake.card("acme", 1, "acme/app", 7)
    assert (card["status"], card["priority"]) == ("Todo", "P2")
    # Status and Priority on the returned item; never read back.
    assert [w["op"] for w in api.fake.graphql_writes] == ["add", "set", "set"]
    assert "board add planned for acme/app#7" in _outcome(api, "add-1")
    assert jobs(api) == []  # a P2 waits for the sweep


def test_adding_the_autop_label_adds_the_card_and_other_labels_do_not(world, api):
    api.fake.issues[("acme/app", 7)] = issue(labels=("P1", "autop"))
    for name in ("bug", "P1", "interactive"):
        send(
            api,
            "issues",
            {"action": "labeled", "label": {"name": name}, "issue": issue()},
        )
    assert _board_adds(world) == []
    assert api.fake.board_cards.get(("acme", 1), []) == []
    send(
        api,
        "issues",
        {
            "action": "labeled",
            "label": {"name": "autop"},
            "issue": issue(labels=("P1", "autop")),
        },
    )
    (add,) = _board_adds(world)
    assert add["payload"] == {"priority": "P1"}
    card = api.fake.card("acme", 1, "acme/app", 7)
    assert (card["status"], card["priority"]) == ("Todo", "P1")


def test_an_issue_already_on_the_board_is_left_alone(world, api):
    api.fake.issues[("acme/app", 7)] = issue(labels=("P1", "autop"))
    api.fake.add_card("acme", 1, "acme/app", 7, status="In Progress")
    send(
        api,
        "issues",
        {
            "action": "labeled",
            "label": {"name": "autop"},
            "issue": issue(labels=("P1", "autop")),
        },
    )
    (add,) = _board_adds(world)
    assert (add["state"], add["result"]["note"]) == ("done", "already on the board")
    assert api.fake.graphql_writes == []
    assert api.fake.card("acme", 1, "acme/app", 7)["status"] == "In Progress"


def test_an_item_without_a_status_is_recreated_as_sweepable(world, api):
    api.fake.issues[("acme/app", 7)] = issue(labels=("P1", "autop"))
    old = api.fake.add_card("acme", 1, "acme/app", 7, status="")
    send(
        api,
        "issues",
        {
            "action": "labeled",
            "label": {"name": "autop"},
            "issue": issue(labels=("P1", "autop")),
        },
    )
    (add,) = _board_adds(world)
    card = api.fake.card("acme", 1, "acme/app", 7)
    assert add["result"]["note"] == "added as Todo"
    assert [w["op"] for w in api.fake.graphql_writes] == [
        "delete",
        "add",
        "set",
        "set",
    ]
    assert card["id"] != old["id"]
    assert (card["status"], card["priority"]) == ("Todo", "P1")


def test_a_recreated_items_priority_is_retried_after_todo_succeeds(world, api):
    api.fake.issues[("acme/app", 7)] = issue(labels=("P1", "autop"))
    old = api.fake.add_card("acme", 1, "acme/app", 7, status="")
    api.fake.fail_board_writes.add("priority")
    send(
        api,
        "issues",
        {
            "action": "labeled",
            "label": {"name": "autop"},
            "issue": issue(labels=("P1", "autop")),
        },
    )
    (add,) = _board_adds(world)
    repaired = api.fake.card("acme", 1, "acme/app", 7)
    assert add["state"] == "pending"
    assert repaired["id"] != old["id"]
    assert (repaired["status"], repaired.get("priority")) == ("Todo", None)

    api.fake.fail_board_writes.clear()
    api.db.execute(
        "UPDATE plane_actions SET not_before = CURRENT_TIMESTAMP WHERE id = %s",
        (add["id"],),
    )
    world.run_actions()

    final = _board_adds(world)[0]
    repaired = api.fake.card("acme", 1, "acme/app", 7)
    assert (final["state"], final["result"]["note"]) == ("done", "added as Todo")
    assert (repaired["status"], repaired["priority"]) == ("Todo", "P1")
    assert [write["op"] for write in api.fake.graphql_writes] == [
        "delete",
        "add",
        "set",
        "set",
    ]


def test_an_issue_side_orphan_is_deleted_and_readded_from_the_board_view(world, api):
    api.fake.issues[("acme/app", 7)] = issue(labels=("P2", "autop"))
    old = api.fake.add_card("acme", 1, "acme/app", 7, status="Todo", priority="P2")
    api.fake.read_lag["listing"].add(("acme/app", 7))
    send(
        api,
        "issues",
        {
            "action": "labeled",
            "label": {"name": "autop"},
            "issue": issue(labels=("P2", "autop")),
        },
    )
    (add,) = _board_adds(world)
    card = api.fake.card("acme", 1, "acme/app", 7)
    assert add["result"]["note"] == "added as Todo"
    assert [w["op"] for w in api.fake.graphql_writes] == [
        "delete",
        "add",
        "set",
        "set",
    ]
    assert card["id"] != old["id"]
    assert (card["status"], card["priority"]) == ("Todo", "P2")


def test_a_lagging_membership_read_never_resets_a_claimed_card(world, api):
    # The P0 claim moved the card; a later `labeled autop` reads the issue's
    # items before they show it, and the add answers the existing item.
    api.fake.issues[("acme/app", 7)] = issue(labels=("P0", "autop"))
    api.fake.issues[("acme/app", 7)]["node_id"] = "I_7"
    api.fake.add_card("acme", 1, "acme/app", 7, status="In Progress")
    api.fake.read_lag["issue"].add(("acme/app", 7))
    send(
        api,
        "issues",
        {
            "action": "labeled",
            "label": {"name": "autop"},
            "issue": issue(labels=("P0", "autop")),
        },
    )
    (add,) = _board_adds(world)
    assert add["result"]["note"] == "already on the board"
    assert api.fake.graphql_writes == []
    assert api.fake.card("acme", 1, "acme/app", 7)["status"] == "In Progress"


@pytest.mark.parametrize(
    ("step", "writes"),
    [("add_item", ["add"]), ("set_status", ["add", "set"])],
)
def test_a_claim_lost_between_writes_stops_the_add(
    world, api, monkeypatch, step, writes
):
    """Constitution III: the claim is confirmed before each board write."""
    api.fake.issues[("acme/app", 7)] = issue(labels=("autop", "P2"))
    real = getattr(actions.board, step)

    def write_then_expire(*args):
        out = real(*args)
        api.db.execute(
            "UPDATE plane_actions SET not_before = CURRENT_TIMESTAMP "
            "- INTERVAL '1 second' WHERE kind = 'board_add'"
        )
        return out

    monkeypatch.setattr(actions.board, step, write_then_expire)
    send(api, "issues", {"action": "opened", "issue": issue(labels=("autop", "P2"))})
    (add,) = _board_adds(world)
    assert (add["state"], add["last_error"]) == (
        "skipped",
        "the action's claim is no longer current",
    )
    assert [w["op"] for w in api.fake.graphql_writes] == writes


def test_a_retro_proposal_is_added_like_any_autop_issue(world, api):
    labels = ("retro-proposal", "autop")
    api.fake.issues[("acme/control", 5)] = issue(number=5, labels=labels)
    send(
        api,
        "issues",
        {
            "action": "opened",
            "repository": {"id": CONTROL["id"], "full_name": "acme/control"},
            "issue": issue(number=5, labels=labels),
            "sender": {"login": "autop-atc[bot]", "type": "Bot"},
        },
    )
    (add,) = _board_adds(world)
    assert (add["number"], add["result"]["note"]) == (5, "added as Todo")
    assert api.fake.card("acme", 1, "acme/control", 5)["status"] == "Todo"


def test_a_control_repo_issue_is_added_too(world, api):
    labels = ("autop", "P3")
    api.fake.issues[("acme/control", 5)] = issue(number=5, labels=labels)
    send(
        api,
        "issues",
        {
            "action": "opened",
            "repository": {
                "id": CONTROL["id"],
                "full_name": "acme/control",
                "default_branch": "main",
            },
            "issue": issue(number=5, labels=labels),
        },
    )
    (add,) = _board_adds(world)
    assert (add["repo_id"], add["number"], add["state"]) == (CONTROL["id"], 5, "done")
    card = api.fake.card("acme", 1, "acme/control", 5)
    assert (card["status"], card["priority"]) == ("Todo", "P3")


def test_a_p0_issue_is_added_before_its_card_is_claimed(world, api):
    labels = ("autop", "P0")
    api.fake.issues[("acme/app", 7)] = issue(labels=labels)
    send(api, "issues", {"action": "opened", "issue": issue(labels=labels)})
    group = sorted(
        (a for a in world.actions() if a["group_key"].startswith("intake:")),
        key=lambda a: a["seq"],
    )
    assert [a["kind"] for a in group] == ["board_add", "card"]
    assert len({a["group_key"] for a in group}) == 1
    assert [a["state"] for a in group] == ["done", "done"]
    # The claim found the card the add put in Todo.
    card = api.fake.card("acme", 1, "acme/app", 7)
    assert (card["status"], card["priority"]) == ("In Progress", "P0")
    (job,) = jobs(api, "implement")
    assert (job["target"], job["priority"]) == ("acme/app#7", "P0")


def test_a_p0_claim_finds_the_added_card_while_the_listing_lags(world, api):
    labels = ("autop", "P0")
    api.fake.issues[("acme/app", 7)] = issue(labels=labels)
    api.fake.read_lag["listing"].add(("acme/app", 7))
    send(api, "issues", {"action": "opened", "issue": issue(labels=labels)})
    claim = next(a for a in world.actions() if a["kind"] == "card")
    assert (claim["state"], claim["result"]["note"]) == ("done", "card → In Progress")
    assert api.fake.card("acme", 1, "acme/app", 7)["status"] == "In Progress"


def test_a_p0_claim_never_overwrites_a_move_the_lagging_listing_hides(
    world, api, monkeypatch
):
    """Constitution V: a person moves the added card before the claim runs and
    the listing still omits it; the claim's `from` guard reads the item's
    current Status, not the Todo the add recorded."""
    labels = ("autop", "P0")
    api.fake.issues[("acme/app", 7)] = issue(labels=labels)
    api.fake.read_lag["listing"].add(("acme/app", 7))
    real = actions.board.items

    def moved_by_a_person(*args):
        cards = api.fake.board_cards.get(("acme", 1), [])
        card = next((item for item in cards if item["number"] == 7), None)
        if card is not None:
            card["status"] = "Blocked"
        return real(*args)

    monkeypatch.setattr(actions.board, "items", moved_by_a_person)
    send(api, "issues", {"action": "opened", "issue": issue(labels=labels)})
    (add,) = _board_adds(world)
    assert (add["result"]["item"], add["result"]["status"]) == (
        api.fake.card("acme", 1, "acme/app", 7)["id"],
        "Todo",
    )
    claim = next(a for a in world.actions() if a["kind"] == "card")
    assert (claim["state"], claim["result"]["note"]) == (
        "done",
        "card move skipped: status 'Blocked' is not Todo",
    )
    assert api.fake.card("acme", 1, "acme/app", 7)["status"] == "Blocked"
    assert [w["op"] for w in api.fake.graphql_writes] == ["add", "set", "set"]


@pytest.mark.parametrize("failing", ["human_task_epic", "builder"])
def test_a_failed_p0_read_keeps_the_board_add(world, api, monkeypatch, failing):
    """FR-024: a GitHub read failure of the P0 start drops the start only; the
    add needs none of those reads and the sweep starts the Todo card."""
    from atc.flows import followups, intake
    from atc.github.client import GitHubError

    def fail(*args, **kw):
        raise GitHubError(403, "GET /repos/{repo}/issues/{number}")

    if failing == "builder":
        monkeypatch.setattr(followups, "build", fail)
    else:
        monkeypatch.setattr(intake, "human_task_epic", fail)
    labels = ("autop", "P0")
    api.fake.issues[("acme/app", 7)] = issue(labels=labels)
    send(
        api,
        "issues",
        {"action": "opened", "issue": issue(labels=labels)},
        delivery="p0-fail",
    )
    assert [a["kind"] for a in world.actions()] == ["board_add"]
    assert world.actions()[0]["result"]["note"] == "added as Todo"
    assert api.fake.card("acme", 1, "acme/app", 7)["status"] == "Todo"
    assert jobs(api) == []
    outcome = _outcome(api, "p0-fail")
    assert "GitHub read failed (403); no P0 start queued" in outcome
    assert "board add planned for acme/app#7" in outcome


def test_two_projects_each_add_and_claim_their_own_card(world, api):
    """FR-027: two projects of one workspace cover the repository; each plans
    its add and, after it, its own claim — neither dedup key swallows the
    other's — and each board's card ends In Progress."""
    api.fake.add_board("acme", 2, "PVT_2")
    body = {
        "name": "Q",
        "slug": "q",
        "org_id": ACME["id"],
        "board_number": 2,
        "control_repo_id": CONTROL["id"],
        "repo_ids": [APP["id"]],
    }
    r = world.who.post(world.who.ws("/projects"), json=body)
    assert r.status_code == 201, r.text
    other = r.json()["id"]
    labels = ("autop", "P0")
    api.fake.issues[("acme/app", 7)] = issue(labels=labels)
    send(
        api,
        "issues",
        {"action": "opened", "issue": issue(labels=labels)},
        delivery="two",
    )
    rows = sorted(world.actions(), key=lambda a: a["seq"])
    by_project = {
        pid: [
            (a["kind"], a["dedup_key"])
            for a in rows
            if str(a["project_id"]) == str(pid)
        ]
        for pid in (world.project, other)
    }
    for pid in (world.project, other):
        assert by_project[pid] == [
            ("board_add", f"board-add:two:{pid}:{APP['id']}#7"),
            ("card", f"claim:two:{pid}:{APP['id']}#7"),
        ]
    assert all(a["state"] == "done" for a in rows)
    for board in (1, 2):
        card = api.fake.card("acme", board, "acme/app", 7)
        assert (card["status"], card["priority"]) == ("In Progress", "P0")
    # One implement per issue in the workspace, as before.
    assert len(jobs(api, "implement")) == 1


def test_a_claim_reads_only_its_own_projects_board_add(world, api):
    """FR-027: an intake group is shared by every project of the workspace
    covering the repository; the claim's fallback never takes another
    project's board item."""
    from atc.store import actions as store

    api.fake.add_board("acme", 2, "PVT_2")
    body = {
        "name": "Q",
        "slug": "q",
        "org_id": ACME["id"],
        "board_number": 2,
        "control_repo_id": CONTROL["id"],
        "repo_ids": [APP["id"]],
    }
    r = world.who.post(world.who.ws("/projects"), json=body)
    assert r.status_code == 201, r.text
    other = r.json()["id"]
    ws, group = world.workspace_id, "intake:two-projects"

    def add(project, dedup, kind, number=7, **payload):
        with api.db.transaction() as conn:
            store.plan(
                conn,
                ws,
                project,
                group,
                [store.Planned(kind, dedup, APP["id"], number, payload)],
            )
        return next(a for a in world.actions() if a["dedup_key"] == dedup)

    def done(row, result):
        api.db.execute(
            "UPDATE plane_actions SET state = 'done', result = %s WHERE id = %s",
            (Jsonb(result), row["id"]),
        )

    done(add(world.project, "add-p", "board_add"), {"item": "PVTI_P"})
    done(add(other, "add-q", "board_add"), {"item": "PVTI_Q"})
    done(add(world.project, "add-p8", "board_add", number=8), {"item": "PVTI_P8"})
    claim = add(world.project, "claim-p", "card", to="In Progress")
    action = store.Action(
        id=claim["id"],
        workspace_id=str(claim["workspace_id"]),
        project_id=str(claim["project_id"]),
        job_id=None,
        kind="card",
        repo_id=APP["id"],
        number=7,
        payload=claim["payload"],
        attempts=0,
        result={},
        reconcile=False,
    )
    assert store.earlier_result(api.db, action, "board_add") == {"item": "PVTI_P"}


def test_a_failed_board_read_is_best_effort(world, api):
    labels = ("autop", "P0")
    api.fake.issues[("acme/app", 7)] = issue(labels=labels)
    api.fake.add_card("acme", 1, "acme/app", 7, status="Todo")  # a person's
    api.fake.fail_board_reads = 1
    send(
        api,
        "issues",
        {"action": "opened", "issue": issue(labels=labels)},
        delivery="add-fail",
    )
    (add,) = _board_adds(world)
    assert add["state"] == "done"
    note = add["result"]["note"]
    assert note.startswith("best effort:")
    assert "issue project items (FORBIDDEN)" in note
    assert "board add planned for acme/app#7" in _outcome(api, "add-fail")
    # The group goes on: the claim still moves the card a person added.
    assert api.fake.card("acme", 1, "acme/app", 7)["status"] == "In Progress"
    assert len(jobs(api, "implement")) == 1


@pytest.mark.parametrize(
    ("fail", "writes", "claimed"),
    [
        ("add", [], "card not found for acme/app#7"),
        ("status", ["add"], "card move skipped: status '' is not Todo"),
        ("priority", ["add", "set", "set"], "card → In Progress"),
    ],
)
def test_a_failed_board_write_is_best_effort(world, api, fail, writes, claimed):
    """S7.6: an add, Status or Priority write that fails ends the add as done
    with a note; the group goes on to the P0 claim."""
    labels = ("autop", "P0")
    api.fake.issues[("acme/app", 7)] = issue(labels=labels)
    api.fake.fail_board_writes.add(fail)
    send(
        api,
        "issues",
        {"action": "opened", "issue": issue(labels=labels)},
        delivery="write-fail",
    )
    (add,) = _board_adds(world)
    assert add["state"] == "done"
    assert add["result"]["note"].startswith("best effort:")
    assert [w["op"] for w in api.fake.graphql_writes] == writes
    assert "board add planned for acme/app#7" in _outcome(api, "write-fail")
    claim = next(a for a in world.actions() if a["kind"] == "card")
    assert (claim["state"], claim["result"]["note"]) == ("done", claimed)
    assert len(jobs(api, "implement")) == 1


@pytest.mark.parametrize("status", ["", "In Progress", None])
def test_membership_is_read_past_the_first_page_of_items(world, api, status):
    """FR-026: the issue sits on 50 other boards, so the project's board is on
    the second page of its items; absent, every page is read before adding."""
    api.fake.issues[("acme/app", 7)] = issue(labels=("P1", "autop"))
    for n in range(100, 150):
        api.fake.add_board("acme", n, f"PVT_{n}")
        api.fake.add_card("acme", n, "acme/app", 7, status="Done")
    if status is not None:
        api.fake.add_card("acme", 1, "acme/app", 7, status=status)
    send(
        api,
        "issues",
        {
            "action": "labeled",
            "label": {"name": "autop"},
            "issue": issue(labels=("P1", "autop")),
        },
    )
    (add,) = _board_adds(world)
    card = api.fake.card("acme", 1, "acme/app", 7)
    if status is None:
        assert add["result"]["note"] == "added as Todo"
        assert [w["op"] for w in api.fake.graphql_writes] == ["add", "set", "set"]
        assert (card["status"], card["priority"]) == ("Todo", "P1")
    elif status == "":
        assert add["result"]["note"] == "added as Todo"
        assert [w["op"] for w in api.fake.graphql_writes] == [
            "delete",
            "add",
            "set",
            "set",
        ]
        assert (card["status"], card["priority"]) == ("Todo", "P1")
    else:
        assert add["result"]["note"] == "already on the board"
        assert api.fake.graphql_writes == []
        assert card["status"] == status


@pytest.mark.parametrize("hollow", ["absent", None])
def test_a_page_without_its_pagination_writes_nothing(world, api, monkeypatch, hollow):
    """FR-026: a first page of the issue's items that does not say whether
    another follows is unreadable membership, never the last page: the
    board's card without a Status (on the second page) is not added over
    with Todo, and nothing is written."""
    fake = api.fake
    fake.issues[("acme/app", 7)] = issue(labels=("P1", "autop"))
    for n in range(100, 150):
        fake.add_board("acme", n, f"PVT_{n}")
        fake.add_card("acme", n, "acme/app", 7, status="Done")
    fake.add_card("acme", 1, "acme/app", 7, status="")
    real = fake._issue_project_items

    def without_has_next(bearer, body):
        data = real(bearer, body).json()
        page = data["data"]["repository"]["issue"]["projectItems"]["pageInfo"]
        if hollow == "absent":
            del page["hasNextPage"]
        else:
            page["hasNextPage"] = hollow
        return httpx.Response(200, json=data)

    monkeypatch.setattr(fake, "_issue_project_items", without_has_next)
    send(
        api,
        "issues",
        {
            "action": "labeled",
            "label": {"name": "autop"},
            "issue": issue(labels=("P1", "autop")),
        },
    )
    (add,) = _board_adds(world)
    assert add["state"] == "done"
    assert add["result"]["note"].startswith("best effort:")
    assert "no hasNextPage" in add["result"]["note"]
    assert fake.graphql_writes == []
    assert fake.card("acme", 1, "acme/app", 7)["status"] == ""


def test_overlapping_adds_of_one_issue_are_serialised(world, api, monkeypatch):
    """S7.5: an issue opened with `autop` and `P0` also gets `labeled autop`,
    so two adds in two groups. The second waits for the first to finish
    before its membership read, then finds the item: it never answers a fresh
    item without Status and writes Todo over the claim."""
    from atc.store import actions as store

    api.fake.issues[("acme/app", 7)] = issue(labels=("autop", "P0"))
    ws, svc = world.workspace_id, api.app.state.services
    add = {"priority": "P0"}
    with api.db.transaction() as conn:
        store.plan(
            conn,
            ws,
            world.project,
            "intake:opened",
            [
                store.Planned("board_add", "add-opened", APP["id"], 7, add),
                store.Planned(
                    "card",
                    "claim-opened",
                    APP["id"],
                    7,
                    {"to": "In Progress", "from": ["Todo"]},
                ),
            ],
        )
        store.plan(
            conn,
            ws,
            world.project,
            "intake:labeled",
            [store.Planned("board_add", "add-labeled", APP["id"], 7, add)],
        )
    (first,) = store.claim_due(api.db, 1)
    (second,) = store.claim_due(api.db, 1)
    assert (first.kind, second.kind) == ("board_add", "board_add")
    real = actions.board.issue_board_item
    reads, read, go = [], threading.Event(), threading.Event()

    def membership(*args):
        reads.append(args)
        out = real(*args)
        if len(reads) == 1:  # the first add pauses after its read
            read.set()
            assert go.wait(10)
        return out

    def waiting_on_the_lock():
        with api.db.transaction() as conn:
            return conn.execute(
                "SELECT count(*) AS n FROM pg_locks WHERE locktype = 'advisory' "
                "AND NOT granted AND database = "
                "(SELECT oid FROM pg_database WHERE datname = current_database())"
            ).fetchone()["n"]

    monkeypatch.setattr(actions.board, "issue_board_item", membership)
    with concurrent.futures.ThreadPoolExecutor(2) as pool:
        a = pool.submit(actions.execute, svc, first)
        assert read.wait(10)
        b = pool.submit(actions.execute, svc, second)
        deadline = time.monotonic() + 10
        while not waiting_on_the_lock() and time.monotonic() < deadline:
            time.sleep(0.02)
        assert waiting_on_the_lock() == 1
        assert len(reads) == 1  # the second has not read membership yet
        go.set()
        assert (a.result(10), b.result(10)) == ("done", "done")
    world.run_actions()  # the claim
    rows = {r["dedup_key"]: r for r in world.actions()}
    assert rows["add-opened"]["result"]["note"] == "added as Todo"
    assert rows["add-labeled"]["result"]["note"] == "already on the board"
    assert rows["claim-opened"]["result"]["note"] == "card → In Progress"
    assert [w["op"] for w in api.fake.graphql_writes] == ["add", "set", "set", "set"]
    card = api.fake.card("acme", 1, "acme/app", 7)
    assert (card["status"], card["priority"]) == ("In Progress", "P0")


def test_a_duplicate_opened_delivery_plans_one_add(world, api):
    labels = ("autop", "P2")
    api.fake.issues[("acme/app", 7)] = issue(labels=labels)
    payload = {"action": "opened", "issue": issue(labels=labels)}
    assert send(api, "issues", payload, delivery="dup-add") == "applied"
    assert send(api, "issues", payload, delivery="dup-add") == "duplicate"
    assert len(_board_adds(world)) == 1
    assert [w["op"] for w in api.fake.graphql_writes].count("add") == 1


def test_board_add_is_registered_as_best_effort():
    assert "board_add" in actions.HANDLERS
    assert "board_add" in actions.BEST_EFFORT


def test_removing_the_question_label_resumes_up_to_the_cap(world, api):
    api.fake.issues[("acme/app", 7)] = issue()
    removal = {
        "action": "unlabeled",
        "label": {"name": "blocked-on-question"},
        "issue": issue(),
    }
    send(api, "issues", removal)
    assert [j["kind"] for j in jobs(api)] == ["implement"]
    assert world.counter("question:acme/app#7") == 1
    api.db.execute(
        "UPDATE retry_state SET attempts = 3 WHERE state_key = 'question:acme/app#7'"
    )
    api.db.execute("UPDATE jobs SET state = 'succeeded'")
    send(api, "issues", removal)
    assert len(jobs(api, "implement")) == 1
    body = api.fake.comments[("acme/app", 7)][-1]["body"]
    assert "question/resume loop reached its cap of 3 resumes" in body


@pytest.mark.parametrize("path", ["p0", "question-resume"])
def test_p0_and_question_resume_note_a_builder_hold_refusal(world, api, path):
    """Spec 026 S2.4: the payload's labels are clear but the live issue is
    held; the builder refuses and the delivery records a note, not an error
    (no job, no card claim, no resume charged)."""
    api.fake.issues[("acme/app", 7)] = issue(labels=("P0", "needs-human"))
    api.fake.add_card("acme", 1, "acme/app", 7, status="Todo")
    payload = (
        {"action": "opened", "issue": issue(labels=("P0",))}
        if path == "p0"
        else {
            "action": "unlabeled",
            "label": {"name": "blocked-on-question"},
            "issue": issue(),
        }
    )
    assert send(api, "issues", payload, delivery=f"held-{path}") == "applied"
    assert jobs(api) == []
    with api.db.transaction() as conn:
        outcome = conn.execute(
            "SELECT outcome FROM webhook_deliveries WHERE delivery_id = %s",
            (f"held-{path}",),
        ).fetchone()["outcome"]
    assert "implement refused: #7 carries the needs-human label" in outcome
    assert api.fake.card("acme", 1, "acme/app", 7)["status"] == "Todo"
    assert world.counter("question:acme/app#7") == 0


def test_a_bot_removing_the_question_label_is_ignored(world, api):
    send(
        api,
        "issues",
        {
            "action": "unlabeled",
            "label": {"name": "blocked-on-question"},
            "issue": issue(),
            "sender": {"login": "autop-coder[bot]"},
        },
    )
    assert jobs(api) == []


def _needs_human_removed(**over):
    return {
        "action": "unlabeled",
        "label": {"name": "needs-human"},
        "issue": issue(),
        **over,
    }


def test_removing_needs_human_releases_a_freeform_blocked_card(world, api):
    api.fake.add_card("acme", 1, "acme/app", 7, status="Blocked")
    send(api, "issues", _needs_human_removed())
    assert api.fake.card("acme", 1, "acme/app", 7)["status"] == "Todo"
    assert jobs(api) == []  # the sweep picks it like any Todo card


@pytest.mark.parametrize(
    "over, native",
    [
        ({"issue": issue(body="Blocked-by: #8")}, []),
        ({}, [{"number": 8, "state": "open"}]),
        ({"sender": {"login": "autop-atc[bot]"}}, []),
        ({"issue": issue(state="closed")}, []),
    ],
    ids=["body-blocker", "native-blocker", "bot-sender", "closed"],
)
def test_needs_human_removal_keeps_structured_or_bot_blocks(world, api, over, native):
    api.fake.dependencies[("acme/app", 7)] = native
    api.fake.add_card("acme", 1, "acme/app", 7, status="Blocked")
    send(api, "issues", _needs_human_removed(**over))
    assert api.fake.card("acme", 1, "acme/app", 7)["status"] == "Blocked"


def test_needs_human_removal_never_moves_a_card_out_of_another_status(world, api):
    api.fake.add_card("acme", 1, "acme/app", 7, status="In Progress")
    send(api, "issues", _needs_human_removed())
    assert api.fake.card("acme", 1, "acme/app", 7)["status"] == "In Progress"


def test_closing_the_last_sub_issue_finalizes_the_epic(world, api):
    fake = api.fake
    fake.issues[("acme/app", 40)] = issue(
        40, labels=("epic",), body="Integration branch: `epic/x`"
    )
    fake.branches.add(("acme/app", "epic/x"))
    fake.parents[("acme/app", 7)] = {
        "number": 40,
        "state": "open",
        "labels": [{"name": "epic"}],
        "repository_url": "https://api.github.test/repos/acme/app",
    }
    fake.subs[("acme/app", 40)] = [{"number": 7, "state": "closed"}]
    send(api, "issues", {"action": "closed", "issue": issue(state="closed")})
    (job,) = jobs(api, "epic_finalize")
    assert job["target"] == "acme/app#40"


# ── closed → Done, reopened → Todo (F033-3) ──────────────────────────────────


def card_actions(world):
    return [a for a in world.actions() if a["kind"] == "card"]


@pytest.mark.parametrize(
    "status", ["Todo", "In Progress", "Ready for Review", "Blocked"]
)
def test_a_closed_issue_moves_its_card_to_done_from_any_column(world, api, status):
    fake = api.fake
    fake.add_card("acme", 1, "acme/app", 7, status=status)
    fake.issues[("acme/app", 40)] = issue(
        40, labels=("epic",), body="Integration branch: `epic/x`"
    )
    fake.branches.add(("acme/app", "epic/x"))
    fake.parents[("acme/app", 7)] = {
        "number": 40,
        "state": "open",
        "labels": [{"name": "epic"}],
        "repository_url": "https://api.github.test/repos/acme/app",
    }
    fake.subs[("acme/app", 40)] = [{"number": 7, "state": "closed"}]
    send(
        api,
        "issues",
        {"action": "closed", "issue": issue(state="closed")},
        delivery="d-close",
    )
    world.run_actions()
    (action,) = card_actions(world)
    assert action["dedup_key"] == f"done:d-close:{world.project}:{APP['id']}#7"
    assert action["group_key"] == "intake:d-close"
    assert action["state"] == "done"
    assert fake.card("acme", 1, "acme/app", 7)["status"] == "Done"
    (job,) = jobs(api, "epic_finalize")  # the finalize check still runs
    assert job["target"] == "acme/app#40"


def test_a_failed_finalize_read_keeps_the_closed_cards_move(world, api, monkeypatch):
    from atc.flows import intake
    from atc.github.client import GitHubError

    def unreadable(w, number):
        raise GitHubError(403, "GET /repos/{repo}/branches/{branch}")

    monkeypatch.setattr(intake, "maybe_finalize_epic", unreadable)
    api.fake.add_card("acme", 1, "acme/app", 7, status="Blocked")
    send(api, "issues", {"action": "closed", "issue": issue(state="closed")})
    world.run_actions()
    (action,) = card_actions(world)
    assert action["state"] == "done"
    assert api.fake.card("acme", 1, "acme/app", 7)["status"] == "Done"
    assert jobs(api) == []


def test_a_closed_issue_already_done_writes_nothing(world, api):
    api.fake.add_card("acme", 1, "acme/app", 7, status="Done")
    writes = len(api.fake.graphql_writes)
    send(api, "issues", {"action": "closed", "issue": issue(state="closed")})
    world.run_actions()
    (action,) = card_actions(world)
    assert action["state"] == "done"
    assert action["result"]["note"] == (
        "card move skipped: status 'Done' is not Todo or In Progress or "
        "Ready for Review or Blocked"
    )
    assert len(api.fake.graphql_writes) == writes
    assert api.fake.card("acme", 1, "acme/app", 7)["status"] == "Done"


def test_a_reopened_issue_returns_its_card_to_todo(world, api):
    api.fake.add_card("acme", 1, "acme/app", 7, status="Done")
    outcome = send(
        api, "issues", {"action": "reopened", "issue": issue()}, delivery="d-reopen"
    )
    assert outcome == "applied"
    world.run_actions()
    (action,) = card_actions(world)
    assert action["dedup_key"] == f"reopen:d-reopen:{world.project}:{APP['id']}#7"
    assert api.fake.card("acme", 1, "acme/app", 7)["status"] == "Todo"
    assert jobs(api) == []  # the sweep picks it like any Todo card


@pytest.mark.parametrize(
    "status", ["In Progress", "Todo", "Ready for Review", "Blocked"]
)
def test_a_reopened_issue_in_progress_is_left_alone(world, api, status):
    api.fake.add_card("acme", 1, "acme/app", 7, status=status)
    writes = len(api.fake.graphql_writes)
    send(api, "issues", {"action": "reopened", "issue": issue()})
    world.run_actions()
    (action,) = card_actions(world)
    assert action["result"]["note"] == (
        f"card move skipped: status {status!r} is not Done"
    )
    assert len(api.fake.graphql_writes) == writes
    assert api.fake.card("acme", 1, "acme/app", 7)["status"] == status


@pytest.mark.parametrize("action", ["closed", "reopened"])
def test_a_closed_issue_without_a_card_records_not_found(world, api, action):
    writes = len(api.fake.graphql_writes)
    state = "closed" if action == "closed" else "open"
    send(api, "issues", {"action": action, "issue": issue(state=state)})
    world.run_actions()
    (row,) = card_actions(world)
    assert row["state"] == "done"
    assert row["result"]["note"] == "card not found for acme/app#7"
    assert len(api.fake.graphql_writes) == writes
    assert jobs(api) == []


def test_a_duplicate_closed_delivery_plans_one_action(world, api):
    api.fake.add_card("acme", 1, "acme/app", 7, status="Blocked")
    payload = {"action": "closed", "issue": issue(state="closed")}
    assert send(api, "issues", payload, delivery="d-dup") == "applied"
    assert send(api, "issues", payload, delivery="d-dup") == "duplicate"
    world.run_actions()
    (action,) = card_actions(world)
    assert action["dedup_key"] == f"done:d-dup:{world.project}:{APP['id']}#7"
    assert api.fake.card("acme", 1, "acme/app", 7)["status"] == "Done"
    assert [w["value"] for w in api.fake.graphql_writes if w.get("op") == "set"] == [
        "Done"
    ]


@pytest.mark.parametrize(
    ("action", "before", "after"),
    [("closed", "Blocked", "Done"), ("reopened", "Done", "Todo")],
)
def test_two_projects_sharing_the_repository_each_move_their_card(
    world, api, action, before, after
):
    api.fake.add_board("acme", 2, "PVT_2")
    body = {
        "name": "Q",
        "slug": "q",
        "org_id": ACME["id"],
        "board_number": 2,
        "control_repo_id": 8802,
        "repo_ids": [APP["id"]],
        "config": {},
    }
    r = world.who.post(world.who.ws("/projects"), json=body)
    assert r.status_code == 201, r.text
    other = r.json()["id"]
    api.fake.add_card("acme", 1, "acme/app", 7, status=before)
    api.fake.add_card("acme", 2, "acme/app", 7, status=before)
    state = "closed" if action == "closed" else "open"
    payload = {"action": action, "issue": issue(state=state)}
    assert send(api, "issues", payload, delivery="d-both") == "applied"
    world.run_actions()
    step = "done" if action == "closed" else "reopen"
    assert sorted(a["dedup_key"] for a in card_actions(world)) == sorted(
        f"{step}:d-both:{p}:{APP['id']}#7" for p in (world.project, other)
    )
    assert all(a["state"] == "done" for a in card_actions(world))
    assert api.fake.card("acme", 1, "acme/app", 7)["status"] == after
    assert api.fake.card("acme", 2, "acme/app", 7)["status"] == after


@pytest.mark.parametrize("lost", ["paused", "ownership"])
def test_a_paused_project_plans_no_card_move(world, api, lost):
    api.fake.add_card("acme", 1, "acme/app", 7, status="Ready for Review")
    api.fake.add_card("acme", 1, "acme/app", 8, status="Done")
    if lost == "paused":
        r = world.who.patch(
            world.who.ws(f"/projects/{world.project}"), json={"status": "paused"}
        )
        assert r.status_code == 200, r.text
    else:
        api.db.execute("UPDATE workspace_orgs SET role = 'member'")
    assert (
        send(api, "issues", {"action": "closed", "issue": issue(state="closed")})
        == "no project"
    )
    assert send(api, "issues", {"action": "reopened", "issue": issue(8)}) == (
        "no project"
    )
    world.run_actions()
    assert world.actions() == []
    assert api.fake.card("acme", 1, "acme/app", 7)["status"] == "Ready for Review"
    assert api.fake.card("acme", 1, "acme/app", 8)["status"] == "Done"


# ── comments on issues ───────────────────────────────────────────────────────


def _issue_comment(number=7, body="please also do y", login="bob", labels=("P1",)):
    return {
        "action": "created",
        "issue": issue(number, labels=labels),
        "comment": {
            "id": 501,
            "body": body,
            "user": {"login": login},
            "author_association": "MEMBER",
        },
    }


def test_a_human_comment_on_a_managed_issue_is_answered(world, api):
    api.fake.issues[("acme/app", 7)] = issue()
    api.fake.issue_comment_by_id[("acme/app", 501)] = {
        "id": 501,
        "body": "please also do y",
        "issue_url": "https://api.github.test/repos/acme/app/issues/7",
    }
    send(api, "issue_comment", _issue_comment())
    assert [j["kind"] for j in jobs(api)] == ["address_issue_comment"]


@pytest.mark.parametrize(
    ("assoc", "permission"),
    [
        ("NONE", "write"),  # an outsider on a public repo
        ("CONTRIBUTOR", "write"),
        ("MEMBER", "read"),  # an org member who cannot push here
        ("COLLABORATOR", "triage"),
    ],
)
def test_an_issue_comment_without_write_standing_starts_nothing(
    world, api, assoc, permission
):
    """An `address_issue_comment` job pushes with the Coder App's token, so
    only someone who could push themselves may start one: the association
    pre-filters, the live permission decides."""
    api.fake.issues[("acme/app", 7)] = issue()
    api.fake.permissions[("acme/app", "eve")] = permission
    payload = _issue_comment(login="eve")
    payload["comment"]["author_association"] = assoc
    send(api, "issue_comment", payload)
    assert jobs(api) == []


def test_an_unreadable_permission_refuses_the_issue_comment(world, api, monkeypatch):
    from atc.flows import intake as intake_flow
    from atc.github.client import GitHubUnavailable

    def unavailable(*_a, **_k):
        raise GitHubUnavailable(503, "GET permission")

    monkeypatch.setattr(intake_flow.github_reads, "has_write_access", unavailable)
    api.fake.issues[("acme/app", 7)] = issue()
    send(api, "issue_comment", _issue_comment())
    assert jobs(api) == []


@pytest.mark.parametrize(
    "over",
    [
        {"login": "some-bot[bot]"},
        {"body": "<!-- autop -->\ndone"},
        {"body": "  "},
        {"labels": ()},
        {"labels": ("P1", "needs-human")},
    ],
)
def test_issue_comment_gates(world, api, over):
    send(api, "issue_comment", _issue_comment(**over))
    assert jobs(api) == []


# ── pull requests ────────────────────────────────────────────────────────────


def _pr(
    number=12,
    *,
    sha=SHA,
    draft=False,
    labels=("autop",),
    base="main",
    ref="feat/issue-7",
):
    return {
        "number": number,
        "state": "open",
        "draft": draft,
        "labels": [{"name": n} for n in labels],
        "head": {"sha": sha, "ref": ref, "repo": {"full_name": "acme/app"}},
        "base": {"ref": base},
        "body": "Closes #7",
    }


def test_declared_gate_handoff_comment_never_starts_coder_work(world, api):
    api.fake.add_pull("acme/app", 12, sha=SHA)
    payload = {
        "action": "created",
        "issue": {"number": 12, "pull_request": {}, "labels": [{"name": "autop"}]},
        "comment": {
            "id": 601,
            "body": (
                "<!-- autop -->\nDeclared CI gate `shellcheck` (check `shell`) "
                "never ran.\n\n<!-- autop-action:123 -->"
            ),
            # The marker is authoritative even if a delivery does not carry
            # GitHub's usual Bot actor type or `[bot]` suffix.
            "user": {"login": "autop-atc", "type": "User"},
            "author_association": "NONE",
        },
    }

    send(api, "issue_comment", payload, delivery="missing-gate-1")
    send(api, "issue_comment", payload, delivery="missing-gate-redelivery")

    assert jobs(api) == []


def test_a_ready_pr_is_reviewed_and_a_draft_is_not(world, api):
    api.fake.add_pull("acme/app", 12, sha=SHA)
    send(api, "pull_request", {"action": "opened", "pull_request": _pr(draft=True)})
    assert jobs(api) == []
    send(api, "pull_request", {"action": "ready_for_review", "pull_request": _pr()})
    (job,) = jobs(api, "pr_review")
    assert job["packet"]["pr"]["head_sha"] == SHA


@pytest.mark.parametrize("legacy_ci_policy", [None, True, False])
def test_a_review_starts_before_ci_and_green_does_not_duplicate_it(
    api, legacy_ci_policy
):
    World(
        api,
        {
            "agents": {"flows": {"pr_review": {"runtime": "claude"}}},
            "review_ci": {}
            if legacy_ci_policy is None
            else {"acme/app": legacy_ci_policy},
        },
    )
    fake = api.fake
    fake.add_pull("acme/app", 12, sha=SHA)
    fake.rollups[("acme/app", 12)] = [
        {
            "__typename": "CheckRun",
            "name": "ci",
            "status": "IN_PROGRESS",
            "conclusion": None,
        }
    ]
    send(api, "pull_request", {"action": "opened", "pull_request": _pr()})
    assert [j["kind"] for j in jobs(api)] == ["pr_review"]
    fake.rollups[("acme/app", 12)] = [
        {
            "__typename": "CheckRun",
            "name": "ci",
            "status": "COMPLETED",
            "conclusion": "SUCCESS",
        }
    ]
    run = {
        "conclusion": "success",
        "head_sha": SHA,
        "head_branch": "feat/issue-7",
        "pull_requests": [{"number": 12}],
        "event": "pull_request",
    }
    send(api, "workflow_run", {"action": "completed", "workflow_run": run})
    assert [j["kind"] for j in jobs(api)] == ["pr_review"]


def test_only_coder_pushes_re_review_a_feature_pr(world, api):
    api.fake.add_pull("acme/app", 12, sha=MOVED)
    push = {"action": "synchronize", "pull_request": _pr(sha=MOVED)}
    send(api, "pull_request", push)
    assert jobs(api) == []
    send(api, "pull_request", push | {"sender": {"login": "autop-coder[bot]"}})
    assert [j["packet"]["pr"]["head_sha"] for j in jobs(api, "pr_review")] == [MOVED]


def test_a_reviewer_mention_by_a_member_forces_a_review(world, api):
    api.fake.add_pull("acme/app", 12, sha=SHA, labels=())
    comment = {
        "action": "created",
        "issue": {"number": 12, "pull_request": {}, "labels": [], "state": "open"},
        "comment": {
            "id": 600,
            "body": "@autop-reviewer please look again",
            "user": {"login": "bob"},
            "author_association": "CONTRIBUTOR",
        },
    }
    send(api, "issue_comment", comment)
    assert jobs(api) == []
    comment["comment"]["author_association"] = "OWNER"
    send(api, "issue_comment", comment)
    (job,) = jobs(api, "pr_review")
    assert job["packet"]["forced"] is True


def _mention(pr_state="open", head_repo="acme/app"):
    return {
        "action": "created",
        "issue": {"number": 12, "pull_request": {}, "labels": [], "state": pr_state},
        "comment": {
            "id": 55,
            "body": "@autop-coder rename x",
            "user": {"login": "bob"},
            "author_association": "MEMBER",
        },
    }


def test_a_coder_mention_becomes_an_address_review_round(world, api):
    fake = api.fake
    fake.add_pull("acme/app", 12, sha=SHA, labels=())
    fake.issue_comment_by_id[("acme/app", 55)] = {
        "id": 55,
        "body": "@autop-coder rename x",
        "user": {"login": "bob"},
        "issue_url": "https://api.github.test/repos/acme/app/issues/12",
    }
    send(api, "issue_comment", _mention())
    (job,) = jobs(api, "address_review")
    assert job["packet"]["source"] == "mention"


def test_a_mention_on_a_closed_pr_is_refused_once(world, api):
    api.fake.add_pull("acme/app", 12, sha=SHA, state="closed")
    send(api, "issue_comment", _mention(), delivery="m1")
    send(api, "issue_comment", _mention(), delivery="m2")
    refusals = [
        c for c in api.fake.comments[("acme/app", 12)] if "mention-refused" in c["body"]
    ]
    assert len(refusals) == 1 and "reason=closed" in refusals[0]["body"]
    assert jobs(api) == []


def test_a_reviewer_request_changes_starts_a_bot_round(world, api):
    fake = api.fake
    fake.add_pull("acme/app", 12, sha=SHA)
    fake.reviews[("acme/app", 12)] = [
        {
            "id": 77,
            "body": "- BLOCKING: fix the bug",
            "state": "CHANGES_REQUESTED",
            "user": {"login": "autop-reviewer[bot]"},
        }
    ]
    review = {
        "action": "submitted",
        "review": {
            "id": 77,
            "state": "changes_requested",
            "body": "- BLOCKING: fix the bug",
            "user": {"login": "autop-reviewer[bot]"},
        },
        "pull_request": _pr(),
    }
    send(api, "pull_request_review", review)
    (job,) = jobs(api, "address_review")
    assert job["packet"]["source"] == "bot" and job["packet"]["review_id"] == 77


def test_a_late_label_replays_the_reviewers_feedback(world, api):
    fake = api.fake
    fake.add_pull("acme/app", 12, sha=SHA)
    fake.reviews[("acme/app", 12)] = [
        {
            "id": 78,
            "body": "- BLOCKING: add a test",
            "state": "CHANGES_REQUESTED",
            "user": {"login": "autop-reviewer[bot]"},
            "submitted_at": "2026-09-26T10:00:00Z",
        }
    ]
    send(
        api,
        "pull_request",
        {"action": "labeled", "label": {"name": "autop"}, "pull_request": _pr()},
    )
    (job,) = jobs(api, "address_review")
    assert job["packet"]["review_id"] == 78


def test_removing_needs_human_forces_a_review_only_for_writers(world, api):
    api.fake.add_pull("acme/app", 12, sha=SHA)
    removal = {
        "action": "unlabeled",
        "label": {"name": "needs-human"},
        "pull_request": _pr(),
    }
    api.fake.permissions[("acme/app", "bob")] = "none"
    api.db.execute(
        "INSERT INTO escalations (workspace_id, scope, reason, project_id) "
        "VALUES (%s, 'pr:acme/app#12', 'ci-fix-retry-cap', %s)",
        (world.workspace_id, world.project),
    )
    send(api, "pull_request", removal)
    assert jobs(api) == []  # bob has no write access
    with api.db.transaction() as conn:
        status = conn.execute("SELECT status FROM escalations").fetchone()["status"]
    assert status == "resolved"  # the hand-off is over either way
    api.fake.permissions[("acme/app", "bob")] = "write"
    send(api, "pull_request", removal)
    assert jobs(api, "pr_review")[0]["packet"]["forced"] is True


def test_removing_needs_human_from_a_red_pr_fixes_ci_before_reviewing(world, api):
    # shop-admin#194: the failing run arrived while the label held, so its
    # ci_fix was refused; the removal is the only event left to resume it.
    api.fake.add_pull("acme/app", 12, sha=SHA)
    api.fake.default_conclusion = "FAILURE"
    api.fake.permissions[("acme/app", "bob")] = "write"
    removal = {
        "action": "unlabeled",
        "label": {"name": "needs-human"},
        "pull_request": _pr(),
    }
    send(api, "pull_request", removal)
    assert [j["kind"] for j in jobs(api)] == ["ci_fix"]


def test_a_red_run_on_a_reactive_pr_is_a_ci_fix(world, api):
    api.fake.add_pull("acme/app", 12, sha=SHA)
    api.fake.default_conclusion = "FAILURE"  # the head's rollup is red
    run = {
        "conclusion": "failure",
        "head_sha": SHA,
        "head_branch": "feat/issue-7",
        "pull_requests": [{"number": 12}],
    }
    send(api, "workflow_run", {"action": "completed", "workflow_run": run})
    assert [j["kind"] for j in jobs(api)] == ["ci_fix"]


def test_a_red_default_branch_is_filed_once_as_p1_on_the_board(world, api):
    run = {
        "conclusion": "failure",
        "head_branch": "main",
        "event": "push",
        "name": "CI",
        "html_url": "https://github.test/acme/app/actions/runs/1",
        "pull_requests": [],
    }
    for delivery in ("r1", "r2"):
        send(
            api,
            "workflow_run",
            {"action": "completed", "workflow_run": run},
            delivery=delivery,
        )
    filed = [w for w in api.fake.writes if w["what"] == "create_issue"]
    assert len(filed) == 1
    assert filed[0]["body"]["title"] == "main is red: CI failed"
    assert filed[0]["body"]["labels"] == ["P1", "autop"]
    card = api.fake.board_cards[("acme", 1)][-1]
    assert (card["status"], card.get("priority")) == ("Todo", "P1")


def test_a_merged_epic_sub_pr_closes_its_issues(world, api):
    api.fake.issues[("acme/app", 7)] = issue()
    merged = _pr(base="epic/x") | {"merged": True, "state": "closed"}
    send(api, "pull_request", {"action": "closed", "pull_request": merged})
    assert api.fake.issues[("acme/app", 7)]["state"] == "closed"
    assert (
        "Merged into `epic/x` via #12" in api.fake.comments[("acme/app", 7)][0]["body"]
    )


def test_a_bot_suggestion_is_applied_when_the_project_opts_in(api):
    fake = api.fake
    fake.add_pull("acme/app", 12, sha=SHA)
    comment = {
        "id": 900,
        "body": "```suggestion\nx = 1\n```",
        "user": {"login": "copilot[bot]"},
        "path": "app.py",
        "line": 3,
        "side": "RIGHT",
        "pull_request_url": "https://api.github.test/repos/acme/app/pulls/12",
    }
    fake.review_comments[("acme/app", 900)] = comment
    World(
        api,
        {
            "agents": {"flows": {"pr_review": {"runtime": "claude"}}},
            "apply_suggestions": True,
        },
    )
    send(
        api,
        "pull_request_review_comment",
        {"action": "created", "comment": comment, "pull_request": _pr()},
    )
    assert [j["kind"] for j in jobs(api)] == ["apply_suggestion"]


# ── the pr_review job's deterministic endings ────────────────────────────────


def test_the_review_round_cap_hands_off_until_a_new_head(world, api):
    fake = api.fake
    fake.add_pull("acme/app", 12, sha=SHA)
    fake.reviews[("acme/app", 12)] = [
        {
            "id": i,
            "state": "CHANGES_REQUESTED",
            "body": "x",
            "user": {"login": "autop-reviewer[bot]"},
        }
        for i in (1, 2)
    ]
    opened = {"action": "opened", "pull_request": _pr()}
    send(api, "pull_request", opened)
    (job,) = jobs(api, "pr_review")
    assert (job["state"], job["note"]) == (
        "needs_human",
        "review rounds exhausted — needs a human",
    )
    assert "PR-review round policy" in fake.comments[("acme/app", 12)][-1]["body"]
    send(api, "pull_request", opened)  # same head: held
    assert len(jobs(api, "pr_review")) == 1
    fake.pulls[("acme/app", 12)]["head"]["sha"] = MOVED
    send(api, "pull_request", {"action": "reopened", "pull_request": _pr(sha=MOVED)})
    # A new head re-arms the terminal gate, but the hand-off's needs-human
    # label still holds the review (the core's hold) …
    assert len(jobs(api, "pr_review")) == 1
    # … until a human clears it; then the cap hands off again.
    fake.pulls[("acme/app", 12)]["labels"] = [{"name": "autop"}]
    send(api, "pull_request", {"action": "reopened", "pull_request": _pr(sha=MOVED)})
    assert len(jobs(api, "pr_review")) == 2


def _autop_review(review_id, state, commit, submitted_at):
    return {
        "id": review_id,
        "state": state,
        "body": "changes" if state == "CHANGES_REQUESTED" else "",
        "commit_id": commit,
        "submitted_at": submitted_at,
        "user": {"login": "autop-reviewer[bot]"},
    }


@pytest.mark.parametrize("result", ["blocking", "approval", "superseded", "wait"])
@pytest.mark.parametrize("post_state", ["normal", "posted", "posting"])
def test_the_last_rounds_fix_gets_one_bounded_verification(
    world, api, result, post_state
):
    """A blocking verification hands off at settlement, without another push."""
    previous, verified = "b" * 40, MOVED
    fake = api.fake
    fake.add_pull("acme/app", 12, sha=verified)
    fake.reviews[("acme/app", 12)] = [
        _autop_review(1, "CHANGES_REQUESTED", SHA, "2026-01-01T00:00:00Z"),
        _autop_review(2, "CHANGES_REQUESTED", previous, "2026-01-02T00:00:00Z"),
    ]
    merge_base = "9" * 40
    fake.reviews[("acme/app", 12)][-1]["body"] = rc.with_review_continuity(
        "Reviewed scope: full PR diff.\n\nchanges",
        rc.ReviewContinuity("main", merge_base),
        reviewed_commit=previous,
        full_scope=True,
    )
    fake.compares[("acme/app", "0" * 40, verified)] = {
        "merge_base_commit": {"sha": merge_base}
    }
    fake.compares[("acme/app", previous, verified)] = {
        "status": "ahead",
        "files": [{"filename": "fixed.py", "additions": 1, "deletions": 0}],
    }

    send(
        api,
        "pull_request",
        {
            "action": "synchronize",
            "before": previous,
            "after": verified,
            "sender": {"login": "autop-coder[bot]"},
            "pull_request": _pr(sha=verified),
        },
    )
    (verification,) = jobs(api)
    assert (verification["state"], verification["packet"]["pr"]["head_sha"]) == (
        "queued",
        verified,
    )
    assert verification["packet"]["incremental"] == {
        "start": previous,
        "files": ["fixed.py"],
    }
    assert verification["packet"]["review_round_exception"] == review_rounds.LAST_FIX
    claimed = world.runner.claim().json()["job"]
    assert claimed is not None
    assert "review_round_exception" not in claimed["packet"]
    findings = "- [BLOCKING] fixed.py:1 — still broken (spec: none)"
    if result == "superseded":
        fake.pulls[("acme/app", 12)]["head"]["sha"] = "f" * 40
    elif result == "wait":
        fake.add_pull("acme/app", 13, sha=SHA)
        findings = "- [BLOCKING] [WAITS-ON #13] dependency must merge first"
    outcome = {
        "verdict": {
            "repo": "acme/app",
            "pr": 12,
            "head_sha": verified,
            "verdict": "APPROVE" if result == "approval" else "REQUEST_CHANGES",
            "findings": "" if result == "approval" else findings,
            "range_start": previous,
            "oversized": [],
        }
    }

    def feedback():
        send(
            api,
            "pull_request_review",
            {
                "action": "submitted",
                "pull_request": _pr(sha=verified),
                "review": fake.reviews[("acme/app", 12)][-1],
            },
        )
        assert jobs(api, "address_review") == []

    if post_state != "normal":
        # A webhook can arrive after GitHub accepts the post but before the
        # lease settles. Exercise both a saved post and an ambiguous post's
        # marker reconciliation; neither may start an automatic repair.
        with api.db.transaction() as conn:
            runner_id = conn.execute(
                "SELECT runner_id FROM attempts WHERE id = %s",
                (claimed["attempt_id"],),
            ).fetchone()["runner_id"]
        posted_outcome, detail = verdicts.process(
            api.app.state.services,
            world.workspace_id,
            str(runner_id),
            claimed["job_id"],
            claimed["attempt_id"],
            claimed["epoch"],
            "succeeded",
            outcome,
        )
        assert posted_outcome == "succeeded" and detail["posted"]["state"] == "posted"
        feedback()
        if post_state == "posting":
            api.db.execute(
                "UPDATE review_posts SET state = 'posting', verdict = NULL, "
                "detail = '{}'::jsonb WHERE job_id = %s",
                (claimed["job_id"],),
            )

    response = world.report(claimed, outcome)
    expected = "needs_human" if result == "blocking" else "succeeded"
    assert response.status_code == 200, response.text
    assert response.json()["job_state"] == expected
    assert jobs(api)[0]["state"] == expected
    assert len(fake.reviews[("acme/app", 12)]) == 3
    feedback()
    assert len(jobs(api)) == 1
    if result == "blocking":
        assert {"name": "needs-human"} in fake.pulls[("acme/app", 12)]["labels"]
        assert (
            "bounded verification still requests changes"
            in fake.comments[("acme/app", 12)][-1]["body"]
        )
        assert world.statuses(verified)[-1]["state"] == "failure"
        with api.db.transaction() as conn:
            assert counters.evidence(
                conn, world.workspace_id, world.project, "prreview-terminal:acme/app#12"
            ) == {"head": verified, "base_ref": "main", "merge_base": merge_base}
        # A replay preserves the same hand-off and does not post again.
        before = len(world.actions())
        assert world.report(claimed, outcome).json() == response.json()
        assert len(world.actions()) == before
    else:
        assert {"name": "needs-human"} not in fake.pulls[("acme/app", 12)]["labels"]
        with api.db.transaction() as conn:
            assert not counters.evidence(
                conn, world.workspace_id, world.project, "prreview-terminal:acme/app#12"
            )
            if result == "wait":
                assert counters.evidence(
                    conn, world.workspace_id, world.project, "prreview-wait:acme/app#12"
                ) == {"on": 13}


def test_a_stale_last_fix_delivery_cannot_verify_a_newer_live_head(world, api):
    previous, delivered, live = "b" * 40, MOVED, "f" * 40
    fake = api.fake
    fake.add_pull("acme/app", 12, sha=live)
    fake.reviews[("acme/app", 12)] = [
        _autop_review(1, "CHANGES_REQUESTED", SHA, "2026-01-01T00:00:00Z"),
        _autop_review(2, "CHANGES_REQUESTED", previous, "2026-01-02T00:00:00Z"),
    ]

    send(
        api,
        "pull_request",
        {
            "action": "synchronize",
            "before": previous,
            "after": delivered,
            "sender": {"login": "autop-coder[bot]"},
            "pull_request": _pr(sha=delivered),
        },
    )

    (stopped,) = jobs(api, "pr_review")
    assert stopped["state"] == "needs_human"


@pytest.mark.parametrize("plane_owned", [True, False])
def test_only_a_plane_owned_clean_base_merge_passes_the_spent_cap(api, plane_owned):
    previous, merged, base_sha = "b" * 40, MOVED, "0" * 40
    world = World(api)
    fake = api.fake
    fake.add_pull("acme/app", 12, sha=merged, base_sha=base_sha)
    fake.reviews[("acme/app", 12)] = [
        _autop_review(1, "CHANGES_REQUESTED", SHA, "2026-01-01T00:00:00Z"),
        _autop_review(2, "CHANGES_REQUESTED", previous, "2026-01-02T00:00:00Z"),
        _autop_review(3, "APPROVED", previous, "2026-01-03T00:00:00Z"),
    ]
    # A merge commit's shape alone is not authority: conflict_fix can produce
    # the same two-parent shape after agent conflict resolution.
    fake.commits[("acme/app", merged)] = {
        "sha": merged,
        "parents": [{"sha": previous}, {"sha": base_sha}],
    }
    if plane_owned:
        review_rounds.record_base_update(
            api.db,
            world.workspace_id,
            world.project,
            "acme/app",
            12,
            before=previous,
            base_ref="main",
            base_sha=base_sha,
        )

    send(
        api,
        "pull_request",
        {
            "action": "synchronize",
            "before": previous,
            "after": merged,
            "sender": {"login": "autop-coder[bot]"},
            "pull_request": _pr(sha=merged),
        },
    )

    (job,) = jobs(api, "pr_review")
    assert job["state"] == ("queued" if plane_owned else "needs_human")
    labels = {label["name"] for label in fake.pulls[("acme/app", 12)]["labels"]}
    assert ("needs-human" in labels) is (not plane_owned)


def test_a_wrong_base_pr_gets_the_policy_hold(api):
    fake = api.fake
    fake.add_pull("acme/app", 12, sha=SHA, base="production", ref="feat/issue-7")
    World(
        api,
        {
            "agents": {"flows": {"pr_review": {"runtime": "claude"}}},
            "branches": {"acme/app": {"dev": "main", "prod": "production"}},
        },
    )
    send(
        api,
        "pull_request",
        {"action": "opened", "pull_request": _pr(base="production")},
    )
    (job,) = jobs(api, "pr_review")
    assert (job["state"], job["note"]) == ("succeeded", "wrong base — blocked")
    (hold,) = fake.reviews[("acme/app", 12)]
    assert (
        hold["state"] == "CHANGES_REQUESTED"
        and hold["user"]["login"] == "autop-reviewer[bot]"
    )
    assert "promotions into `production` must come from `main`" in hold["body"]
    with api.db.transaction() as conn:
        row = conn.execute("SELECT policy_hold FROM review_posts").fetchone()
    assert row["policy_hold"] is True


# ── target automerge ─────────────────────────────────────────────────────────


AUTOMERGE = {
    "agents": {"flows": {"pr_review": {"runtime": "claude"}}},
    "automerge": {"target": [{"base": "main"}]},
}


def _approve(api, sha=SHA, base="main"):
    api.fake.reviews.setdefault(("acme/app", 12), []).append(
        {
            "id": 99,
            "state": "APPROVED",
            "body": "",
            "commit_id": sha,
            "user": {"login": "autop-reviewer[bot]"},
        }
    )
    review = {
        "action": "submitted",
        "review": {
            "id": 99,
            "state": "approved",
            "body": "",
            "user": {"login": "autop-reviewer[bot]"},
        },
        "pull_request": _pr(base=base),
    }
    send(api, "pull_request_review", review)


def test_a_reviewer_approval_on_the_current_head_merges_as_atc(api):
    api.fake.add_pull("acme/app", 12, sha=SHA)
    World(api, AUTOMERGE)
    _approve(api)
    merge = next(w for w in api.fake.writes if w["what"] == "merge")
    assert merge["app"] == "atc" and merge["body"] == {
        "merge_method": "squash",
        "sha": SHA,
    }


def test_no_merge_without_the_reviewers_current_head_approval(api):
    api.fake.add_pull("acme/app", 12, sha=SHA)
    World(api, AUTOMERGE)
    _approve(api, sha=MOVED)  # approved an older head
    assert not [w for w in api.fake.writes if w["what"] == "merge"]
    with api.db.transaction() as conn:
        snap = conn.execute("SELECT payload FROM pr_snapshots").fetchone()["payload"]
    assert "approver-not-approved-current-head" in snap["reasons"]


@pytest.mark.parametrize("arm", [False, True])
def test_obligatory_human_approval_gates_merge_before_request_is_posted(api, arm):
    api.fake.add_pull("acme/app", 12, sha=SHA)
    World(
        api,
        {
            **AUTOMERGE,
            "automerge": {"target": [{"base": "main", "arm_github_automerge": arm}]},
            "obligatory_reviewers": {"acme/app": ["@bob"]},
        },
    )
    _approve(api)
    assert not [w for w in api.fake.writes if w["what"] in {"merge", "auto_merge"}]
    with api.db.transaction() as conn:
        snap = conn.execute("SELECT payload FROM pr_snapshots").fetchone()["payload"]
    assert "human-not-approved-current-head:bob" in snap["reasons"]
    # An approval of an older head cannot release the human stage either.
    api.fake.reviews[("acme/app", 12)].append(
        {
            "id": 100,
            "state": "APPROVED",
            "body": "",
            "commit_id": MOVED,
            "user": {"login": "bob"},
        }
    )
    _approve(api)
    assert not [w for w in api.fake.writes if w["what"] in {"merge", "auto_merge"}]
    api.fake.reviews[("acme/app", 12)].append(
        {
            "id": 101,
            "state": "APPROVED",
            "body": "",
            "commit_id": SHA,
            "user": {"login": "bob"},
        }
    )
    _approve(api)
    assert any(w["what"] == "merge" for w in api.fake.writes)


def test_an_arming_rule_hands_the_gate_to_github(api):
    api.fake.add_pull("acme/app", 12, sha=SHA)
    api.fake.pulls[("acme/app", 12)]["merge_state"] = "BLOCKED"
    World(
        api,
        {
            "agents": {"flows": {"pr_review": {"runtime": "claude"}}},
            "automerge": {"target": [{"base": "main", "arm_github_automerge": True}]},
        },
    )
    _approve(api)
    assert [
        w["what"] for w in api.fake.writes if w["what"] in {"merge", "auto_merge"}
    ] == ["auto_merge"]


# ── tenancy and delivery semantics ───────────────────────────────────────────


def test_each_tenant_owning_the_org_gets_its_own_job_and_paused_ones_none(api):
    fake = api.fake
    fake.issues[("acme/app", 7)] = issue(labels=("P0",))
    world = World(api)
    fake.add_user("carol", 43)
    fake.set_role("acme", "carol", "admin")
    carol = api.sign_in("carol")
    carol.post(carol.ws("/orgs/880/verify"))
    body = {
        "name": "C",
        "slug": "c",
        "org_id": ACME["id"],
        "board_number": 1,
        "control_repo_id": 8802,
        "repo_ids": [APP["id"]],
        "config": {},
    }
    r = carol.post(carol.ws("/projects"), json=body)
    assert r.status_code == 201, r.text
    send(api, "issues", {"action": "opened", "issue": issue(labels=("P0",))})
    with api.db.transaction() as conn:
        per_ws = conn.execute(
            "SELECT workspace_id, count(*) AS n FROM jobs GROUP BY workspace_id"
        ).fetchall()
    assert sorted(r["n"] for r in per_ws) == [1, 1]
    world.who.patch(
        world.who.ws(f"/projects/{world.project}"), json={"status": "paused"}
    )
    send(api, "issues", {"action": "labeled", "issue": issue(8, labels=("P0",))})
    with api.db.transaction() as conn:
        mine = conn.execute(
            "SELECT count(*) AS n FROM jobs WHERE workspace_id = %s",
            (world.workspace_id,),
        ).fetchone()["n"]
    assert mine == 1


def test_a_replayed_or_racing_delivery_creates_its_jobs_once(world, api):
    api.fake.issues[("acme/app", 7)] = issue(labels=("P0",))
    payload = {
        "repository": REPO,
        "sender": HUMAN,
        "action": "opened",
        "issue": issue(labels=("P0",)),
    }
    with concurrent.futures.ThreadPoolExecutor(8) as pool:
        outcomes = list(
            pool.map(
                lambda _: api.webhook("atc", "issues", payload, delivery="dup").json()[
                    "outcome"
                ],
                range(8),
            )
        )
    assert outcomes.count("applied") == 1
    assert len(jobs(api, "implement")) == 1


def test_a_renamed_repository_follows(world, api):
    send(
        api,
        "repository",
        {
            "action": "renamed",
            "repository": {
                "id": APP["id"],
                "full_name": "acme/app2",
                "owner": {"id": 880, "login": "acme", "type": "Organization"},
            },
        },
    )
    with api.db.transaction() as conn:
        name = conn.execute(
            "SELECT full_name FROM github_repos WHERE id = %s", (APP["id"],)
        ).fetchone()["full_name"]
    assert name == "acme/app2"


@pytest.mark.parametrize("action", ["opened", "reopened", "ready_for_review"])
def test_epic_child_intake_uses_configured_merge_path(api, action):
    fake = api.fake  # spec 009 S8: an unlabeled epic's child PR
    pull = fake.add_pull("acme/app", 12, sha=SHA, base="epic/x", body="Closes #7")
    url = "https://api.github.test/repos/acme/app"
    body = "Integration branch: epic/x"
    fake.parents[("acme/app", 7)] = issue(40, ("epic",), body=body, repository_url=url)
    World(api, {**AUTOMERGE, "automerge": {"target": [{"base": "epic/*"}]}})
    send(api, "pull_request", {"action": action, "pull_request": _pr(base="epic/x")})
    assert [j["kind"] for j in jobs(api)] == ["pr_review"]
    with api.db.transaction() as conn:
        kinds = [r["kind"] for r in conn.execute("SELECT kind FROM plane_actions")]
    assert "epic_automerge" not in kinds
    assert not [w for w in fake.writes if w["what"] in {"merge", "auto_merge"}]
    assert pull.get("autoMergeRequest") is None
    assert not fake.comments.get(("acme/app", 12))
    _approve(api, base="epic/x")  # the configured merge_consider path merges it
    merge = next(w for w in fake.writes if w["what"] == "merge")
    assert merge["body"] == {"merge_method": "squash", "sha": SHA}


# ── review follow-ups (D52) ──────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("over", "labels"),
    [
        ({"action": "labeled", "label": {"name": "bug"}}, ("P0", "bug")),
        (
            {
                "action": "labeled",
                "label": {"name": "needs-human"},
                "sender": {"login": "autop-atc[bot]"},
            },
            ("P0", "needs-human"),
        ),
        (
            {
                "action": "labeled",
                "label": {"name": "P0"},
                "sender": {"login": "x[bot]"},
            },
            ("P0",),
        ),
        ({"action": "opened"}, ("P0", "human-task")),
    ],
)
def test_only_a_new_p0_from_a_person_starts_an_implement(world, api, over, labels):
    api.fake.issues[("acme/app", 7)] = issue(labels=labels)
    send(api, "issues", {"issue": issue(labels=labels), **over})
    assert jobs(api) == []


def test_feedback_needs_write_standing(world, api):
    fake = api.fake
    fake.add_pull("acme/app", 12, sha=SHA)
    fake.issue_comment_by_id[("acme/app", 70)] = {
        "id": 70,
        "body": "please rename x",
        "user": {"login": "stranger"},
        "issue_url": "https://api.github.test/repos/acme/app/issues/12",
    }
    comment = {
        "action": "created",
        "issue": {
            "number": 12,
            "pull_request": {},
            "labels": [{"name": "autop"}],
            "state": "open",
        },
        "comment": {
            "id": 70,
            "body": "please rename x",
            "user": {"login": "stranger"},
            "author_association": "CONTRIBUTOR",
        },
    }
    send(api, "issue_comment", comment)
    assert jobs(api) == []
    # A MEMBER association alone is not write standing: org members can be
    # read-only on the repo, so the live permission decides.
    comment["comment"]["author_association"] = "MEMBER"
    comment["comment"]["id"] = 71
    fake.issue_comment_by_id[("acme/app", 71)] = {
        **fake.issue_comment_by_id[("acme/app", 70)],
        "id": 71,
    }
    send(api, "issue_comment", comment)
    assert jobs(api) == []
    fake.permissions[("acme/app", "stranger")] = "write"
    comment["comment"]["id"] = 72
    fake.issue_comment_by_id[("acme/app", 72)] = {
        **fake.issue_comment_by_id[("acme/app", 70)],
        "id": 72,
    }
    send(api, "issue_comment", comment)
    (job,) = jobs(api, "address_review")
    assert job["packet"]["source"] == "human"


def test_a_green_rollup_ends_the_rerun_sequence(world, api, monkeypatch):
    from atc.flows import ci_rerun
    from atc.github import reads
    from atc.store import counters

    api.fake.add_pull("acme/app", 12, sha=SHA)
    key = ci_rerun.key("acme/app", 12)
    real, rolled = reads.checks_state, []

    def spy(*args, **kw):
        rolled.append(args[3])
        return real(*args, **kw)

    monkeypatch.setattr(reads, "checks_state", spy)

    def check(name, state):
        if state == "pending":
            return {"__typename": "CheckRun", "name": name, "status": "IN_PROGRESS"}
        conclusion = {"success": "SUCCESS", "failing": "FAILURE"}[state]
        return {
            "__typename": "CheckRun",
            "name": name,
            "status": "COMPLETED",
            "conclusion": conclusion,
        }

    def sequence(n):
        with api.db.transaction() as conn:
            counters.reset(conn, world.workspace_id, world.project, key)
            for _ in range(n):
                counters.bump(conn, world.workspace_id, world.project, key)

    run = {
        "conclusion": "success",
        "head_sha": SHA,
        "head_branch": "feat/issue-7",
        "pull_requests": [{"number": 12}],
        "event": "pull_request",
    }
    green = {"action": "completed", "workflow_run": run}
    # One workflow is green, another check of the head is still red.
    sequence(3)
    api.fake.rollups[("acme/app", 12)] = [
        check("tests", "success"),
        check("lint", "failing"),
    ]
    send(api, "workflow_run", green, delivery="green-1")
    assert world.counter(key) == 3 and rolled == [12]
    # US2-S5: another check of the head is still running: the record stays.
    api.fake.rollups[("acme/app", 12)] = [
        check("tests", "success"),
        check("lint", "pending"),
    ]
    send(api, "workflow_run", green, delivery="green-pending")
    assert world.counter(key) == 3 and rolled == [12, 12]
    assert not [s for s in world.statuses(SHA) if s["context"] == "Autop / ci-fix"]
    # The complete rollup is green: the sequence ends, though its own
    # `Autop / ci-fix` status is still pending (the plane's statuses are not
    # repository CI).
    api.fake.rollups[("acme/app", 12)] = [
        check("tests", "success"),
        {
            "__typename": "StatusContext",
            "context": "Autop / ci-fix",
            "state": "PENDING",
        },
    ]
    send(api, "workflow_run", green, delivery="green-2")
    assert world.counter(key) == 0 and rolled == [12, 12, 12]
    world.run_actions()
    (done,) = [s for s in world.statuses(SHA) if s["context"] == "Autop / ci-fix"]
    assert (done["state"], done["description"]) == ("success", "CI green after a rerun")
    # Without a live sequence the rollup is never read.
    send(api, "workflow_run", green, delivery="green-3")
    assert rolled == [12, 12, 12]


def test_a_green_rollup_never_ends_a_sequence_restarted_during_its_read(
    world, api, monkeypatch
):
    """Constitution III: the reset is fenced on the sequence read before the
    rollup. A green run ended `earlier` and a new classification restarted
    the head as `later` while this delivery read the rollup: `later` stays,
    and no success status overrides its pending one."""
    from atc.flows import ci_rerun
    from atc.github import reads
    from atc.store import counters

    api.fake.add_pull("acme/app", 12, sha=SHA)
    key = ci_rerun.key("acme/app", 12)
    ws, pid = world.workspace_id, world.project

    def restart(seq):
        with api.db.transaction() as conn:
            counters.reset(conn, ws, pid, key)
            counters.bump(conn, ws, pid, key)
            record = {"head": SHA, "attempt": 1, "sequence": seq}
            counters.set_evidence(conn, ws, pid, key, record)

    def replaced_while_reading(*args, **kw):
        restart("later")
        return "success"

    restart("earlier")
    monkeypatch.setattr(reads, "checks_state", replaced_while_reading)
    run = {
        "conclusion": "success",
        "head_sha": SHA,
        "head_branch": "feat/issue-7",
        "pull_requests": [{"number": 12}],
        "event": "pull_request",
    }
    send(api, "workflow_run", {"action": "completed", "workflow_run": run})
    assert world.counter(key) == 1
    with api.db.transaction() as conn:
        assert counters.evidence(conn, ws, pid, key)["sequence"] == "later"
    assert not [a for a in world.actions() if a["dedup_key"].startswith("cirerun-")]


def test_a_green_rollup_never_ends_a_sequence_advanced_during_its_read(
    world, api, monkeypatch
):
    """Constitution III: a classification advanced the same sequence (same
    head, same sequence id) from 1 to 2 while this delivery read the rollup.
    Its rerun is newer than the green run: position 2 stays and no success
    status overrides its pending one."""
    from atc.flows import ci_rerun
    from atc.github import reads
    from atc.store import counters

    api.fake.add_pull("acme/app", 12, sha=SHA)
    key = ci_rerun.key("acme/app", 12)
    ws, pid = world.workspace_id, world.project

    def at(n):
        with api.db.transaction() as conn:
            counters.reset(conn, ws, pid, key)
            for _ in range(n):
                counters.bump(conn, ws, pid, key)
            record = {"head": SHA, "attempt": n, "sequence": "only"}
            counters.set_evidence(conn, ws, pid, key, record)

    def advanced_while_reading(*args, **kw):
        at(2)
        return "success"

    at(1)
    monkeypatch.setattr(reads, "checks_state", advanced_while_reading)
    run = {
        "conclusion": "success",
        "head_sha": SHA,
        "head_branch": "feat/issue-7",
        "pull_requests": [{"number": 12}],
        "event": "pull_request",
    }
    send(api, "workflow_run", {"action": "completed", "workflow_run": run})
    assert world.counter(key) == 2
    with api.db.transaction() as conn:
        record = counters.evidence(conn, ws, pid, key)
    assert (record["attempt"], record["sequence"]) == (2, "only")
    assert not [a for a in world.actions() if a["dedup_key"].startswith("cirerun-")]


def test_a_green_rollup_never_resets_a_sequence_advanced_before_its_reset(
    world, api, monkeypatch
):
    """Constitution III: a classification advances the sequence after the
    green reset compared the record and before it deleted it. The record is
    locked from the comparison to the reset: the settlement waits, then lands
    on its own record, which survives the green end."""
    from atc.flows import ci_rerun
    from atc.github import reads
    from atc.store import counters

    api.fake.add_pull("acme/app", 12, sha=SHA)
    monkeypatch.setattr(reads, "checks_state", lambda *a, **kw: "success")
    key = ci_rerun.key("acme/app", 12)
    ws, pid = world.workspace_id, world.project
    with api.db.transaction() as conn:
        counters.bump(conn, ws, pid, key)
        record = {"head": SHA, "attempt": 1, "sequence": "only"}
        counters.set_evidence(conn, ws, pid, key, record)

    def advance():
        with api.db.transaction() as conn:
            n = counters.bump(conn, ws, pid, key)
            record = {"head": SHA, "attempt": n, "sequence": "only", "late": True}
            counters.set_evidence(conn, ws, pid, key, record)

    real = counters.reset
    pool = concurrent.futures.ThreadPoolExecutor(max_workers=1)
    settled = []

    def advanced_before_reset(conn, ws_, pid_, key_):
        if key_ == key and not settled:
            settled.append(pool.submit(advance))
            # The settlement commits now unless the record is locked.
            concurrent.futures.wait(settled, timeout=1)
            settled.append(settled[0].done())
        real(conn, ws_, pid_, key_)

    monkeypatch.setattr(counters, "reset", advanced_before_reset)
    run = {
        "conclusion": "success",
        "head_sha": SHA,
        "head_branch": "feat/issue-7",
        "pull_requests": [{"number": 12}],
        "event": "pull_request",
    }
    send(api, "workflow_run", {"action": "completed", "workflow_run": run})
    settled[0].result(timeout=10)
    pool.shutdown()
    assert settled[1] is False  # it waited for the green transaction
    assert world.counter(key) >= 1
    with api.db.transaction() as conn:
        assert counters.evidence(conn, ws, pid, key)["late"] is True


def test_a_red_run_for_a_head_whose_ci_is_now_green_is_no_ci_fix(world, api):
    """C51 (runner#45): a failure event can outlive its head; a green rollup
    on the PR's current head builds no ci_fix."""
    api.fake.add_pull("acme/app", 12, sha=SHA)
    run = {
        "conclusion": "failure",
        "head_sha": "b" * 40,
        "head_branch": "feat/issue-7",
        "pull_requests": [{"number": 12}],
    }
    send(api, "workflow_run", {"action": "completed", "workflow_run": run})
    assert jobs(api) == []


def _epicfinal_keys(api, project):
    with api.db.transaction() as conn:
        rows = conn.execute(
            "SELECT state_key FROM retry_state WHERE scope = %s "
            "AND state_key LIKE 'epicfinal:%%' ORDER BY state_key",
            (project,),
        ).fetchall()
    return [r["state_key"] for r in rows]


def test_removing_needs_human_from_an_epic_resets_its_finalize_attempts(world, api):
    """atc#154: the retry cap says to trigger a new finalize once the problem
    is fixed, but only a successful finalize reset the counters, so removing
    the label re-escalated on the next sweep. A writer's removal now resets
    every finalize counter of that epic (its own and per-target), no other."""
    keys = [
        "epicfinal:acme/app#7",
        "epicfinal:acme/web<acme/app#7",
        "epicfinal:acme/app#8",
    ]
    for key in keys:
        api.db.execute(
            "INSERT INTO retry_state (workspace_id, scope, state_key, attempts) "
            "VALUES (%s, %s, %s, 2)",
            (world.workspace_id, world.project, key),
        )
    removal = {
        "action": "unlabeled",
        "label": {"name": "needs-human"},
        "issue": issue(7, labels=("P1", "epic")),
    }
    api.fake.permissions[("acme/app", "bob")] = "none"
    send(api, "issues", removal)
    assert _epicfinal_keys(api, world.project) == sorted(keys)  # bob cannot write
    api.fake.permissions[("acme/app", "bob")] = "write"
    send(api, "issues", removal)
    assert _epicfinal_keys(api, world.project) == ["epicfinal:acme/app#8"]


def test_removing_needs_human_clears_unfiled_findings_with_the_counter_reset(
    world, api
):
    ref = "acme/app#7"
    api.fake.issues[("acme/app", 7)] = issue(
        7,
        labels=("autop", "P1", "epic"),
        body="Integration branch: `epic/x`",
    )
    api.fake.subs[("acme/app", 7)] = [{"number": 91, "state": "closed"}]
    api.fake.branches.add(("acme/app", "epic/x"))
    api.fake.add_card("acme", 1, "acme/app", 7, status="Blocked")
    with api.db.transaction() as conn:
        counters.bump(
            conn, world.workspace_id, world.project, epic_findings.rounds_key(ref)
        )
        counters.set_evidence(
            conn,
            world.workspace_id,
            world.project,
            epic_findings.record_key(ref),
            {
                "findings": {
                    "filed": {"repo": "acme/app", "issue": 91},
                    "unfiled": {"repo": "acme/app", "issue": None},
                }
            },
        )
    api.fake.permissions[("acme/app", "bob")] = "write"
    send(
        api,
        "issues",
        {
            "action": "unlabeled",
            "label": {"name": "needs-human"},
            "issue": issue(7, labels=("autop", "P1", "epic")),
        },
    )
    assert world.counter(epic_findings.rounds_key(ref)) == 0
    with api.db.transaction() as conn:
        record = counters.evidence(
            conn, world.workspace_id, world.project, epic_findings.record_key(ref)
        )
    assert record == {"findings": {"filed": {"repo": "acme/app", "issue": 91}}}
    run_sweep(world)
    (job,) = jobs(api, "epic_finalize")
    assert job["target"] == ref


def test_removing_needs_human_from_a_plain_issue_keeps_finalize_counters(world, api):
    api.db.execute(
        "INSERT INTO retry_state (workspace_id, scope, state_key, attempts) "
        "VALUES (%s, %s, 'epicfinal:acme/app#7', 2)",
        (world.workspace_id, world.project),
    )
    api.fake.permissions[("acme/app", "bob")] = "write"
    send(
        api,
        "issues",
        {"action": "unlabeled", "label": {"name": "needs-human"}, "issue": issue(7)},
    )
    assert _epicfinal_keys(api, world.project) == ["epicfinal:acme/app#7"]
