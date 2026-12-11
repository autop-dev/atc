"""The authoring filing's outbox actions (control spec 042 US13, S13.1 to
S13.3, FR-022 to FR-027, FR-030, FR-062): a confirmed proposal run through
the outbox against the fake GitHub's issues, board, refs and merges."""

from __future__ import annotations

import copy
import json

import psycopg
import pytest

from atc import actions
from atc.db import StoreUnavailable
from atc.flows import authoring_filing
from atc.github import issues, refs
from atc.github.client import GitHubError
from atc.store import actions as store_actions
from atc.store.authoring import AuthoringStore
from atc.store.workspace import WorkspaceStore
from tests.conftest import requires_db
from tests.test_authoring_filing import (
    PATH,
    SHA,
    SPEC_TEXT,
    _proposal,
    _proposed,
    _story,
)
from tests.world import World

BASE = "c" * 40
EPIC_BRANCH = "epic/042-issue-authoring-chat"


@pytest.fixture
def chat(api):
    return _chat(api)


def _chat(api, config=None):
    w = World(api, config)
    db = api.db
    project = WorkspaceStore(db, w.workspace_id).project(w.project)
    store = AuthoringStore(db, w.workspace_id)
    with db.transaction() as conn:
        account = str(
            conn.execute(
                "SELECT tenant_id FROM workspaces WHERE id = %s", (w.workspace_id,)
            ).fetchone()["tenant_id"]
        )
    fake = api.fake
    fake.files[("acme/control", SHA, PATH)] = SPEC_TEXT
    fake.branch_heads[("acme/app", "main")] = BASE
    fake.branch_heads[("acme/control", "main")] = BASE
    fake.issues[("acme/app", 100)] = {"id": 900_100, "number": 100, "body": ""}
    return w, api.app.state.services, store, project, account


def _confirm(chat, proposal=None):
    w, svc, store, project, account = chat
    session = _proposed(chat, proposal)
    w.api.fake.branch_heads[("acme/control", f"authoring/{session.id}")] = SHA
    authoring_filing.confirm(svc, store, session, project, account)
    return session


def _issue(fake, sid: str, index: int) -> dict:
    marker = f"Autop-authoring: {sid}/{index}"
    return next(i for i in fake.issues.values() if marker in str(i.get("body")))


def _due(w) -> None:
    with w.api.db.transaction() as conn:
        conn.execute("UPDATE plane_actions SET not_before = CURRENT_TIMESTAMP")


def _row(w, dedup: str) -> dict:
    return next(a for a in w.actions() if a["dedup_key"] == dedup)


def _audited(w, kind: str | None = None) -> int:
    kinds = [kind] if kind else list(actions.AUTHORING)
    with w.api.db.transaction() as conn:
        return len(
            conn.execute(
                "SELECT 1 FROM audit_log WHERE action = ANY(%s)", (kinds,)
            ).fetchall()
        )


def _landed(w, sid: str, state: str = "open", labels=("autop", "P1")) -> None:
    """Story 2 (acme/control) created before a crash lost its answer."""
    planned = {a["dedup_key"]: a["payload"] for a in w.actions()}
    landed = planned[f"authoring:{sid}:2:issue"]
    w.api.fake.issues[("acme/control", 77)] = {
        "id": 900_077,
        "number": 77,
        "node_id": "I_77",
        "title": landed["title"],
        "body": landed["body"],
        "state": state,
        "labels": [{"name": name} for name in labels],
        "user": {"login": "autop-atc[bot]"},
    }


@requires_db
def test_a_confirmed_proposal_is_filed_in_order_once(chat):
    w, _, store, _, _ = chat
    fake = w.api.fake
    fake.enforce_repository_scope = True
    session = _confirm(chat)
    sid = session.id
    w.run_actions()
    writes = [(x["what"], x["repo"]) for x in w.writes() if x["what"] != "label"]
    creates = w.writes("create_issue")
    # S4.2: the epic, its direct stories P1 first, the standalone item,
    # the links, then the authoring branch merged and deleted.
    assert [x["body"]["title"] for x in creates] == [
        "Epic: chat",
        "Story 2",
        "Story 1",
        "Story 3",
    ]
    order = [what for what, _ in writes]
    assert "create_ref" not in order
    assert order.index("create_issue") < order.index("merges")
    assert writes[-2:] == [("merges", "acme/control"), ("delete_ref", "acme/control")]
    assert {x["app"] for x in w.writes()} == {"atc"}  # FR-030: ATC only
    epic, story1 = _issue(fake, sid, 0), _issue(fake, sid, 1)
    assert [x["name"] for x in epic["labels"]] == ["autop", "epic", "P1"]
    assert [x["name"] for x in story1["labels"]] == ["autop", "P2"]
    assert {"autop", "epic", "P1", "P2", "P3"} <= set(fake.labels["acme/app"])
    assert "Direct repositories: acme/app, acme/control" in epic["body"]
    assert "Integration branch:" not in story1["body"]
    assert f"Spec: acme/control@{SHA}:{PATH}#user-story-2" in story1["body"]
    story2 = _issue(fake, sid, 2)
    assert "Integration branch:" not in story2["body"]
    # The index blocker's line is written at create (FR-023).
    assert f"Blocked-by: acme/control#{story2['number']}" in story1["body"]
    assert "Blocked-by: acme/app#100" in story1["body"]
    card = fake.card("acme", 1, "acme/app", epic["number"])
    assert (card["status"], card.get("priority")) == ("Todo", "P1")
    # FR-024: native sub-issues and blocked-by links.
    assert {"id": story1["id"]} in fake.subs[("acme/app", epic["number"])]
    deps = fake.dependencies[("acme/app", story1["number"])]
    assert {d["id"] for d in deps} == {story2["id"], 900_100}
    assert ("acme/app", EPIC_BRANCH) not in fake.branch_heads
    assert ("acme/control", EPIC_BRANCH) not in fake.branch_heads
    assert ("acme/control", f"authoring/{sid}") not in fake.branch_heads
    done = store.get(sid)
    assert done.state == "filed"
    assert done.filing["items"] == {
        str(i): {
            "issue": f"{i_['repo']}#{_issue(fake, sid, i)['number']}",
            "assignees": ["alice"],
        }
        for i, i_ in enumerate(_proposal()["items"])
    }
    assert done.filing["merge"]["outcome"] == "merged"
    assert {a["state"] for a in w.actions()} == {"done"}
    with w.api.db.transaction() as conn:
        audited = conn.execute(
            "SELECT action FROM audit_log WHERE action = ANY(%s)",
            (list(actions.AUTHORING),),
        ).fetchall()
    assert len(audited) == len(w.actions())  # S13.3: one event per action
    # Run again, and confirm again: nothing is written twice.
    before = len(w.writes())
    w.run_actions()
    assert len(w.writes()) == before


