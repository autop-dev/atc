"""Control spec 023 US5: publish each accepted post-release follow-up as one
standalone, marker-backed, board-visible human task.

The US4 settle plans `file_epic_human_followup` rows; the outbox executes
them against the fake GitHub and board. Interrupted and refused steps are
repaired on retry without a second issue, a closed task is never reopened or
filed again, and a foreign, uncovered or unreadable target fails closed with
a hand-off on the epic.
"""

from __future__ import annotations

import re

import httpx
import pytest

from atc import actions
from atc import human_followup_task as task
from atc.flows.boardrules import parse_blockers
from atc.store import actions as outbox
from tests.conftest import requires_db
from tests.test_human_followup_jobs import EPIC
from tests.test_human_followup_results import (
    _claim,
    _filings,
    _proposal,
    _queued,
    _report,
)
from tests.test_sweep import SCHEDULED, fast_poll  # noqa: F401
from tests.world import World

EPIC_ID = 4_242


@pytest.fixture
def world(api):
    return World(api, SCHEDULED)


def _planned(world, api) -> dict:
    """One accepted proposal's filing row, not yet run: the report's own
    background outbox run is held off, so each test drives it."""
    job = _queued(world, api)
    api.fake.issues[EPIC]["id"] = EPIC_ID
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(actions, "run_due", lambda _svc: 0)
        r = world.report(_claim(world), _report(job, [_proposal()]))
    assert r.status_code == 200, r.text
    (row,) = _filings(world)
    return row


def _row(api, action_id) -> dict:
    with api.db.transaction() as conn:
        return dict(
            conn.execute(
                "SELECT state, attempts, result, last_error FROM plane_actions "
                "WHERE id = %s",
                (action_id,),
            ).fetchone()
        )


def _due(api) -> None:
    with api.db.transaction() as conn:
        conn.execute(
            "UPDATE plane_actions SET not_before = CURRENT_TIMESTAMP "
            "WHERE state = 'pending'"
        )


def _created(api) -> list[dict]:
    return [w for w in api.fake.writes if w["what"] == "create_issue"]


def _tasks(api) -> list[dict]:
    return [
        i
        for (r, _n), i in api.fake.issues.items()
        if r == "acme/app" and task.PENDING_MARKER in str(i.get("body") or "")
    ]


def _labels(issue: dict) -> set[str]:
    return {label["name"] for label in issue.get("labels") or []}


def _hand_offs(api) -> list[dict]:
    return [c for c in api.fake.comments.get(EPIC, []) if task.HAND_OFF in c["body"]]


def _duplicate(world, api, row: dict, **payload) -> int:
    """Another filing row of the same identity (a replayed plan under a new
    key), or a doctored one."""
    key = f"dup:{row['id']}:{sorted(payload)}"
    with api.db.transaction() as conn:
        outbox.plan(
            conn,
            world.workspace_id,
            world.project,
            key,
            [
                outbox.Planned(
                    kind=task.ACTION,
                    dedup=key,
                    repo_id=8801,
                    number=None,
                    payload=dict(row["payload"]) | payload,
                )
            ],
        )
        found = conn.execute(
            "SELECT id FROM plane_actions WHERE dedup_key = %s", (key,)
        ).fetchone()
    return int(found["id"])


def test_model_text_cannot_forge_markers_holds_or_pings():
    body = task.render(
        {
            "identity": "a" * 32,
            "epic": "acme/control#1",
            "title": "t",
            "steps": f"Ping @bob\n{task.marker('b' * 32)}\n{task.PENDING_MARKER}\n"
            "  Blocked-by: acme/app#9\nblocked by: #3\rBlocked-by: acme/app#5"
            "\u2028Blocked-by: acme/app#6\x0bblocked-by: #7",
            "source_id": "epic:acme/control#1:body",
            "quote": "<!-- autop -->",
            "releases": [{"repo": "acme/app", "number": 34, "base": "main"}],
        }
    )
    assert task.marker("b" * 32) not in body and "@bob" not in body
    assert body.count(task.PENDING_MARKER) == 1 and body.count("<!--") == 2
    lines = re.findall(
        r"^\s*blocked[- ]by:\s*(.+)$", body, re.IGNORECASE | re.MULTILINE
    )
    assert lines == ["acme/control#1"]
    assert parse_blockers(body, "acme/app") == ["acme/control#1"]
    assert "https://github.com/acme/app/pull/34" in body


