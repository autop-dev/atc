"""Control spec 060 US2: finalize findings become blocking bug sub-issues."""

from __future__ import annotations

import re
from copy import deepcopy
from types import SimpleNamespace

import pytest

from atc import actions
from atc import epic_finding_task as task
from atc.flows import epic_findings
from atc.store import actions as outbox
from atc.store import counters
from tests.conftest import requires_db
from tests.world import APP, CONTROL, World

WEB = {"id": 8803, "full_name": "acme/web", "private": True, "node_id": "R_web"}
EPIC = ("acme/app", 40)
EPIC_ID = 940
FP = "0123456789abcdef"


@pytest.fixture
def world(api):
    world = World(api, extra_repos=(WEB,))
    api.fake.issues[EPIC] = {
        "id": EPIC_ID,
        "number": 40,
        "node_id": "I_40",
        "title": "Epic: auth",
        "body": "Epic body\n\nIntegration branch: epic/2034-auth",
        "state": "open",
        "labels": [{"name": "epic"}, {"name": "P2"}],
        "user": {"login": "alice"},
    }
    return world


def _payload(**over):
    return {
        "fingerprint": FP,
        "repo": "acme/web",
        "key": "broken-auth",
        "title": "Fallback uses the wrong operation id",
        "problem": "The fallback request fails.",
        "evidence": "POST /bookings falls back and returns 404.",
        "repairs": "auth resume",
        "epic": "acme/app#40",
        "epic_repo_id": APP["id"],
        "epic_number": 40,
        "integration_branch": "epic/2034-auth",
        "finalize_repo": "acme/app",
        "round": 1,
        "job": "job-1",
    } | over


def _plan(world, **over) -> dict:
    payload = _payload(**over)
    key = f"epic-finding:{world.project}:{payload['fingerprint']}"
    with world.api.db.transaction() as conn:
        counters.set_evidence(
            conn,
            world.workspace_id,
            world.project,
            epic_findings.record_key(payload["epic"]),
            {
                "findings": {
                    payload["fingerprint"]: {
                        "repo": payload["repo"],
                        "title": payload["title"],
                        "round": 1,
                        "issue": None,
                    }
                }
            },
        )
        outbox.plan(
            conn,
            world.workspace_id,
            world.project,
            key,
            [
                outbox.Planned(
                    kind=task.ACTION,
                    dedup=key,
                    repo_id=WEB["id"],
                    payload=payload,
                )
            ],
        )
    return next(row for row in world.actions() if row["dedup_key"] == key)


def _row(world, action_id: int) -> dict:
    return next(row for row in world.actions() if row["id"] == action_id)


def _due(world) -> None:
    with world.api.db.transaction() as conn:
        conn.execute(
            "UPDATE plane_actions SET not_before = CURRENT_TIMESTAMP "
            "WHERE state IN ('pending', 'failed')"
        )


def _bugs(world) -> list[dict]:
    return [
        issue
        for (repo, _), issue in world.api.fake.issues.items()
        if repo == "acme/web"
    ]


def _sub(issue: dict) -> dict:
    return {
        **issue,
        "repository_url": "https://api.github.test/repos/acme/web",
    }


@requires_db
def test_a_finding_is_filed_as_a_bug_sub_issue_blocking_the_epic(world):
    world.api.fake.enforce_repository_scope = True
    row = _plan(world)
    world.run_actions()
    assert _row(world, row["id"])["state"] == "done"
    (bug,) = _bugs(world)
    assert {label["name"] for label in bug["labels"]} == {"autop", "bug", "P2"}
    assert task.marker(FP) in bug["body"]
    assert "## Problem" in bug["body"] and "## Evidence" in bug["body"]
    assert "## Acceptance criteria" in bug["body"]
    assert "Integration branch: epic/2034-auth" in bug["body"]
    assert f"Finding: {FP}" in bug["body"] and "Spec:" not in bug["body"]
    assert world.api.fake.subs[EPIC] == [{"id": bug["id"]}]
    assert world.api.fake.dependencies[EPIC] == [{"id": bug["id"]}]
    assert world.api.fake.issues[EPIC]["body"].endswith(
        f"Blocked-by: acme/web#{bug['number']}\n"
    )
    card = world.api.fake.card("acme", 1, "acme/web", bug["number"])
    assert (card["status"], card["priority"]) == ("Todo", "P2")
    with world.api.db.transaction() as conn:
        record = counters.evidence(
            conn,
            world.workspace_id,
            world.project,
            epic_findings.record_key("acme/app#40"),
        )
    assert record["findings"][FP]["issue"] == bug["number"]