@requires_db
def test_issue_assigns_after_create_and_records_dropped_logins(chat):
    w, _, store, _, _ = chat
    proposal = copy.deepcopy(_proposal())
    proposal["items"][0]["assignees"] = ["alice", "zed"]
    w.api.fake.unassignable_logins.add("zed")
    session = _confirm(chat, proposal)
    w.run_actions()
    writes = w.writes()
    create = next(
        i for i, write in enumerate(writes) if write["what"] == "create_issue"
    )
    assign = next(i for i, write in enumerate(writes) if write["what"] == "assignees")
    assert create < assign
    item = store.get(session.id).filing["items"]["0"]
    assert item["assignees"] == ["alice"]
    assert item["not_assigned"] == ["zed"]
    row = _row(w, f"authoring:{session.id}:0:issue")
    assert row["state"] == "done" and row["result"]["assigned"] == ["alice"]


@requires_db
def test_assign_error_keeps_issue_and_card_and_completes(chat, monkeypatch):
    w, _, store, _, _ = chat
    session = _confirm(chat)

    def refused(*_args, **_kwargs):
        raise GitHubError(503, "POST /repos/{repo}/issues/{number}/assignees")

    monkeypatch.setattr(issues, "add_assignees", refused)
    w.run_actions()
    item = store.get(session.id).filing["items"]["0"]
    number = _issue(w.api.fake, session.id, 0)["number"]
    assert item["issue"] == f"acme/app#{number}"
    assert item["assignees"] == [] and "503" in item["assign_error"]
    assert w.api.fake.card("acme", 1, "acme/app", number)["status"] == "Todo"
    assert _row(w, f"authoring:{session.id}:0:issue")["state"] == "done"


@requires_db
def test_non_json_assignment_response_keeps_issue_and_card_and_completes(chat):
    w, _, store, _, _ = chat
    w.api.fake.issue_assignee_non_json = True
    session = _confirm(chat)
    w.run_actions()
    item = store.get(session.id).filing["items"]["0"]
    number = _issue(w.api.fake, session.id, 0)["number"]
    assert item["issue"] == f"acme/app#{number}"
    assert item["assignees"] == [] and "invalid JSON" in item["assign_error"]
    assert w.api.fake.card("acme", 1, "acme/app", number)["status"] == "Todo"
    assert _row(w, f"authoring:{session.id}:0:issue")["state"] == "done"


@requires_db
def test_recorded_assignment_is_not_repeated_on_retry(chat):
    w, _, store, _, _ = chat
    w.api.fake.fail_board_writes.add("add")
    session = _confirm(chat)
    w.run_actions()
    first = w.writes("assignees")
    row = _row(w, f"authoring:{session.id}:0:issue")
    assert len(first) == 1 and row["result"]["assigned"] == ["alice"]
    repo, number = first[0]["repo"], first[0]["number"]
    w.api.fake.fail_board_writes.clear()
    _due(w)
    w.run_actions()
    # The other proposal items now file for the first time; only this
    # issue's recorded assignment must remain unchanged across the retry.
    assignments = w.writes("assignees")
    assert [
        write
        for write in assignments
        if (write["repo"], write["number"]) == (repo, number)
    ] == first
    assert len(assignments) == len(_proposal()["items"])
    assert len({(write["repo"], write["number"]) for write in assignments}) == len(
        assignments
    )
    assert _row(w, f"authoring:{session.id}:0:issue")["state"] == "done"
    assert store.get(session.id).state == "filed"
    assert store.get(session.id).filing["items"]["0"]["assignees"] == ["alice"]