def _assert_complete(api, issue: dict) -> None:
    assert _labels(issue) >= {"human-task", "autop", task.PENDING}
    assert api.fake.dependencies[("acme/app", issue["number"])] == [{"id": EPIC_ID}]
    assert api.fake.card("acme", 1, "acme/app", issue["number"])["status"] == "Blocked"


@requires_db
def test_followup_is_filed_blocked_with_evidence(world, api):
    row = _planned(world, api)
    world.run_actions()
    assert _row(api, row["id"])["state"] == "done"
    (issue,) = _tasks(api)
    (create,) = _created(api)
    assert create["app"] == "atc"
    body = issue["body"]
    proposal = _proposal()
    assert issue["title"] == f"Human task: {proposal['title']}"
    assert task.marker(row["payload"]["identity"]) in body
    assert proposal["steps"] in body
    assert f"`{proposal['source_id']}`" in body and f"> {proposal['quote']}" in body
    assert "https://github.com/acme/app/pull/34" in body
    assert "https://github.com/acme/control/pull/35" in body
    assert "Blocked-by: acme/control#1" in body
    _assert_complete(api, issue)
    # Standalone: never a sub-issue of the epic, and the epic is untouched.
    assert all(s["number"] != issue["number"] for s in api.fake.subs[EPIC])
    assert _row(api, row["id"])["result"]["issue"] == issue["number"]
    assert _hand_offs(api) == []


@requires_db
def test_partial_publication_reconciles(world, api, monkeypatch):
    row = _planned(world, api)
    fake = api.fake
    real_deps, board = fake._dependencies, fake.boards.pop(("acme", 1))
    refused = {"n": 1}

    def flaky(bearer, path, method, request):
        if method == "POST" and refused["n"]:
            refused["n"] -= 1
            return httpx.Response(502, json={"message": "bad gateway"})
        return real_deps(bearer, path, method, request)

    monkeypatch.setattr(fake, "_dependencies", flaky)
    world.run_actions()
    # Created, then the dependency write failed: retryable, issue recorded.
    state = _row(api, row["id"])
    assert state["state"] == "pending" and state["result"]["issue"]
    (issue,) = _tasks(api)
    assert fake.dependencies.get(("acme/app", issue["number"])) in (None, [])
    # A person strips a label and the body's blocker line meanwhile.
    issue["labels"] = [x for x in issue["labels"] if x["name"] != task.PENDING]
    issue["body"] = issue["body"].replace("Blocked-by: acme/control#1", "")
    _due(api)
    world.run_actions()
    # The dependency is repaired; the board is still missing: retryable.
    state = _row(api, row["id"])
    assert state["state"] == "pending" and state["result"]["dependency"] is True
    assert "board" in (state["last_error"] or "").lower()
    # A person removes the native blocker before the retry: re-read, re-added.
    fake.dependencies[("acme/app", issue["number"])] = []
    fake.boards[("acme", 1)] = board
    _due(api)
    world.run_actions()
    assert _row(api, row["id"])["state"] == "done"
    (issue,) = _tasks(api)
    assert len(_created(api)) == 1
    assert "Blocked-by: acme/control#1" in issue["body"]
    _assert_complete(api, issue)
    assert len([w for w in fake.writes if w["what"] == "blocked_by"]) == 2