@requires_db
def test_a_control_repository_epic_gets_its_bug_filed_and_linked(world):
    world.api.fake.enforce_repository_scope = True
    control_epic = ("acme/control", 40)
    world.api.fake.issues[control_epic] = {
        **world.api.fake.issues[EPIC],
        "id": 941,
        "node_id": "I_control_40",
    }
    row = _plan(
        world,
        epic="acme/control#40",
        epic_repo_id=CONTROL["id"],
    )
    world.run_actions()
    assert _row(world, row["id"])["state"] == "done"
    (bug,) = _bugs(world)
    assert {label["name"] for label in bug["labels"]} == {"autop", "bug", "P2"}
    assert world.api.fake.subs[control_epic] == [{"id": bug["id"]}]
    assert world.api.fake.dependencies[control_epic] == [{"id": bug["id"]}]
    with world.api.db.transaction() as conn:
        record = counters.evidence(
            conn,
            world.workspace_id,
            world.project,
            epic_findings.record_key("acme/control#40"),
        )
    assert record["findings"][FP]["issue"] == bug["number"]


@requires_db
def test_an_epic_repository_outside_the_project_is_still_refused(world):
    with world.api.db.transaction() as conn:
        conn.execute(
            "INSERT INTO github_accounts (id, login, type) "
            "VALUES (999, 'outside', 'Organization')"
        )
        conn.execute(
            "INSERT INTO github_repos (id, account_id, full_name) "
            "VALUES (999999, 999, 'outside/repo')"
        )
    row = _plan(world, epic="outside/repo#40", epic_repo_id=999_999)
    world.run_actions()
    assert _row(world, row["id"])["state"] == "failed"
    assert world.writes() == []
    assert [a for a in world.actions() if a["kind"] == "escalate"] == []


@requires_db
def test_a_refused_filing_fails_with_one_epic_escalation(world):
    row = _plan(world)
    with world.api.db.transaction() as conn:
        counters.bump(
            conn,
            world.workspace_id,
            world.project,
            epic_findings.rounds_key("acme/app#40"),
        )
    world.api.db.execute(
        "UPDATE projects SET status = 'paused', paused_reason = 'operator' "
        "WHERE workspace_id = %s AND id = %s",
        (world.workspace_id, world.project),
    )
    world.run_actions()
    failed = _row(world, row["id"])
    assert (
        failed["state"] == "failed" and failed["last_error"] == "the project is paused"
    )
    (escalation,) = [a for a in world.actions() if a["kind"] == "escalate"]
    reason = escalation["payload"]["reason"]
    assert "`acme/web`" in reason and _payload()["title"] in reason
    assert "was not filed" in reason and _payload()["evidence"] not in reason
    assert world.counter(epic_findings.rounds_key("acme/app#40")) == 1


@requires_db
def test_an_exhausted_filing_escalates_a_control_repository_epic(world):
    control_epic = ("acme/control", 40)
    world.api.fake.issues[control_epic] = {
        **world.api.fake.issues[EPIC],
        "id": 941,
        "node_id": "I_control_40",
    }
    row = _plan(
        world,
        epic="acme/control#40",
        epic_repo_id=CONTROL["id"],
    )
    world.api.fake.fail_board_writes.add("priority")
    world.api.db.execute(
        "UPDATE plane_actions SET attempts = %s WHERE id = %s",
        (outbox.MAX_ATTEMPTS - 1, row["id"]),
    )
    world.run_actions()
    assert _row(world, row["id"])["state"] == "failed"
    (escalation,) = [a for a in world.actions() if a["kind"] == "escalate"]
    assert escalation["repo_id"] == CONTROL["id"]


