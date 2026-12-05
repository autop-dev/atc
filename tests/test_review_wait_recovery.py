"""A refused dependency resume keeps the wait until a review can be created."""

from __future__ import annotations

import pytest

from atc.github import pulls
from tests.conftest import requires_db
from tests.test_review_wait import (
    REPO,
    _actions,
    _close_dependency,
    _evidence,
    _jobs,
    _pull,
    _send,
)
from tests.world import SHA, World

pytestmark = requires_db


@pytest.fixture
def world(api):
    # The conventional branch binds issue #7; parent confirmation reads it.
    api.fake.issues[("acme/app", 7)] = {"number": 7, "state": "open", "body": ""}
    api.fake.add_pull("acme/app", 12, sha=SHA, ref="feat/issue-7", body="Waits-on: #81")
    api.fake.add_pull("acme/app", 81, sha="b" * 40, ref="sync/main")
    return World(api)


def test_unstacked_resume_retries_changed_files_failure(world, api, monkeypatch):
    _send(api, "opened", _pull(api))
    dependency = api.fake.pulls[("acme/app", 81)]
    dependency.update(state="closed", merged=True)
    payload = {
        "action": "closed",
        "repository": REPO,
        "sender": {"login": "alice", "type": "User"},
        "pull_request": dependency,
    }
    delivery = "resume-changed-files-unavailable"

    with monkeypatch.context() as patch:
        patch.setattr(pulls, "changed_files", lambda *a, **k: None)
        failed = api.webhook("atc", "pull_request", payload, delivery=delivery)

    assert failed.status_code == 502
    assert _jobs(api) == []
    assert _evidence(api) == {"on": 81}
    assert _evidence(api, "prreview-waiters:acme/app#81") == {"prs": [12]}

    recovered = api.webhook("atc", "pull_request", payload, delivery=delivery)

    assert recovered.status_code == 200
    (job,) = _jobs(api)
    assert job["state"] == "queued"
    assert job["packet"]["files"] == ["app.py"]
    assert _evidence(api) == {}
    assert _evidence(api, "prreview-waiters:acme/app#81") == {}
    assert not [action for action in _actions(api) if action["kind"] == "retarget"]

    replay = api.webhook("atc", "pull_request", payload, delivery=delivery)
    assert replay.status_code == 200
    assert len(_jobs(api)) == 1


def test_stacked_resume_retries_changed_files_failure(world, api, monkeypatch):
    _pull(api)["base"]["ref"] = "sync/main"
    _send(api, "opened", _pull(api))

    with monkeypatch.context() as patch:
        patch.setattr(pulls, "changed_files", lambda *a, **k: None)
        _close_dependency(api, merged=True)
        world.run_actions()

    resume = [
        action for action in _actions(api) if action["kind"] in {"retarget", "enqueue"}
    ]
    assert [(action["kind"], action["state"]) for action in resume] == [
        ("retarget", "done"),
        ("enqueue", "pending"),
    ]
    assert "GET dependency-wait review changed files" in resume[1]["last_error"]
    assert _pull(api)["base"]["ref"] == "main"
    assert _jobs(api) == []
    assert _evidence(api) == {"on": 81}
    assert _evidence(api, "prreview-waiters:acme/app#81") == {"prs": [12]}

    api.db.execute(
        "UPDATE plane_actions SET not_before = CURRENT_TIMESTAMP WHERE kind = 'enqueue'"
    )
    assert world.run_actions() >= 1

    (job,) = _jobs(api)
    assert job["state"] == "queued"
    assert job["packet"]["files"] == ["app.py"]
    assert _evidence(api) == {}
    assert _evidence(api, "prreview-waiters:acme/app#81") == {}
    assert all(
        action["state"] == "done"
        for action in _actions(api)
        if action["kind"] in {"retarget", "enqueue"}
    )
    world.run_actions()
    assert len(_jobs(api)) == 1