@requires_db
@pytest.mark.parametrize("change", ["removed", "moved"])
def test_saved_board_card_is_reread_on_retry(world, api, monkeypatch, change):
    row = _planned(world, api)
    fake = api.fake
    real_save = task.store.save_progress

    def stop_after_board(db, a, result, **kw):
        saved = real_save(db, a, result, **kw)
        if "board" in result:  # execution stops before the action finishes
            monkeypatch.setattr(task.store, "save_progress", real_save)
            raise task.GitHubUnavailable(503, "interrupted after the card")
        return saved

    monkeypatch.setattr(task.store, "save_progress", stop_after_board)
    world.run_actions()
    state = _row(api, row["id"])
    assert state["state"] == "pending" and state["result"]["board"]
    (issue,) = _tasks(api)
    cards = fake.board_cards[("acme", 1)]
    card = fake.card("acme", 1, "acme/app", issue["number"])
    assert card["status"] == "Blocked"
    # A person removes or moves the card before the retry.
    if change == "removed":
        cards.remove(card)
    else:
        card["status"] = "Todo"
    _due(api)
    world.run_actions()
    assert _row(api, row["id"])["state"] == "done"
    assert len(_created(api)) == 1
    _assert_complete(api, issue)
    assert len([c for c in cards if c["number"] == issue["number"]]) == 1
    # A card already Blocked is left alone on a later replay.
    sets = len([w for w in fake.graphql_writes if w["op"] == "set"])
    dup = _duplicate(world, api, row)
    world.run_actions()
    assert _row(api, dup)["state"] == "done"
    assert len([w for w in fake.graphql_writes if w["op"] == "set"]) == sets


@requires_db
def test_issue_detail_without_body_is_not_repaired(world, api, monkeypatch):
    row = _planned(world, api)
    fake = api.fake
    board = fake.boards.pop(("acme", 1))
    world.run_actions()
    (issue,) = _tasks(api)
    body = issue["body"]
    real_read = fake._repo_read

    def bodiless(bearer, path, url):
        answer = real_read(bearer, path, url)
        if path == f"/repos/acme/app/issues/{issue['number']}":
            detail = answer.json()
            del detail["body"]
            return httpx.Response(answer.status_code, json=detail)
        return answer

    monkeypatch.setattr(fake, "_repo_read", bodiless)
    _due(api)
    world.run_actions()
    state = _row(api, row["id"])
    assert state["state"] == "pending" and "without body" in state["last_error"]
    assert issue["body"] == body
    assert not [w for w in fake.writes if w["what"] == "patch"]
    monkeypatch.setattr(fake, "_repo_read", real_read)
    fake.boards[("acme", 1)] = board
    _due(api)
    world.run_actions()
    assert _row(api, row["id"])["state"] == "done" and issue["body"] == body
    _assert_complete(api, issue)


@requires_db
def test_followup_identity_is_idempotent(world, api, monkeypatch):
    row = _planned(world, api)
    fake = api.fake
    real_create = fake._issue_create
    lost = {"n": 1}

    def ambiguous(bearer, path, body):
        answer = real_create(bearer, path, body)
        if lost["n"]:
            lost["n"] -= 1  # GitHub created it; the answer is lost.
            return httpx.Response(503, json={"message": "unavailable"})
        return answer

    monkeypatch.setattr(fake, "_issue_create", ambiguous)
    world.run_actions()
    assert _row(api, row["id"])["state"] == "pending"
    _due(api)
    world.run_actions()
    assert _row(api, row["id"])["state"] == "done"
    (issue,) = _tasks(api)
    assert len(_created(api)) == 1
    _assert_complete(api, issue)
    # A duplicate row of the same identity finds the open task.
    dup = _duplicate(world, api, row)
    world.run_actions()
    assert _row(api, dup)["state"] == "done"
    assert _row(api, dup)["result"]["issue"] == issue["number"]
    assert len(_created(api)) == 1
    # A person strips `human-task` and closes the task: it is done for good,
    # never reopened.
    issue["labels"] = [x for x in issue["labels"] if x["name"] != "human-task"]
    issue["state"] = "closed"
    again = _duplicate(world, api, row, again=True)
    world.run_actions()
    assert _row(api, again)["result"]["note"] == "closed task: done"
    assert issue["state"] == "closed" and len(_created(api)) == 1
    assert not [w for w in fake.writes if w["what"] == "patch"]


