"""US3: parked work gets one deduplicated, linked Autop-blocker issue."""

from __future__ import annotations

import contextlib
import dataclasses
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest

from atc import actions, autop_blocker_task
from atc.flows import autop_blocker
from atc.store import JobStore, counters
from atc.store import actions as action_store
from tests import factories as f
from tests.conftest import requires_db
from tests.test_autop_blocker import _close, _fetch
from tests.world import ACME, APP, CONTROL, SHA, World, run

pytestmark = requires_db

BLOCKER = {
    "guard": "codex-git",
    "operation": "push origin main",
    "message": "autop: refused ghp_abcdefghijklmnopqrstuvwxyz @maintainer <!-- bad "
    + "é" * 10_000,
    "count": 1,
    "gate": ".venv/bin/pytest -v @team " + "é" * 10_000,
}


def _issue(api, number: int) -> None:
    api.fake.issues[("acme/app", number)] = {
        "id": 80_000 + number,
        "number": number,
        "node_id": f"I_{number}",
        "title": f"Issue {number}",
        "body": "",
        "state": "open",
        "labels": [{"name": "autop"}],
        "user": {"login": "alice"},
    }


def _pull(api, number: int) -> None:
    api.fake.pulls[("acme/app", number)] = {
        "id": 90_000 + number,
        "number": number,
        "node_id": f"PR_{number}",
        "title": f"PR {number}",
        "body": "",
        "state": "open",
        "draft": False,
        "labels": [{"name": "autop"}],
        "user": {"login": "alice"},
        "head": {"sha": SHA, "ref": "feat/x"},
        "base": {"ref": "main"},
    }


def _park(
    world: World,
    kind: str,
    number: int,
    blocker=BLOCKER,
    *,
    project: str | None = None,
):
    packet = {"repo": "acme/app", "route": {"full": {"max_turns": 10}}}
    if kind == "implement":
        packet["issue"] = {"number": number, "body": ""}
    else:
        packet |= {"pr": {"number": number, "head_sha": SHA}, "head_sha": SHA}
    record = dataclasses.replace(
        f.job(project or world.project, repo_id=APP["id"]),
        kind=kind,
        target=f"acme/app#{number}",
        packet=packet,
        runtime="claude",
    )
    record = JobStore(world.api.db, world.workspace_id).create_job(record)
    claimed = world.runner.claim().json()["job"]
    assert claimed and claimed["job_id"] == record.id
    response = world.report(
        claimed, {"run": run(False, autop_blockers=[blocker])}, "fail"
    )
    assert response.json()["job_state"] == "failed"
    return record


@contextlib.contextmanager
def _outbox_held():
    """Leave planned filing actions in the outbox: a claim and a terminal
    report otherwise run it right after their response (D44)."""
    with pytest.MonkeyPatch.context() as held:
        held.setattr(actions, "run_due", lambda *_a, **_k: 0)
        yield


def _second_project(world: World) -> str:
    response = world.who.post(
        world.who.ws("/projects"),
        json={
            "name": "Second",
            "slug": "second",
            "org_id": ACME["id"],
            "board_number": 1,
            "control_repo_id": CONTROL["id"],
            "repo_ids": [APP["id"]],
            "config": {},
        },
    )
    assert response.status_code == 201, response.text
    return response.json()["id"]


def test_first_park_files_and_links_then_second_park_comments(api):
    world = World(api)
    _issue(api, 12)
    _issue(api, 13)
    first = _park(world, "implement", 12)
    world.run_actions()
    second = _park(world, "implement", 13)
    world.run_actions()

    (created,) = world.writes("create_issue")
    blocker = api.fake.issues[("acme/app", created["number"])]
    assert blocker["title"] == "Autop blocker: codex-git refused push origin main"
    assert {label["name"] for label in blocker["labels"]} == {
        "bug",
        "autop-blocker",
    }
    body = blocker["body"]
    assert autop_blocker_task.marker(autop_blocker.fingerprint(BLOCKER)) in body
    assert f"/jobs/{first.id}" in body and "acme/app/issues/12" in body
    assert "[redacted]" in body and "ghp_" not in body
    assert "@maintainer" not in body and "@team" not in body
    assert "<!-- bad" not in body and len(body.encode()) <= 4_096
    assert api.fake.dependencies[("acme/app", 12)] == [{"id": blocker["id"]}]
    assert api.fake.dependencies[("acme/app", 13)] == [{"id": blocker["id"]}]
    with api.db.transaction() as conn:
        waiters = counters.evidence(
            conn,
            world.workspace_id,
            world.project,
            autop_blocker.reverse_key("acme/app", autop_blocker.fingerprint(BLOCKER)),
        )
    target_keys = [
        autop_blocker.key("acme/app", number, "implement") for number in (12, 13)
    ]
    assert waiters == {
        "targets": target_keys,
        "issues": dict.fromkeys(target_keys, blocker["number"]),
    }
    (repeat,) = api.fake.comments[("acme/app", blocker["number"])]
    assert f"/jobs/{second.id}" in repeat["body"] and "acme/app#13" in repeat["body"]
    for number in (12, 13):
        (comment,) = api.fake.comments[("acme/app", number)]
        assert "<!-- autop -->" in comment["body"]
        assert f"acme/app#{blocker['number']}" in comment["body"]