@requires_db
@pytest.mark.parametrize("payload_form", ["empty", "absent"])
def test_no_assignee_request_for_empty_or_absent_list(chat, payload_form):
    w, _, store, _, _ = chat
    proposal = copy.deepcopy(_proposal())
    for item in proposal["items"]:
        item["assignees"] = []
    session = _confirm(chat, proposal)
    if payload_form == "absent":
        with w.api.db.transaction() as conn:
            conn.execute(
                "UPDATE plane_actions SET payload = payload - 'assignees' "
                "WHERE group_key = %s AND kind = 'authoring_issue'",
                (f"authoring:{session.id}",),
            )
    w.run_actions()
    assert not w.writes("assignees")
    assert store.get(session.id).state == "filed"


@requires_db
def test_file_issue_makes_no_assignee_request(chat):
    w, _, _, project, _ = chat
    with w.api.db.transaction() as conn:
        store_actions.plan(
            conn,
            w.workspace_id,
            project.id,
            "test:file-issue",
            [
                store_actions.Planned(
                    "file_issue",
                    "test:file-issue",
                    repo_id=project.repo_ids[0],
                    payload={
                        "title": "Plane-made issue",
                        "body": "Filed by the plane.",
                        "labels": ["autop", "P2"],
                        "board_status": "Todo",
                        "board_priority": "P2",
                    },
                )
            ],
        )
    w.run_actions()
    assert len(w.writes("create_issue")) == 1
    assert not w.writes("assignees")


@requires_db
def test_link_step_keeps_the_items_assignment_record(chat):
    w, _, store, _, _ = chat
    session = _confirm(chat)
    w.run_actions()
    item = store.get(session.id).filing["items"]["1"]
    assert item["issue"].startswith("acme/app#")
    assert item["assignees"] == ["alice"]


@requires_db
@pytest.mark.parametrize(
    ("state", "labels"), [("open", ("autop", "P1")), ("closed", ())]
)
def test_a_create_whose_answer_was_lost_is_found_by_its_marker(chat, state, labels):
    """S13.1, FR-026: a story created before the crash is found by its
    marker, also once closed or stripped of `autop`, never created again; a
    refused create records the item's error and retries."""
    w, _, store, _, _ = chat
    fake = w.api.fake
    session = _confirm(chat)
    sid = session.id
    _landed(w, sid, state, labels)
    fake.issue_create_errors["Story 1"] = 403
    w.run_actions()
    kept = store.get(sid)
    assert kept.state == "filing"
    assert kept.filing["items"]["2"] == {
        "issue": "acme/control#77",
        "assignees": ["alice"],
    }
    assert "403" in kept.filing["items"]["1"]["error"]
    assert "Story 2" not in [x["body"]["title"] for x in w.writes("create_issue")]
    del fake.issue_create_errors["Story 1"]
    _due(w)
    w.run_actions()
    done = store.get(sid)
    assert done.state == "filed"
    assert done.filing["items"]["1"]["issue"].startswith("acme/app#")
    titles = [x["body"]["title"] for x in w.writes("create_issue")]
    assert titles.count("Story 1") == 1 and "Story 2" not in titles


@requires_db
@pytest.mark.parametrize("line", ["> Autop-authoring: {}", "- autop-authoring: `{}`"])
def test_a_marker_the_body_states_finds_a_lost_create(chat, line):
    """FR-026: a body stating its own marker (quoted, listed, another case)
    gets no canonical one appended, and reconciliation reads it as filing
    accepted it: a create whose answer was lost is found, never repeated."""
    w, svc, store, project, account = chat
    session = _proposed(chat)
    proposal = _proposal()
    proposal["items"][2]["body"] += "\n" + line.format(f"{session.id}/2") + "\n"
    with w.api.db.transaction() as conn:
        conn.execute(
            "UPDATE authoring_sessions SET proposal = %s::jsonb WHERE id = %s",
            (json.dumps(proposal), session.id),
        )
    w.api.fake.branch_heads[("acme/control", f"authoring/{session.id}")] = SHA
    authoring_filing.confirm(svc, store, store.get(session.id), project, account)
    _landed(w, session.id)
    assert "\nAutop-authoring:" not in w.api.fake.issues[("acme/control", 77)]["body"]
    w.run_actions()
    done = store.get(session.id)
    assert done.state == "filed"
    assert done.filing["items"]["2"]["issue"] == "acme/control#77"
    assert "Story 2" not in [x["body"]["title"] for x in w.writes("create_issue")]


@requires_db
def test_a_refused_merge_is_a_plane_message_and_the_session_is_filed(chat):
    w, _, store, _, _ = chat
    w.api.fake.merge_answer = 409
    session = _confirm(chat)
    w.run_actions()
    done = store.get(session.id)
    branch = f"authoring/{session.id}"
    assert done.state == "filed"
    assert done.filing["merge"]["outcome"].startswith("refused: ")
    assert w.api.fake.branch_heads[("acme/control", branch)] == SHA
    plane = [m.content for m in done.messages if m.role == "plane"]
    assert len(plane) == 1 and branch in plane[0]
    assert not w.writes("delete_ref")


@requires_db
def test_a_fast_forward_is_preferred_and_moves_the_default_branch(chat):
    w, _, store, _, _ = chat
    w.api.fake.fast_forward = True
    session = _confirm(chat)
    w.run_actions()
    assert w.api.fake.branch_heads[("acme/control", "main")] == SHA
    assert not w.writes("merges")
    assert store.get(session.id).filing["merge"]["outcome"] == "fast-forward"