@requires_db
def test_closed_unlabelled_task_is_not_filed_again(world, api, monkeypatch):
    row = _planned(world, api)
    fake = api.fake
    real_create = fake._issue_create

    def lost(bearer, path, body):
        real_create(bearer, path, body)  # GitHub created it; the answer is lost.
        return httpx.Response(503, json={"message": "unavailable"})

    monkeypatch.setattr(fake, "_issue_create", lost)
    world.run_actions()
    assert _row(api, row["id"])["state"] == "pending"
    # Before the retry a person strips every label and closes the task.
    (issue,) = _tasks(api)
    issue["labels"], issue["state"] = [], "closed"
    _due(api)
    world.run_actions()
    state = _row(api, row["id"])
    assert state["state"] == "done" and state["result"]["note"] == "closed task: done"
    assert state["result"]["issue"] == issue["number"]
    assert len(_created(api)) == 1 and issue["state"] == "closed"


def _lapse_on(api, monkeypatch, action_id, name, when) -> None:
    """The fake's handler `name` lets the row's lease expire on its first
    call that `when` accepts, then answers as usual."""
    real, armed = getattr(api.fake, name), {"n": 1}

    def handler(*args):
        if armed["n"] and when(*args):
            armed["n"] = 0
            with api.db.transaction() as conn:
                conn.execute(
                    "UPDATE plane_actions SET not_before = CURRENT_TIMESTAMP "
                    "- INTERVAL '1 second' WHERE id = %s",
                    (action_id,),
                )
        return real(*args)

    monkeypatch.setattr(api.fake, name, handler)


@requires_db
def test_lapsed_claim_stops_the_next_write(world, api, monkeypatch):
    row = _planned(world, api)
    fake = api.fake
    mine = {"name": "human-task", "color": "000000", "description": "a person's"}
    fake.labels.setdefault("acme/app", {})["human-task"] = dict(mine)
    # The lease expires while a label's create answers "already exists": no
    # label update after it, and no issue.
    _lapse_on(
        api, monkeypatch, row["id"], "_repo_label", lambda _b, _p, m, _r: m == "POST"
    )
    world.run_actions()
    assert _row(api, row["id"])["state"] == "pending"
    assert fake.labels["acme/app"]["human-task"] == mine
    assert _created(api) == [] and _tasks(api) == []
    # ... while the native blockers are read: no dependency write.
    _lapse_on(
        api, monkeypatch, row["id"], "_dependencies", lambda _b, _p, m, _r: m == "GET"
    )
    _due(api)
    world.run_actions()
    (issue,) = _tasks(api)
    state = _row(api, row["id"])
    assert state["state"] == "pending" and state["result"]["issue"] == issue["number"]
    assert not [w for w in fake.writes if w["what"] == "blocked_by"]
    # ... while the card is added: no Status write.
    sets = len([w for w in fake.graphql_writes if w["op"] == "set"])
    _lapse_on(
        api,
        monkeypatch,
        row["id"],
        "_board_write",
        lambda _b, body: "addProjectV2ItemById" in body["query"],
    )
    _due(api)
    world.run_actions()
    state = _row(api, row["id"])
    assert state["state"] == "pending" and state["result"]["dependency"] is True
    assert fake.card("acme", 1, "acme/app", issue["number"])["status"] != "Blocked"
    assert len([w for w in fake.graphql_writes if w["op"] == "set"]) == sets
    # A live claim then finishes it: one issue, complete.
    _due(api)
    world.run_actions()
    assert _row(api, row["id"])["state"] == "done"
    assert len(_created(api)) == 1
    _assert_complete(api, issue)