@requires_db
def test_the_not_filed_text_names_repo_and_title_without_evidence(world):
    _plan(world)
    world.api.db.execute(
        "UPDATE projects SET status = 'paused', paused_reason = 'operator' "
        "WHERE workspace_id = %s AND id = %s",
        (world.workspace_id, world.project),
    )
    world.run_actions()
    (escalation,) = [a for a in world.actions() if a["kind"] == "escalate"]
    reason = escalation["payload"]["reason"]
    assert "acme/web" in reason and _payload()["title"] in reason
    assert "not filed" in reason and _payload()["evidence"] not in reason


@requires_db
@pytest.mark.parametrize("by_title", [False, True])
def test_an_open_issue_with_the_marker_or_title_is_reused(world, by_title):
    bug = {
        "id": 977,
        "number": 77,
        "node_id": "I_77",
        "title": "  FALLBACK uses the wrong operation id  "
        if by_title
        else "Earlier title",
        "body": "old body" if by_title else task.marker(FP),
        "state": "open",
        "labels": [{"name": "bug"}],
        "user": {"login": "alice"},
    }
    world.api.fake.issues[("acme/web", 77)] = bug
    world.api.fake.subs[EPIC] = [_sub(bug)]
    row = _plan(world)
    world.run_actions()
    assert _row(world, row["id"])["result"]["issue"] == 77
    assert world.writes("create_issue") == []
    assert world.api.fake.dependencies[EPIC] == [{"id": 977}]


@requires_db
def test_a_closed_predecessor_gets_a_new_issue_naming_it(world):
    old = {
        "id": 976,
        "number": 76,
        "node_id": "I_76",
        "title": "Old defect",
        "body": task.marker(FP),
        "state": "closed",
        "labels": [{"name": "bug"}],
        "user": {"login": "alice"},
    }
    world.api.fake.issues[("acme/web", 76)] = old
    world.api.fake.subs[EPIC] = [_sub(old)]
    _plan(world)
    world.run_actions()
    created = next(issue for issue in _bugs(world) if issue["number"] != 76)
    assert "Predecessor: acme/web#76" in created["body"]
    assert old["state"] == "closed"


@requires_db
def test_the_epic_body_gains_the_blocked_by_line_once_and_retries_a_clobbered_write(
    world, monkeypatch
):
    real = task.issues.edit_body
    calls = 0

    def clobber(client, token, repo, number, body):
        nonlocal calls
        calls += 1
        if calls == 1:
            world.api.fake.edit_issue_body(*EPIC, "A person's concurrent edit", "alice")
        real(client, token, repo, number, body)

    monkeypatch.setattr(task.issues, "edit_body", clobber)
    _plan(world)
    world.run_actions()
    body = world.api.fake.issues[EPIC]["body"]
    assert calls == 2 and "A person's concurrent edit" in body
    assert len(re.findall(r"^Blocked-by: acme/web#", body, re.MULTILINE)) == 1