@requires_db
def test_a_human_item_is_labelled_and_an_existing_branch_is_kept(chat):
    """FR-062: `human: true` gets `human-task` and no branch; a pre-existing
    integration branch is left untouched (S4.2)."""
    w, _, store, _, _ = chat
    fake = w.api.fake
    fake.branch_heads[("acme/app", EPIC_BRANCH)] = "e" * 40
    proposal = copy.deepcopy(_proposal())
    proposal["items"][2]["body"] += (
        "\n"
        + """## Human intervention
- Action: Workspace owner accepts the vendor invitation.
- Why automation cannot: Acceptance requires the owner's interactive identity.
- Evidence: Vendor setup instructions require the invited owner to accept.
- Resume when: The vendor reports the workspace membership as active.
"""
    )
    proposal["items"][2]["human"] = True  # the only acme/control story
    session = _confirm(chat, proposal)
    w.run_actions()
    human = _issue(fake, session.id, 2)
    assert "human-task" in [x["name"] for x in human["labels"]]
    assert "Integration branch:" not in human["body"]
    assert ("acme/control", EPIC_BRANCH) not in fake.branch_heads
    assert fake.branch_heads[("acme/app", EPIC_BRANCH)] == "e" * 40
    assert not w.writes("create_ref")
    assert store.get(session.id).state == "filed"


@requires_db
def test_a_paused_project_files_nothing_until_it_resumes(chat):
    w, _, store, _, _ = chat
    session = _confirm(chat)
    with w.api.db.transaction() as conn:
        conn.execute("UPDATE projects SET status = 'paused'")
    w.run_actions()
    assert not w.writes("create_issue")
    assert {a["state"] for a in w.actions()} == {"pending"}
    with w.api.db.transaction() as conn:
        conn.execute("UPDATE projects SET status = 'active'")
    _due(w)
    w.run_actions()
    assert store.get(session.id).state == "filed"


@requires_db
def test_a_discarded_branch_is_deleted_only_at_its_pinned_head(chat):
    w, svc, store, _, account = chat
    fake = w.api.fake
    session = _proposed(chat)
    branch = f"authoring/{session.id}"
    fake.branch_heads[("acme/control", branch)] = "f" * 40  # a newer push
    authoring_filing.discard(svc, store, session, account)
    w.run_actions()
    assert fake.branch_heads[("acme/control", branch)] == "f" * 40
    again = _proposed(chat)
    fake.branch_heads[("acme/control", f"authoring/{again.id}")] = SHA
    authoring_filing.discard(svc, store, again, account)
    w.run_actions()
    assert ("acme/control", f"authoring/{again.id}") not in fake.branch_heads


@requires_db
def test_a_no_spec_discard_deleted_late_keeps_the_next_turns_push(chat):
    """Constitution III: a no-spec proposal pins no commit, so its discard
    records the branch head read then; a deletion run after the next turn
    pushed keeps that push, and a branch already gone plans no deletion."""
    w, svc, store, _, account = chat
    fake = w.api.fake
    session = _proposed(chat, spec=None)
    branch = ("acme/control", f"authoring/{session.id}")
    fake.branch_heads[branch] = "a" * 40  # an earlier turn's push
    authoring_filing.discard(svc, store, session, account)
    (row,) = [a for a in w.actions() if a["kind"] == "authoring_branch_delete"]
    assert row["payload"]["sha"] == "a" * 40
    fake.branch_heads[branch] = "b" * 40  # the next turn's push
    w.run_actions()
    assert fake.branch_heads[branch] == "b" * 40
    assert _row(w, row["dedup_key"])["result"]["note"] == "kept: a newer push"
    assert not w.writes("delete_ref")
    gone = _proposed(chat, spec=None)
    authoring_filing.discard(svc, store, gone, account)
    assert store.get(gone.id).state == "open"
    assert len([a for a in w.actions() if a["kind"] == "authoring_branch_delete"]) == 1


@requires_db
@pytest.mark.parametrize("fail", ["add", "status", "priority"])
def test_a_failed_board_write_retries_with_the_saved_issue(chat, fail):
    """FR-023: a board write that fails keeps the created issue on the row,
    records the item's error and retries; the session is `filed` only once
    the card is Todo with its Priority, and the issue is created once."""
    w, _, store, _, _ = chat
    fake = w.api.fake
    fake.fail_board_writes.add(fail)
    session = _confirm(chat)
    w.run_actions()
    kept = store.get(session.id)
    assert kept.state == "filing"
    assert "is not on the board yet" in kept.filing["items"]["0"]["error"]
    epic = _row(w, f"authoring:{session.id}:0:issue")
    assert epic["state"] == "pending" and epic["result"]["issue"]
    fake.fail_board_writes.clear()
    _due(w)
    w.run_actions()
    number = _issue(fake, session.id, 0)["number"]
    card = fake.card("acme", 1, "acme/app", number)
    assert (card["status"], card.get("priority")) == ("Todo", "P1")
    assert [x["body"]["title"] for x in w.writes("create_issue")].count(
        "Epic: chat"
    ) == 1
    done = store.get(session.id)
    assert done.state == "filed"
    assert done.filing["items"]["0"] == {
        "issue": f"acme/app#{number}",
        "assignees": ["alice"],
    }