@requires_db
def test_create_keeps_lease_for_an_overlapping_executor(world, api, monkeypatch):
    """SC-002: a create starts only with lease enough left for its POST to
    land, so an executor that reclaims the row once the lease runs out
    cannot miss an issue still in flight and file a second one."""
    row = _planned(world, api)
    fake = api.fake
    real_label, real_create = fake._repo_label, fake._issue_create

    def lease(seconds: int) -> None:
        with api.db.transaction() as conn:
            conn.execute(
                "UPDATE plane_actions SET not_before = CURRENT_TIMESTAMP "
                "+ (%s * INTERVAL '1 second') WHERE id = %s",
                (seconds, row["id"]),
            )

    def running_down(*args):
        # Executor A's lease runs down while it ensures the labels: still
        # live, too short to outlast a create.
        lease(task.CREATE_LEASE_LEFT_SECONDS - 1)
        return real_label(*args)

    left = []

    def create(bearer, path, body):
        with api.db.transaction() as conn:
            left.append(
                conn.execute(
                    "SELECT EXTRACT(EPOCH FROM not_before - CURRENT_TIMESTAMP) "
                    "AS s FROM plane_actions WHERE id = %s",
                    (row["id"],),
                ).fetchone()["s"]
            )
        return real_create(bearer, path, body)

    monkeypatch.setattr(fake, "_repo_label", running_down)
    monkeypatch.setattr(fake, "_issue_create", create)
    world.run_actions()
    state = _row(api, row["id"])
    assert state["state"] == "pending" and "too near its end" in state["last_error"]
    assert _created(api) == [] and _tasks(api) == []
    # Executor B reclaims the row with a fresh lease: one create, well
    # inside it.
    monkeypatch.setattr(fake, "_repo_label", real_label)
    _due(api)
    world.run_actions()
    assert _row(api, row["id"])["state"] == "done"
    (issue,) = _tasks(api)
    assert len(_created(api)) == 1
    assert len(left) == 1 and left[0] > task.CREATE_LEASE_LEFT_SECONDS
    _assert_complete(api, issue)


@requires_db
@pytest.mark.parametrize("field", ["user", "body"])
def test_incomplete_lookup_record_fails_closed(world, api, field):
    row = _planned(world, api)
    other = {
        "id": 777,
        "number": 7,
        "node_id": "I_7",
        "title": "unrelated",
        "body": None,
        "state": "closed",
        "labels": [],
        "user": {"login": "someone"},
    }
    del other[field]
    api.fake.issues[("acme/app", 7)] = other
    world.run_actions()
    assert _row(api, row["id"])["state"] == "pending"
    assert "without author or body" in _row(api, row["id"])["last_error"]
    with api.db.transaction() as conn:
        conn.execute(
            "UPDATE plane_actions SET attempts = %s WHERE id = %s",
            (outbox.MAX_ATTEMPTS - 1, row["id"]),
        )
    _due(api)
    world.run_actions()
    assert _row(api, row["id"])["state"] == "failed"
    assert _created(api) == [] and _tasks(api) == []
    (note,) = _hand_offs(api)
    assert "could not file" in note["body"] and "could not confirm" in note["body"]


@requires_db
@pytest.mark.parametrize("ending", ["lapsed", "lost"])
def test_final_attempt_create_is_reconciled_and_handed_off(
    world, api, monkeypatch, ending
):
    """The last attempt's create lands, but its number is never saved: the
    lease expires mid-create and the claim sweep fails the row ("lapsed"),
    or the answer is lost ("lost"). The terminal hand-off, under its own
    claim, finds that issue by its marker and names it on the epic."""
    row = _planned(world, api)
    fake = api.fake
    fake.enforce_repository_scope = True
    real_create = fake._issue_create
    with api.db.transaction() as conn:
        conn.execute(
            "UPDATE plane_actions SET attempts = %s WHERE id = %s",
            (outbox.MAX_ATTEMPTS - 1, row["id"]),
        )

    def create(bearer, path, body):
        answer = real_create(bearer, path, body)
        if ending == "lost":
            return httpx.Response(503, json={"message": "unavailable"})
        with api.db.transaction() as conn:
            conn.execute(
                "UPDATE plane_actions SET not_before = CURRENT_TIMESTAMP "
                "- INTERVAL '1 second' WHERE id = %s",
                (row["id"],),
            )
        # Another executor's claim sweep fails the spent row meanwhile.
        assert outbox.claim_due(api.db, 0, exhausted=task.hand_off) == []
        return answer

    monkeypatch.setattr(fake, "_issue_create", create)
    world.run_actions()
    state = _row(api, row["id"])
    assert state["state"] == "failed"
    if ending == "lapsed":
        assert "issue" not in state["result"]
        assert state["last_error"] == "attempts exhausted without an outcome"
        # Held past a write the lapsed executor may still have in flight.
        assert _hand_offs(api) == []
        _due(api)
        world.run_actions()
    (issue,) = _tasks(api)
    assert len(_created(api)) == 1
    (note,) = _hand_offs(api)
    assert f"as acme/app#{issue['number']} but could not finish" in note["body"]
    assert "do not file another" in note["body"]
    (unfiled,) = [a for a in world.actions() if a["kind"] == task.UNFILED]
    assert unfiled["state"] == "done"
    assert unfiled["result"]["issue"] == issue["number"]
    # Recorded on the filing row too: that row is the pending gate (FR-007).
    assert _row(api, row["id"])["result"]["issue"] == issue["number"]
    # A replayed hand-off posts nothing more.
    with api.db.transaction() as conn:
        conn.execute(
            "UPDATE plane_actions SET state = 'pending' WHERE id = %s",
            (unfiled["id"],),
        )
    world.run_actions()
    assert len(_hand_offs(api)) == 1