@pytest.mark.parametrize(
    ("landed", "later_edit"), [(False, False), (True, False), (False, True)]
)
def test_a_failed_restoration_preserves_the_human_body_across_retries(
    fake, monkeypatch, landed, later_edit
):
    original = "Epic body\n\nIntegration branch: epic/2034-auth"
    human = original + "\n\nA person's concurrent edit"
    line = "Blocked-by: acme/web#77"
    restored = human + f"\n\n{line}\n"
    fake.issues[EPIC] = {"body": original}
    saved = {}
    calls = 0
    ctx = SimpleNamespace(
        repo="acme/web",
        token_for_repo=lambda repo: "unused",
        svc=SimpleNamespace(github=fake, database=lambda: None),
    )

    def save(db, action, result, *, drop=()):
        saved.update(deepcopy(result))
        for key in drop:
            saved.pop(key, None)
        return True

    def edit(client, token, repo, number, body):
        nonlocal calls
        calls += 1
        if calls == 1:
            fake.edit_issue_body(repo, number, human, "alice")
        if calls == 2:
            if landed:
                fake.edit_issue_body(repo, number, body, "autop-atc[bot]")
            raise task.GitHubUnavailable(503, "restoration PATCH interrupted")
        fake.edit_issue_body(repo, number, body, "autop-atc[bot]")

    monkeypatch.setattr(task.store, "save_progress", save)
    monkeypatch.setattr(task.store, "claim_current", lambda *args, **kwargs: True)
    monkeypatch.setattr(task.issues, "issue", lambda *args: dict(fake.issues[EPIC]))
    monkeypatch.setattr(
        task.issues, "body_edits", lambda *args: (deepcopy(fake.body_edits[EPIC]), True)
    )
    monkeypatch.setattr(task.issues, "edit_body", edit)

    def retry():
        # Each outbox claim reloads durable progress, with no prior local state.
        action = SimpleNamespace(
            payload={"epic_number": EPIC[1]}, result=deepcopy(saved)
        )
        task._blocked_line(ctx, action, EPIC[0], 77)

    with pytest.raises(task.GitHubUnavailable, match="restoration PATCH interrupted"):
        retry()
    assert calls == 2
    assert saved[task.BODY_WRITE]["restore"] == restored
    assert fake.issues[EPIC]["body"] == (
        restored if landed else original + f"\n\n{line}\n"
    )

    if later_edit:
        newer = fake.issues[EPIC]["body"] + "\nA later human edit"
        fake.edit_issue_body(*EPIC, newer, "alice")
        for _ in range(2):
            with pytest.raises(
                task.GitHubError, match="body changed before restoration"
            ):
                retry()
            assert fake.issues[EPIC]["body"] == newer and calls == 2
            assert saved[task.BODY_WRITE]["restore"] == restored
    else:
        retry()
        assert fake.issues[EPIC]["body"] == restored
        assert fake.issues[EPIC]["body"].count(line) == 1
        assert task.BODY_WRITE not in saved
        assert calls == (2 if landed else 3)
        retry()
        assert calls == (2 if landed else 3)


@requires_db
def test_an_existing_epic_hold_causes_no_body_write(world):
    bug = {
        "id": 977,
        "number": 77,
        "node_id": "I_77",
        "title": "Earlier title",
        "body": task.marker(FP),
        "state": "open",
        "labels": [{"name": "autop"}, {"name": "bug"}, {"name": "P2"}],
        "user": {"login": "alice"},
    }
    world.api.fake.issues[("acme/web", 77)] = bug
    world.api.fake.subs[EPIC] = [_sub(bug)]
    world.api.fake.issues[EPIC]["body"] += "\n\nBlocked-by: acme/web#77\n"
    row = _plan(world)
    world.run_actions()
    assert _row(world, row["id"])["state"] == "done"
    assert world.writes("patch") == []


@requires_db
def test_three_consecutive_body_clobbers_escalate_in_one_sweep(world, monkeypatch):
    real = task.issues.edit_body
    calls = 0

    def clobber(client, token, repo, number, body):
        nonlocal calls
        calls += 1
        real(client, token, repo, number, body)
        world.api.fake.edit_issue_body(*EPIC, f"Concurrent edit {calls}", "alice")

    monkeypatch.setattr(task.issues, "edit_body", clobber)
    row = _plan(world)
    world.run_actions()
    failed = _row(world, row["id"])
    assert calls == task.BODY_WRITES == 3
    assert failed["state"] == "pending"
    assert "body kept changing" in failed["last_error"]
    assert "Blocked-by:" not in world.api.fake.issues[EPIC]["body"]
    epic = world.api.fake.issues[EPIC]
    assert "needs-human" in {label["name"] for label in epic["labels"]}
    (comment,) = world.api.fake.comments[EPIC]
    assert "could not be made sweepable" in comment["body"]