@requires_db
def test_a_lapsed_claim_settles_nothing(chat, monkeypatch):
    """Constitution III: a merge refused after its claim was handed out
    again records no `plane` message, no merge outcome and no audit event."""
    w, _, store, _, _ = chat
    session = _confirm(chat)

    def reclaimed(*_args, **_kwargs):
        with w.api.db.transaction() as conn:
            conn.execute(
                "UPDATE plane_actions SET attempts = attempts + 1 "
                "WHERE kind = 'authoring_merge'"
            )
        raise GitHubError(409, "POST /repos/{repo}/merges")

    monkeypatch.setattr(refs, "merge", reclaimed)
    w.run_actions()
    kept = store.get(session.id)
    assert "merge" not in kept.filing
    assert not [m for m in kept.messages if m.role == "plane"]
    assert _row(w, f"authoring:{session.id}:merge")["state"] == "running"
    assert _audited(w, "authoring_merge") == 0


@requires_db
def test_a_crash_after_settling_never_audits_twice(chat, monkeypatch):
    """Constitution III: a step completes its row with its audit event, so
    an executor that dies before its own `finish` leaves nothing to redo."""
    w, _, store, _, _ = chat
    session = _confirm(chat)
    finish = actions.store.finish

    def crash(db, action, state, **kwargs):
        if state == "done":
            raise StoreUnavailable("the executor died")
        return finish(db, action, state, **kwargs)

    monkeypatch.setattr(actions.store, "finish", crash)
    w.run_actions()
    monkeypatch.setattr(actions.store, "finish", finish)
    _due(w)
    w.run_actions()
    assert {a["state"] for a in w.actions()} == {"done"}
    assert _audited(w) == len(w.actions())
    assert store.get(session.id).state == "filed"


@requires_db
def test_a_refused_branch_creation_is_not_a_kept_branch(chat):
    """FR-022: a 422 that left no ref fails the branch step (retried), never
    reads as an existing branch."""
    w, _, store, _, _ = chat
    w.api.fake.refuse_create_ref = True
    proposal = _proposal()
    # Two stories in this repository still require an integration branch.
    proposal["items"].append(_story(4, "acme/control"))
    session = _confirm(chat, proposal)
    w.run_actions()
    row = _row(w, f"authoring:{session.id}:0:branch:acme/control")
    assert row["state"] == "pending" and "422" in row["last_error"]
    assert ("acme/control", EPIC_BRANCH) not in w.api.fake.branch_heads
    assert store.get(session.id).state == "filing"
    w.api.fake.refuse_create_ref = False
    _due(w)
    w.run_actions()
    assert _row(w, row["dedup_key"])["state"] == "done"
    assert w.api.fake.branch_heads[("acme/control", EPIC_BRANCH)] == BASE
    order = [x["what"] for x in w.writes()]
    assert order.index("create_ref") < order.index("merges")
    assert store.get(session.id).state == "filed"


@requires_db
def test_a_child_of_another_parent_is_not_linked(chat):
    """FR-024: a 422 for a child that belongs to another parent fails the
    link step; it is never taken for the epic's sub-issue."""
    w, _, store, _, _ = chat
    fake = w.api.fake
    session = _confirm(chat)
    sid = session.id
    _landed(w, sid)
    fake.subs[("acme/control", 5)] = [{"id": 900_077}]
    w.run_actions()
    row = _row(w, f"authoring:{sid}:2:link")
    assert row["state"] == "pending" and "422" in row["last_error"]
    epic = _issue(fake, sid, 0)["number"]
    assert {"id": 900_077} not in fake.subs.get(("acme/app", epic), [])
    kept = store.get(sid)
    assert kept.state == "filing"
    # US13 scenario 1: the item keeps its issue and shows its last error.
    item = kept.filing["items"]["2"]
    assert item["issue"] == "acme/control#77"
    assert "not linked yet" in item["error"] and "422" in item["error"]
    fake.subs[("acme/control", 5)] = []
    _due(w)
    w.run_actions()
    done = store.get(sid)
    assert done.state == "filed"
    assert done.filing["items"]["2"] == {
        "issue": "acme/control#77",
        "assignees": ["alice"],
    }


@requires_db
@pytest.mark.parametrize("answer", [204, 409])
def test_a_branch_gone_before_the_merge_still_merges_the_pinned_commit(chat, answer):
    """US13 scenario 2: the pinned commit is merged (or its refusal is a
    `plane` message) and `filing.merge` recorded, the branch gone or not."""
    w, _, store, _, _ = chat
    fake = w.api.fake
    fake.merge_answer = answer
    session = _confirm(chat)
    del fake.branch_heads[("acme/control", f"authoring/{session.id}")]
    w.run_actions()
    (merged,) = w.writes("merges")
    assert merged["body"]["head"] == SHA
    done = store.get(session.id)
    assert done.state == "filed"
    plane = [m.content for m in done.messages if m.role == "plane"]
    if answer == 204:
        assert done.filing["merge"]["outcome"] == "already merged"
        assert not plane
    else:
        assert done.filing["merge"]["outcome"].startswith("refused: ")
        assert len(plane) == 1 and SHA in plane[0]