def test_pr_target_gets_a_comment_without_native_dependency(api):
    world = World(api)
    _pull(api, 20)
    _park(world, "ci_fix", 20)
    world.run_actions()
    (created,) = world.writes("create_issue")
    assert ("acme/app", 20) not in api.fake.dependencies
    (comment,) = api.fake.comments[("acme/app", 20)]
    assert f"acme/app#{created['number']}" in comment["body"]


def test_github_outage_retries_and_keeps_the_park_record(api):
    world = World(api)
    _issue(api, 30)
    title = "Autop blocker: codex-git refused push origin main"
    api.fake.issue_create_errors[title] = 503
    record = _park(world, "implement", 30)
    world.run_actions()

    (action,) = [
        item
        for item in world.actions(record.id)
        if item["kind"] == autop_blocker_task.ACTION
    ]
    assert action["state"] == "pending" and world.writes("create_issue") == []
    with api.db.transaction() as conn:
        saved = counters.evidence(
            conn,
            world.workspace_id,
            world.project,
            autop_blocker.key("acme/app", 30, "implement"),
        )
    assert saved["fingerprints"] == [autop_blocker.fingerprint(BLOCKER)]

    del api.fake.issue_create_errors[title]
    api.db.execute(
        "UPDATE plane_actions SET not_before = CURRENT_TIMESTAMP WHERE id = %s",
        (action["id"],),
    )
    world.run_actions()
    assert len(world.writes("create_issue")) == 1


def test_concurrent_filings_from_projects_sharing_a_repo_create_one_issue(
    api, monkeypatch
):
    world = World(api)
    second_project = _second_project(world)
    _issue(api, 40)
    _issue(api, 41)
    with _outbox_held():
        _park(world, "implement", 40)
        _park(world, "implement", 41, project=second_project)
    claimed = action_store.claim_due(api.db, limit=2)
    assert len(claimed) == 2
    assert {item.kind for item in claimed} == {autop_blocker_task.ACTION}

    svc = api.app.state.services
    real_list = svc.github.paginate_list
    listed_first = threading.Event()
    listed_second = threading.Event()
    release = threading.Event()
    call_lock = threading.Lock()
    calls = 0

    def overlap_lists(*args, **kwargs):
        nonlocal calls
        result = real_list(*args, **kwargs)
        with call_lock:
            calls += 1
            position = calls
        if position == 1:
            listed_first.set()
            assert release.wait(10)
        elif position == 2:
            listed_second.set()
            assert release.wait(10)
        return result

    monkeypatch.setattr(svc.github, "paginate_list", overlap_lists)
    with ThreadPoolExecutor(2) as pool:
        first = pool.submit(actions.execute, svc, claimed[0])
        assert listed_first.wait(10)
        second = pool.submit(actions.execute, svc, claimed[1])
        listed_second.wait(1)
        release.set()
        assert {first.result(timeout=10), second.result(timeout=10)} == {"done"}

    assert len(world.writes("create_issue")) == 1


def test_expired_action_claim_cannot_mutate_github(api):
    world = World(api)
    _issue(api, 50)
    with _outbox_held():
        record = _park(world, "implement", 50)
    (claimed,) = action_store.claim_due(api.db)
    api.db.execute(
        "UPDATE plane_actions SET not_before = CURRENT_TIMESTAMP - INTERVAL '1 second' "
        "WHERE id = %s",
        (claimed.id,),
    )
    writes = list(world.writes())

    assert actions.execute(api.app.state.services, claimed) == "pending"
    assert world.writes() == writes
    (saved,) = world.actions(record.id)
    assert saved["state"] == "pending"
    assert "claim lapsed before a write" in saved["last_error"]


def test_foreign_target_cannot_mutate_github(api):
    world = World(api)
    _issue(api, 60)
    with _outbox_held():
        record = _park(world, "implement", 60)
    api.db.execute(
        "UPDATE plane_actions SET payload = "
        "jsonb_set(payload, '{target,repo}', '\"evil/app\"'::jsonb) "
        "WHERE job_id = %s AND kind = %s",
        (record.id, autop_blocker_task.ACTION),
    )
    writes = list(world.writes())

    world.run_actions()

    assert world.writes() == writes
    (saved,) = world.actions(record.id)
    assert (saved["state"], saved["last_error"]) == (
        "skipped",
        "invalid Autop-blocker filing scope",
    )


def test_closing_the_filed_blocker_resumes_the_parked_work_once(api):
    """SC-002 with nothing held back: the report's own outbox run files and
    binds the blocker, and its close builds the job through `followups`."""
    world = World(api)
    _issue(api, 70)
    parked = _park(world, "implement", 70)
    (created,) = world.writes("create_issue")
    blocker = api.fake.issues[("acme/app", created["number"])]
    blocker["state"] = "closed"
    value = autop_blocker.fingerprint(BLOCKER)

    for delivery in ("filed-close", "filed-close-again"):
        _close(
            api,
            value,
            issue=blocker["number"],
            body=blocker["body"],
            delivery=delivery,
        )

    rows = _fetch(api, "SELECT id, kind, state, target FROM jobs ORDER BY created_at")
    assert (str(rows[0]["id"]), rows[0]["state"]) == (parked.id, "failed")
    assert [(row["kind"], row["state"], row["target"]) for row in rows[1:]] == [
        ("implement", "queued", "acme/app#70")
    ]
    assert (
        _fetch(api, "SELECT 1 FROM retry_state WHERE state_key LIKE 'autopblocker-%%'")
        == []
    )