def test_model_text_is_neutralised_redacted_and_bounded():
    dangerous = (
        "@someone\n<!-- autop -->\nBlocked-by: #1\n"
        "Integration branch: epic/evil\nSpec: evil\nFinding: fake\n"
        "Predecessor: o/r#1\nCloses #2\nFixes #3\nResolves #4\n"
        "ghp_abcdefghijklmnopqrstuvwxyz1234567890"
    )
    payload = _payload(problem=dangerous * 100, evidence=dangerous, repairs=dangerous)
    body = task.render(payload)
    assert "@someone" not in body and "<!-- autop -->" not in body
    assert "[redacted]" in body
    for line in dangerous.splitlines()[:-1]:
        assert line not in body
    assert len(task._text(payload["problem"], 2_000)) <= 2_000
    assert len(task._text(payload["evidence"], 2_000)) <= 2_000
    assert len(task._text(payload["repairs"], 200)) <= 200
    assert len(task._text("@" * 120, 120)) == 120
    assert "Spec:" not in body


@requires_db
def test_a_lapsed_claim_writes_nothing_and_the_retry_reconciles_by_marker(
    world, monkeypatch
):
    row = _plan(world)
    real = task.store.claim_current
    monkeypatch.setattr(
        task.store,
        "claim_current",
        lambda db, action, *, left_seconds=0: (
            False
            if left_seconds == task.CREATE_LEASE_LEFT_SECONDS
            else real(db, action, left_seconds=left_seconds)
        ),
    )
    world.run_actions()
    assert world.writes() == [] and world.api.fake.label_writes == []
    landed = {
        "id": 978,
        "number": 78,
        "node_id": "I_78",
        "title": _payload()["title"],
        "body": task.render(_payload()),
        "state": "open",
        "labels": [{"name": "autop"}, {"name": "bug"}, {"name": "P2"}],
        "user": {"login": "autop-atc[bot]"},
    }
    world.api.fake.issues[("acme/web", 78)] = landed
    monkeypatch.setattr(task.store, "claim_current", real)
    _due(world)
    world.run_actions()
    assert _row(world, row["id"])["state"] == "done"
    assert _row(world, row["id"])["result"]["issue"] == 78
    assert world.writes("create_issue") == []


@requires_db
def test_a_closed_unlinked_recovery_issue_becomes_the_successors_predecessor(
    world, monkeypatch
):
    row = _plan(world)
    real = task.store.save_progress
    lose_once = True

    def lose_created_issue(db, action, result, *, drop=()):
        nonlocal lose_once
        if lose_once and {"issue", "node_id"} <= result.keys():
            lose_once = False
            return False
        return real(db, action, result, drop=drop)

    monkeypatch.setattr(task.store, "save_progress", lose_created_issue)
    world.run_actions()
    first = _row(world, row["id"])
    assert first["state"] == "pending" and first["result"].get("issue") is None
    (predecessor,) = _bugs(world)
    assert world.api.fake.subs.get(EPIC, []) == []
    predecessor["state"] = "closed"

    monkeypatch.setattr(task.store, "save_progress", real)
    _due(world)
    world.run_actions()
    final = _row(world, row["id"])
    successor = world.api.fake.issues[("acme/web", final["result"]["issue"])]
    assert final["state"] == "done" and successor["state"] == "open"
    assert f"Predecessor: acme/web#{predecessor['number']}" in successor["body"]


@requires_db
def test_a_failed_board_step_retries_with_the_saved_issue(world):
    row = _plan(world)
    world.api.fake.fail_board_writes.add("priority")
    world.run_actions()
    first = _row(world, row["id"])
    assert first["state"] == "pending" and first["result"]["issue"]
    assert len(world.writes("create_issue")) == 1
    world.api.fake.fail_board_writes.clear()
    _due(world)
    world.run_actions()
    final = _row(world, row["id"])
    assert final["state"] == "done" and len(world.writes("create_issue")) == 1
    card = world.api.fake.card("acme", 1, "acme/web", final["result"]["issue"])
    assert (card["status"], card["priority"]) == ("Todo", "P2")