@requires_db
def test_a_later_blocker_keeps_the_order_and_its_line_is_the_links(chat, monkeypatch):
    """FR-022: issues are created in S4.2 order even when a blocker comes
    later; FR-023/FR-024: once both exist, the link step appends the missing
    `Blocked-by:` line to the body as just read, keeping a person's edit."""
    w, _, _, _, _ = chat
    fake = w.api.fake
    proposal = copy.deepcopy(_proposal())
    proposal["items"][1]["blocked_by"] = [3, "acme/app#100"]
    proposal["items"][3]["blocked_by"] = []
    session = _confirm(chat, proposal)
    sid = session.id
    create, add = issues.create_issue, issues.add_blocked_by

    def created(client, token, repo, **kw):
        out = create(client, token, repo, **kw)
        if kw["title"] == "Story 1":  # a person edits it before its link
            fake.issues[(repo, out["number"])]["body"] += "\nA person's note."
        return out

    def linked(client, token, repo, number, blocker_id):
        fake.issues[(repo, number)]["body"] += "\nA later note."
        return add(client, token, repo, number, blocker_id)

    monkeypatch.setattr(issues, "create_issue", created)
    monkeypatch.setattr(issues, "add_blocked_by", linked)
    w.run_actions()
    assert [x["body"]["title"] for x in w.writes("create_issue")] == [
        "Epic: chat",
        "Story 2",
        "Story 1",
        "Story 3",
    ]
    story1, story3 = _issue(fake, sid, 1), _issue(fake, sid, 3)
    line = f"Blocked-by: acme/app#{story3['number']}"
    at_create = next(
        x["body"]["body"]
        for x in w.writes("create_issue")
        if x["body"]["title"] == "Story 1"
    )
    assert line not in at_create and "Blocked-by: acme/app#100" in at_create
    patches = w.writes("patch")
    assert [x["number"] for x in patches] == [story1["number"]]
    assert patches[0]["body"]["body"].endswith(f"A person's note.\n{line}")
    assert story1["body"].count(line) == 1 and "A later note." in story1["body"]
    deps = fake.dependencies[("acme/app", story1["number"])]
    assert {d["id"] for d in deps} == {story3["id"], 900_100}


def _blocked_later(chat):
    """Story 1 blocked by Story 3, which S4.2 order files after it."""
    proposal = copy.deepcopy(_proposal())
    proposal["items"][1]["blocked_by"] = [3, "acme/app#100"]
    proposal["items"][3]["blocked_by"] = []
    return _confirm(chat, proposal)


@requires_db
def test_an_edit_between_the_read_and_the_body_write_is_kept(chat, monkeypatch):
    """FR-023: a person's edit saved after the link step read the body and
    before its write is found in the edit history and written again with
    the `Blocked-by:` line, never lost."""
    w, _, store, _, _ = chat
    fake = w.api.fake
    sid = _blocked_later(chat).id
    edit = issues.edit_body

    def raced(client, token, repo, number, body):
        if not w.writes("patch"):  # the person saves first
            text = fake.issues[(repo, number)]["body"] + "\nA person's note."
            fake.edit_issue_body(repo, number, text)
        return edit(client, token, repo, number, body)

    monkeypatch.setattr(issues, "edit_body", raced)
    w.run_actions()
    assert store.get(sid).state == "filed"
    story1, story3 = _issue(fake, sid, 1), _issue(fake, sid, 3)
    line = f"Blocked-by: acme/app#{story3['number']}"
    assert story1["body"].endswith(f"A person's note.\n{line}")
    assert story1["body"].count(line) == 1
    assert len(w.writes("patch")) == 2


@requires_db
def test_a_body_read_without_its_text_writes_nothing(chat, monkeypatch):
    """Constitution III / FR-006: an issue read without its body is never
    rewritten as an empty one: the link step records the item's error and
    retries, then appends the line to the issue's own text."""
    w, _, store, _, _ = chat
    fake = w.api.fake
    sid = _blocked_later(chat).id
    read, strip = issues.issue, [True]

    def stripped(client, token, repo, number):
        out = read(client, token, repo, number)
        if strip and out.get("title") == "Story 1":
            out = {k: v for k, v in out.items() if k != "body"}
        return out

    monkeypatch.setattr(issues, "issue", stripped)
    w.run_actions()
    kept = store.get(sid)
    assert kept.state == "filing"
    assert "(without body)" in kept.filing["items"]["1"]["error"]
    assert w.writes("patch") == []
    strip.clear()
    _due(w)
    w.run_actions()
    assert store.get(sid).state == "filed"
    story1 = _issue(fake, sid, 1)
    assert f"Autop-authoring: {sid}/1" in story1["body"]
    assert "Spec: " in story1["body"]
    assert story1["body"].endswith(
        f"Blocked-by: acme/app#{_issue(fake, sid, 3)['number']}"
    )