@requires_db
def test_publication_fails_closed(world, api, monkeypatch):
    row = _planned(world, api)
    fake = api.fake
    # A doctored target outside the row's repository: refused, handed off.
    foreign = _duplicate(world, api, row, repo="evil/elsewhere")
    with api.db.transaction() as conn:
        conn.execute(
            "UPDATE plane_actions SET state = 'done' WHERE id = %s", (row["id"],)
        )
    world.run_actions()
    assert _row(api, foreign)["state"] == "failed"
    assert "target repository" in _row(api, foreign)["last_error"]
    (note,) = _hand_offs(api)
    assert note["body"].startswith("<!-- autop -->")
    # An epic outside the project: refused; no comment can name it there.
    epic = _duplicate(world, api, row, epic="evil/elsewhere#1")
    world.run_actions()
    assert "epic is not in the project" in _row(api, epic)["last_error"]
    # The ATC App no longer covers acme/app.
    with api.db.transaction() as conn:
        conn.execute(
            "UPDATE app_installations SET repository_selection = 'selected' "
            "WHERE app = 'atc'"
        )
        conn.execute(
            "DELETE FROM installation_repos WHERE repo_id = 8801 AND "
            "installation_id IN (SELECT installation_id FROM app_installations "
            "WHERE app = 'atc')"
        )
    uncovered = _duplicate(world, api, row, uncovered=True)
    world.run_actions()
    assert _row(api, uncovered)["state"] == "failed"
    assert "does not cover" in _row(api, uncovered)["last_error"]
    assert _created(api) == [] and _tasks(api) == []
    with api.db.transaction() as conn:
        conn.execute(
            "UPDATE app_installations SET repository_selection = 'all' "
            "WHERE app = 'atc'"
        )
    # An unreadable lookup never creates; retries, then hands off for good.
    monkeypatch.setattr(
        fake, "_issue_list", lambda *a: httpx.Response(403, json={"message": "no"})
    )
    unreadable = _duplicate(world, api, row, unreadable=True)
    world.run_actions()
    assert _row(api, unreadable)["state"] == "pending"
    with api.db.transaction() as conn:
        conn.execute(
            "UPDATE plane_actions SET attempts = %s WHERE id = %s",
            (outbox.MAX_ATTEMPTS - 1, unreadable),
        )
    _due(api)
    world.run_actions()
    assert _row(api, unreadable)["state"] == "failed"
    assert _created(api) == [] and _tasks(api) == []
    # One hand-off per identity, however many rows of it failed.
    assert len(_hand_offs(api)) == 1
    # The repository left the project: the executor's own scope check refuses
    # before the handler runs, and the epic still hears of it.
    with api.db.transaction() as conn:
        conn.execute("DELETE FROM project_repos WHERE repo_id = 8801")
    gone = _duplicate(world, api, row, identity="b" * 32)
    world.run_actions()
    assert _row(api, gone)["state"] == "failed"
    assert "no longer part of the project" in _row(api, gone)["last_error"]
    assert len(_hand_offs(api)) == 2
    assert _created(api) == [] and _tasks(api) == []