@requires_db
@pytest.mark.parametrize("orphan", [False, True])
def test_an_unsweepable_existing_item_is_recreated_with_status_and_priority(
    world, orphan
):
    bug = {
        "id": 977,
        "number": 77,
        "node_id": "I_77",
        "title": "Earlier title",
        "body": task.marker(FP),
        "state": "open",
        "labels": [{"name": "autop"}, {"name": "bug"}, {"name": "P2"}],
        "user": {"login": "autop-atc[bot]"},
    }
    world.api.fake.issues[("acme/web", 77)] = bug
    world.api.fake.subs[EPIC] = [_sub(bug)]
    old = world.api.fake.add_card(
        "acme", 1, "acme/web", 77, status="Todo" if orphan else "", priority="P2"
    )
    if orphan:
        world.api.fake.read_lag["listing"].add(("acme/web", 77))
    row = _plan(world)
    world.run_actions()
    assert _row(world, row["id"])["state"] == "done"
    card = world.api.fake.card("acme", 1, "acme/web", 77)
    assert card["id"] != old["id"]
    assert (card["status"], card["priority"]) == ("Todo", "P2")
    assert [w["op"] for w in world.api.fake.graphql_writes] == [
        "delete",
        "add",
        "set",
        "set",
    ]


@requires_db
@pytest.mark.parametrize("failed_write", ["add", "status"])
def test_a_new_unsweepable_finding_escalates_the_epic_in_one_sweep(world, failed_write):
    row = _plan(world)
    world.api.fake.fail_board_writes.add(failed_write)
    world.run_actions()
    pending = _row(world, row["id"])
    assert pending["state"] == "pending"
    assert pending["attempts"] == 1
    epic = world.api.fake.issues[EPIC]
    assert "needs-human" in {label["name"] for label in epic["labels"]}
    (comment,) = world.api.fake.comments[EPIC]
    assert comment["body"].startswith("<!-- autop -->")
    assert "could not be made sweepable" in comment["body"]


@requires_db
def test_a_saved_issue_closed_before_retry_gets_an_open_successor(world):
    row = _plan(world)
    world.api.fake.fail_board_writes.add("priority")
    world.run_actions()
    old = _bugs(world)[0]
    old["state"] = "closed"
    world.api.fake.subs[EPIC] = [_sub(old)]
    world.api.fake.fail_board_writes.clear()
    _due(world)
    world.run_actions()
    final = _row(world, row["id"])
    assert final["state"] == "done", final["last_error"]
    assert final["result"]["issue"] != old["number"]
    successor = world.api.fake.issues[("acme/web", final["result"]["issue"])]
    assert successor["state"] == "open"
    assert f"Predecessor: acme/web#{old['number']}" in successor["body"]


@requires_db
def test_recovery_with_unreadable_state_fails_without_creating_a_duplicate(world):
    landed = {
        "id": 978,
        "number": 78,
        "node_id": "I_78",
        "title": _payload()["title"],
        "body": task.render(_payload()),
        "labels": [{"name": "autop"}, {"name": "bug"}, {"name": "P2"}],
        "user": {"login": "autop-atc[bot]"},
    }
    world.api.fake.issues[("acme/web", 78)] = landed
    row = _plan(world)
    world.run_actions()
    failed = _row(world, row["id"])
    assert failed["state"] == "pending"
    assert "body, number, or state" in failed["last_error"]
    assert world.writes("create_issue") == []


@requires_db
def test_missing_priority_field_fails_the_attempt(world):
    world.api.fake.board_fields.pop("priority")
    row = _plan(world)
    world.run_actions()
    failed = _row(world, row["id"])
    assert failed["state"] == "pending"
    assert "has no Priority field" in failed["last_error"]


def test_the_action_is_registered_as_retryable_new_work():
    assert actions.HANDLERS[task.ACTION] is task.file
    assert task.ACTION in actions.NEW_WORK and task.ACTION in actions.RETRYABLE