@requires_db
@pytest.mark.parametrize("where", ["child", "blocker", "listed"])
def test_an_issue_read_without_its_id_records_the_error(chat, monkeypatch, where):
    """FR-006: the child, a blocker or a listed blocker read without its id
    records the item's last error (never a `KeyError`) and retries."""
    w, _, store, _, _ = chat
    fake = w.api.fake
    sid = _blocked_later(chat).id
    read, listed, strip = issues.issue, issues.blocked_by, [True]
    title = "Story 3" if where == "blocker" else "Story 1"

    def stripped(client, token, repo, number):
        out = read(client, token, repo, number)
        if strip and where != "listed" and out.get("title") == title:
            out = {k: v for k, v in out.items() if k != "id"}
        return out

    def unlisted(client, token, repo, number):
        out = listed(client, token, repo, number)
        story1 = fake.issues.get((repo, number), {}).get("title") == "Story 1"
        return [{}, *out] if strip and where == "listed" and story1 else out

    monkeypatch.setattr(issues, "issue", stripped)
    monkeypatch.setattr(issues, "blocked_by", unlisted)
    w.run_actions()
    kept = store.get(sid)
    assert kept.state == "filing"
    assert "(without an id)" in kept.filing["items"]["1"]["error"]
    assert _row(w, f"authoring:{sid}:1:link")["state"] == "pending"
    strip.clear()
    _due(w)
    w.run_actions()
    assert store.get(sid).state == "filed"
    story1, story3 = _issue(fake, sid, 1), _issue(fake, sid, 3)
    deps = fake.dependencies[("acme/app", story1["number"])]
    assert {d["id"] for d in deps} == {story3["id"], 900_100}


@requires_db
@pytest.mark.parametrize("answer", ["created", "listed"])
@pytest.mark.parametrize("field", ["number", "node_id"])
def test_an_issue_answer_without_number_or_node_id_records_the_error(
    chat, monkeypatch, answer, field
):
    """US13 scenario 1 / FR-006: an issue answer (the create's, or the
    listed one reconciliation finds) without its number or node id records
    the item's last error and retries; the marker then finds the issue, so
    it is created once."""
    w, svc, store, _, _ = chat
    session = _confirm(chat)
    sid = session.id
    strip = [field]
    if answer == "created":
        create = issues.create_issue

        def stripped(client, token, repo, **kw):
            out = create(client, token, repo, **kw)
            return {k: v for k, v in out.items() if k not in strip}

        monkeypatch.setattr(issues, "create_issue", stripped)
    else:
        _landed(w, sid)
        client = type(svc.github)
        listed = client.paginate_list

        def stripped(self, path, **kw):
            items = listed(self, path, **kw)
            if path == "/repos/acme/control/issues" and strip:
                items = [{k: v for k, v in i.items() if k not in strip} for i in items]
            return items

        monkeypatch.setattr(client, "paginate_list", stripped)
    index = "0" if answer == "created" else "2"
    w.run_actions()
    kept = store.get(sid)
    assert kept.state == "filing"
    assert f"(without a {field})" in kept.filing["items"][index]["error"]
    row = _row(w, f"authoring:{sid}:{index}:issue")
    assert row["state"] == "pending" and "issue" not in row["result"]
    strip.clear()
    _due(w)
    w.run_actions()
    done = store.get(sid)
    assert done.state == "filed"
    assert set(done.filing["items"][index]) == {"issue", "assignees"}
    titles = [x["body"]["title"] for x in w.writes("create_issue")]
    assert len(titles) == len(set(titles))  # every issue created at most once
    assert ("Story 2" in titles) == (answer == "created")  # listed: found, kept


@requires_db
@pytest.mark.parametrize("field", ["body", "user"])
def test_a_listed_issue_without_body_or_creator_creates_nothing(
    chat, monkeypatch, field
):
    """FR-026: an issue listed without its body or creator may be the one a
    crash lost: the step records the item's error and retries, never
    creating it again."""
    w, svc, store, _, _ = chat
    session = _confirm(chat)
    sid = session.id
    _landed(w, sid)
    client = type(svc.github)
    listed = client.paginate_list
    strip = [field]

    def stripped(self, path, **kw):
        items = listed(self, path, **kw)
        if path == "/repos/acme/control/issues" and strip:
            items = [{k: v for k, v in i.items() if k not in strip} for i in items]
        return items

    monkeypatch.setattr(client, "paginate_list", stripped)
    w.run_actions()
    kept = store.get(sid)
    assert "without body or user" in kept.filing["items"]["2"]["error"]
    assert _row(w, f"authoring:{sid}:2:issue")["state"] == "pending"
    assert "Story 2" not in [x["body"]["title"] for x in w.writes("create_issue")]
    strip.clear()
    _due(w)
    w.run_actions()
    done = store.get(sid)
    assert done.state == "filed"
    assert done.filing["items"]["2"] == {
        "issue": "acme/control#77",
        "assignees": ["alice"],
    }
    assert "Story 2" not in [x["body"]["title"] for x in w.writes("create_issue")]


@requires_db
def test_a_priority_field_without_the_option_is_an_error_and_retried(chat):
    """FR-023: a board whose Priority field lacks the item's option records
    the item's error and retries; the card is finished once it has it."""
    w, _, store, _, _ = chat
    fake = w.api.fake
    fake.board_fields["priority"] = ["P0", "P2", "P3"]
    session = _confirm(chat)
    w.run_actions()
    kept = store.get(session.id)
    assert kept.state == "filing"
    error = kept.filing["items"]["0"]["error"]
    assert "is not on the board yet" in error and "no option P1" in error
    epic = _row(w, f"authoring:{session.id}:0:issue")
    assert epic["state"] == "pending" and epic["result"]["issue"]
    fake.board_fields["priority"].insert(1, "P1")
    _due(w)
    w.run_actions()
    number = _issue(fake, session.id, 0)["number"]
    card = fake.card("acme", 1, "acme/app", number)
    assert (card["status"], card.get("priority")) == ("Todo", "P1")
    assert store.get(session.id).state == "filed"


@requires_db
def test_a_refused_branch_delete_is_retried_never_done(chat):
    """FR-028: a delete that left the branch is retried; the step is not
    done while the branch remains."""
    w, svc, store, _, account = chat
    fake = w.api.fake
    fake.refuse_ref_update = True
    session = _proposed(chat)
    branch = f"authoring/{session.id}"
    fake.branch_heads[("acme/control", branch)] = SHA
    authoring_filing.discard(svc, store, session, account)
    w.run_actions()
    row = next(a for a in w.actions() if a["kind"] == "authoring_branch_delete")
    assert row["state"] == "pending" and "not deleted" in row["last_error"]
    assert fake.branch_heads[("acme/control", branch)] == SHA
    fake.refuse_ref_update = False
    _due(w)
    w.run_actions()
    assert ("acme/control", branch) not in fake.branch_heads
    assert _row(w, row["dedup_key"])["result"]["note"] == "deleted"


@requires_db
def test_a_push_during_the_delete_keeps_the_branch(chat):
    """A push between the head read and the delete is never lost: the
    delete is a compare-and-delete at the head read (merge and discard)."""
    w, svc, store, _, account = chat
    fake = w.api.fake
    newer = "f" * 40
    session = _confirm(chat)
    branch = ("acme/control", f"authoring/{session.id}")
    fake.push_before_ref_update[branch] = newer
    w.run_actions()
    assert fake.branch_heads[branch] == newer
    merge = store.get(session.id).filing["merge"]
    assert merge["note"] == "branch kept: it has a newer push"
    again = _proposed(chat)
    branch = ("acme/control", f"authoring/{again.id}")
    fake.branch_heads[branch] = SHA
    fake.push_before_ref_update[branch] = newer
    authoring_filing.discard(svc, store, again, account)
    w.run_actions()
    assert fake.branch_heads[branch] == newer
    assert not [x for x in w.writes("delete_ref") if x["body"]["branch"] == branch[1]]


@requires_db
@pytest.mark.parametrize("fail", ["create", "board"])
def test_an_error_is_recorded_under_a_held_claim(chat, monkeypatch, fail):
    """Constitution III: the claim check and the item's error commit in one
    transaction holding the row, so a reclaim between them waits for the
    record and a stale attempt never overwrites a newer result."""
    w, _, store, _, _ = chat
    fake = w.api.fake
    if fail == "create":
        fake.issue_create_errors["Epic: chat"] = 403
    else:
        fake.fail_board_writes.add("add")
    session = _confirm(chat)
    hold = store_actions.hold_claim
    raced: list[str] = []

    def held(conn, a):
        ok = hold(conn, a)
        with w.api.db._pool.connection() as other:
            try:
                with other.transaction():
                    other.execute("SET LOCAL lock_timeout = '100ms'")
                    other.execute(
                        "UPDATE plane_actions SET attempts = attempts + 1 "
                        "WHERE id = %s",
                        (a.id,),
                    )
                raced.append("reclaimed")
            except psycopg.errors.LockNotAvailable:
                raced.append("blocked")
        return ok

    monkeypatch.setattr(store_actions, "hold_claim", held)
    w.run_actions()
    assert raced and set(raced) == {"blocked"}
    error = store.get(session.id).filing["items"]["0"]["error"]
    assert ("403" if fail == "create" else "is not on the board yet") in error
    epic = _row(w, f"authoring:{session.id}:0:issue")
    assert epic["state"] == "pending" and epic["attempts"] == 1


@requires_db
def test_an_existing_card_in_another_status_is_moved_to_todo(chat):
    """FR-023: a card the reconciled issue already has, in another Status,
    is moved to `Todo`; only a `Todo` card counts as placed."""
    w, _, store, _, _ = chat
    fake = w.api.fake
    session = _confirm(chat)
    _landed(w, session.id)
    fake.add_card("acme", 1, "acme/control", 77, status="Backlog")
    w.run_actions()
    card = fake.card("acme", 1, "acme/control", 77)
    assert (card["status"], card.get("priority")) == ("Todo", "P1")
    assert store.get(session.id).state == "filed"


class _Answer:
    def __init__(self, body):
        self.body = body

    def json(self):
        return self.body


class _Client:
    def __init__(self, status, body=None):
        self.status, self.body = status, body

    def request(self, method, path, *, what, ok, **_kwargs):
        if self.status not in ok:
            raise GitHubError(self.status, what)
        return _Answer(self.body)


@pytest.mark.parametrize(
    "body",
    [
        {},
        {"object": None},
        {"object": {}},
        {"object": {"sha": ""}},
        {"object": {"sha": 7}},
        [],
    ],
)
def test_an_unreadable_branch_head_is_an_error_not_absence(body):
    """Constitution III: only a 404 is a missing branch; a 200 without a
    head commit raises, so merge and discard never skip an existing one."""
    with pytest.raises(GitHubError, match="no sha"):
        refs.branch_sha(_Client(200, body), "t", "acme/control", "authoring/x")
    assert refs.branch_sha(_Client(404), "t", "acme/control", "x") is None
    answer = _Client(200, {"object": {"sha": SHA}})
    assert refs.branch_sha(answer, "t", "acme/control", "x") == SHA
