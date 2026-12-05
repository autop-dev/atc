"""A dependency-only review parks without spending an automatic round."""

from __future__ import annotations

import threading

import pytest

from atc import actions as plane_actions
from atc.flows import review_context as rc
from atc.flows import review_wait
from atc.github import pulls as github_pulls
from atc.github.client import GitHubError, GitHubUnavailable
from atc.store import actions as action_store
from tests.conftest import requires_db
from tests.world import APP, SHA, World

pytestmark = requires_db

REPO = {"id": APP["id"], "full_name": "acme/app", "default_branch": "main"}
WAIT_KEY = "prreview-wait:acme/app#12"
EPIC_BRANCH = "epic/004-backend-removal"


@pytest.fixture
def world(api):
    # The conventional branch binds issue #7; parent confirmation reads it.
    api.fake.issues[("acme/app", 7)] = {"number": 7, "state": "open", "body": ""}
    api.fake.add_pull("acme/app", 12, sha=SHA, ref="feat/issue-7", body="Waits-on: #81")
    api.fake.add_pull("acme/app", 81, sha="b" * 40, ref="sync/main")
    return World(api)


def _pull(api):
    return api.fake.pulls[("acme/app", 12)]


def _send(api, action, pull, *, sender="alice", changes=None):
    response = api.webhook(
        "atc",
        "pull_request",
        {
            "action": action,
            "repository": REPO,
            "sender": {"login": sender, "type": "User"},
            "pull_request": pull,
            **({"changes": changes} if changes is not None else {}),
        },
    )
    assert response.status_code == 200, response.text
    return response.json()["outcome"]


def _jobs(api, kind="pr_review"):
    with api.db.transaction() as conn:
        return conn.execute(
            "SELECT state, note, packet FROM jobs WHERE kind = %s ORDER BY created_at",
            (kind,),
        ).fetchall()


def _evidence(api, key=WAIT_KEY):
    with api.db.transaction() as conn:
        row = conn.execute(
            "SELECT evidence FROM retry_state WHERE state_key = %s", (key,)
        ).fetchone()
    return dict(row["evidence"]) if row else {}


def _actions(api):
    with api.db.transaction() as conn:
        return [
            dict(row)
            for row in conn.execute(
                "SELECT kind, number, payload, state, seq, last_error "
                "FROM plane_actions ORDER BY id"
            ).fetchall()
        ]


@pytest.mark.parametrize("action", ["opened", "ready_for_review", "synchronize"])
def test_waits_on_body_line_parks_without_review(world, api, action):
    sender = "autop-coder[bot]" if action == "synchronize" else "alice"
    _send(api, action, _pull(api), sender=sender)
    assert _jobs(api) == []
    assert _evidence(api) == {"on": 81}
    assert _evidence(api, "prreview-waiters:acme/app#81") == {"prs": [12]}
    status = next(action for action in _actions(api) if action["kind"] == "status")
    assert status["payload"]["state"] == "pending"
    assert status["payload"]["description"] == "waiting for #81 to merge"


@pytest.mark.parametrize("action", ["opened", "ready_for_review", "synchronize"])
def test_crlf_waits_on_body_line_parks_without_review(world, api, action):
    _pull(api)["body"] = "Split dependency\r\n\r\nWaits-on: #81\r\n"
    sender = "autop-coder[bot]" if action == "synchronize" else "alice"

    _send(api, action, _pull(api), sender=sender)

    assert _jobs(api) == []
    assert _evidence(api) == {"on": 81}


@pytest.mark.parametrize("action", ["opened", "ready_for_review", "synchronize"])
def test_dependency_wait_read_outage_retries_delivery(world, api, action):
    sender = "autop-coder[bot]" if action == "synchronize" else "alice"
    payload = {
        "action": action,
        "repository": REPO,
        "sender": {"login": sender, "type": "User"},
        "pull_request": _pull(api),
    }
    delivery = f"wait-outage-{action}"

    api.fake.down = True
    failed = api.webhook("atc", "pull_request", payload, delivery=delivery)
    api.fake.down = False

    assert failed.status_code == 502
    assert _jobs(api) == []
    assert _evidence(api) == {}

    recovered = api.webhook("atc", "pull_request", payload, delivery=delivery)
    assert recovered.status_code == 200
    assert _jobs(api) == []
    assert _evidence(api) == {"on": 81}


def test_multiline_waits_on_does_not_suppress_review(world, api):
    _pull(api)["body"] = "Waits-on:\n#81"

    _send(api, "opened", _pull(api))

    (job,) = _jobs(api)
    assert job["state"] == "queued"
    assert _evidence(api) == {}


def test_closed_saved_wait_rechecks_current_body_dependency(world, api):
    _send(api, "opened", _pull(api))
    api.fake.pulls[("acme/app", 81)]["state"] = "closed"
    api.fake.add_pull("acme/app", 82, sha="c" * 40, ref="sync/next")
    _pull(api)["body"] = "Waits-on: #82"

    _send(api, "synchronize", _pull(api), sender="autop-coder[bot]")

    assert _jobs(api) == []
    assert _evidence(api) == {"on": 82}
    assert _evidence(api, "prreview-waiters:acme/app#81") == {}
    assert _evidence(api, "prreview-waiters:acme/app#82") == {"prs": [12]}


def test_forced_review_ignores_park(world, api):
    _send(api, "opened", _pull(api))
    comment = {
        "action": "created",
        "repository": REPO,
        "sender": {"login": "alice", "type": "User"},
        "issue": {
            "number": 12,
            "pull_request": {},
            "labels": [{"name": "autop"}],
            "state": "open",
        },
        "comment": {
            "id": 91,
            "body": "@autop-reviewer review now",
            "user": {"login": "alice", "type": "User"},
            "author_association": "OWNER",
        },
    }
    response = api.webhook("atc", "issue_comment", comment)
    assert response.status_code == 200
    (job,) = _jobs(api)
    assert job["packet"]["forced"] is True


def test_round_two_wait_keeps_count_at_one(world, api):
    api.fake.reviews[("acme/app", 12)] = [
        {
            "state": "CHANGES_REQUESTED",
            "body": "ordinary blocker",
            "user": {"login": "autop-reviewer[bot]"},
        }
    ]
    job = world.job("pr_review", pr=12)
    result = world.report(
        job,
        {
            "verdict": {
                "repo": "acme/app",
                "pr": 12,
                "head_sha": SHA,
                "verdict": "REQUEST_CHANGES",
                "findings": "- [BLOCKING] [WAITS-ON #81] dependency",
                "range_start": None,
                "oversized": [],
            }
        },
    )
    assert result.status_code == 200
    assert (
        rc.reviewer_review_count(
            api.fake.reviews[("acme/app", 12)], "autop-reviewer[bot]"
        )
        == 1
    )
    assert _evidence(api) == {"on": 81}
    comment = next(
        action for action in _actions(api) if action["kind"] == "comment_once"
    )
    assert "resumes automatically when #81 merges" in comment["payload"]["body"]
    _send(api, "synchronize", _pull(api), sender="autop-coder[bot]")
    assert len(_jobs(api)) == 1
    assert not [
        action
        for action in _actions(api)
        if "round policy" in str(action["payload"]).lower()
    ]


def test_park_never_adds_needs_human(world, api):
    _send(api, "opened", _pull(api))
    assert "needs-human" not in {
        label["name"] for label in _pull(api).get("labels", [])
    }
    assert not [action for action in _actions(api) if action["kind"] == "escalate"]


def test_wait_review_queues_no_address_review(world, api):
    review = {
        "action": "submitted",
        "repository": REPO,
        "sender": {"login": "autop-reviewer[bot]", "type": "Bot"},
        "review": {
            "id": 77,
            "state": "changes_requested",
            "body": "blocked\n" + rc.review_wait_marker(81),
            "user": {"login": "autop-reviewer[bot]", "type": "Bot"},
            "author_association": "NONE",
        },
        "pull_request": _pull(api),
    }
    response = api.webhook("atc", "pull_request_review", review)
    assert response.status_code == 200
    assert _jobs(api, "address_review") == []


def _close_dependency(api, *, merged):
    dependency = api.fake.pulls[("acme/app", 81)]
    dependency["state"] = "closed"
    dependency["merged"] = merged
    _send(api, "closed", dependency)


def test_incident_replay_resumes_after_dependency_merge(world, api, monkeypatch):
    parent = {
        "number": 50,
        "body": f"Integration branch: {EPIC_BRANCH}",
        "labels": [{"name": "epic"}],
        "repository_url": "https://api.github.com/repos/acme/control",
    }
    api.fake.parents[("acme/app", 7)] = parent
    _pull(api)["body"] = "Closes #7"
    _pull(api)["base"]["ref"] = EPIC_BRANCH
    api.fake.reviews[("acme/app", 12)] = [
        {
            "state": "CHANGES_REQUESTED",
            "body": "ordinary blocker",
            "user": {"login": "autop-reviewer[bot]"},
        }
    ]
    job = world.job("pr_review", pr=12)
    result = world.report(
        job,
        {
            "verdict": {
                "repo": "acme/app",
                "pr": 12,
                "head_sha": SHA,
                "verdict": "REQUEST_CHANGES",
                "findings": "- [BLOCKING] [WAITS-ON #81] split dependency",
                "range_start": None,
                "oversized": [],
            }
        },
    )
    assert result.status_code == 200
    assert _evidence(api) == {"on": 81}

    # Replay the incident's ordering: the review ran on the expected base,
    # then the coder stacked the waiting PR on the dependency's branch.
    _pull(api)["base"]["ref"] = "sync/main"

    original_set_base = github_pulls.set_base

    def delayed_retarget(*_args, **_kwargs):
        raise GitHubUnavailable(503, "PATCH /repos/{repo}/pulls/{number}")

    monkeypatch.setattr(github_pulls, "set_base", delayed_retarget)

    _close_dependency(api, merged=True)
    world.run_actions()

    retarget = [action for action in _actions(api) if action["kind"] == "retarget"]
    assert len(retarget) == 1
    assert retarget[0]["payload"]["base"] == EPIC_BRANCH
    resume = [
        action for action in _actions(api) if action["kind"] in {"retarget", "enqueue"}
    ]
    assert [(action["kind"], action["state"]) for action in resume] == [
        ("retarget", "pending"),
        ("enqueue", "pending"),
    ]
    assert resume[0]["seq"] < resume[1]["seq"]
    assert not [job for job in _jobs(api) if job["state"] == "queued"]
    assert _evidence(api) == {"on": 81}

    _send(api, "synchronize", _pull(api), sender="autop-coder[bot]")

    assert not [job for job in _jobs(api) if job["state"] == "queued"]
    assert _evidence(api) == {"on": 81}

    monkeypatch.setattr(github_pulls, "set_base", original_set_base)
    api.db.execute(
        "UPDATE plane_actions SET not_before = CURRENT_TIMESTAMP "
        "WHERE kind = 'retarget'"
    )
    assert world.run_actions() >= 1
    assert _pull(api)["base"]["ref"] == EPIC_BRANCH
    assert len([job for job in _jobs(api) if job["state"] == "queued"]) == 1
    assert _evidence(api) == {}
    assert not [action for action in _actions(api) if action["kind"] == "escalate"]
    assert (
        rc.reviewer_review_count(
            api.fake.reviews[("acme/app", 12)], "autop-reviewer[bot]"
        )
        == 1
    )


def test_delayed_resume_does_not_clear_replacement_wait(world, api, monkeypatch):
    api.fake.parents[("acme/app", 7)] = {
        "number": 50,
        "body": f"Integration branch: {EPIC_BRANCH}",
        "labels": [{"name": "epic"}],
        "repository_url": "https://api.github.com/repos/acme/control",
    }
    _pull(api)["body"] = "Closes #7\n\nWaits-on: #81"
    _pull(api)["base"]["ref"] = "sync/main"
    _send(api, "opened", _pull(api))

    original_set_base = github_pulls.set_base

    def delayed_retarget(*_args, **_kwargs):
        raise GitHubUnavailable(503, "PATCH /repos/{repo}/pulls/{number}")

    monkeypatch.setattr(github_pulls, "set_base", delayed_retarget)
    _close_dependency(api, merged=True)
    world.run_actions()

    resume = [
        action for action in _actions(api) if action["kind"] in {"retarget", "enqueue"}
    ]
    assert [(action["kind"], action["state"]) for action in resume] == [
        ("retarget", "pending"),
        ("enqueue", "pending"),
    ]
    expected_generation = resume[0]["payload"]["review_wait_generation"]
    assert resume[0]["payload"]["review_wait_dependency"] == 81
    assert resume[1]["payload"]["review_wait_generation"] == expected_generation

    api.fake.add_pull("acme/app", 82, sha="c" * 40, ref="sync/next")
    forced = world.job("pr_review", pr=12, forced=True)
    result = world.report(
        forced,
        {
            "verdict": {
                "repo": "acme/app",
                "pr": 12,
                "head_sha": SHA,
                "verdict": "REQUEST_CHANGES",
                "findings": "- [BLOCKING] [WAITS-ON #82] replacement dependency",
                "range_start": None,
                "oversized": [],
            }
        },
    )
    assert result.status_code == 200
    assert _evidence(api) == {"on": 82}
    assert _evidence(api, "prreview-waiters:acme/app#82") == {"prs": [12]}

    monkeypatch.setattr(github_pulls, "set_base", original_set_base)
    api.db.execute(
        "UPDATE plane_actions SET not_before = CURRENT_TIMESTAMP "
        "WHERE kind = 'retarget'"
    )
    world.run_actions()

    resume = [
        action for action in _actions(api) if action["kind"] in {"retarget", "enqueue"}
    ]
    assert [(action["kind"], action["state"]) for action in resume] == [
        ("retarget", "skipped"),
        ("enqueue", "skipped"),
    ]
    assert not [job for job in _jobs(api) if job["state"] == "queued"]
    assert _pull(api)["base"]["ref"] == "sync/main"
    assert _evidence(api) == {"on": 82}
    assert _evidence(api, "prreview-waiters:acme/app#82") == {"prs": [12]}


@pytest.mark.parametrize("merged", [True, False], ids=["merged", "closed-unmerged"])
def test_replacement_wait_during_unstacked_lookup_prevents_resume(
    world, api, monkeypatch, merged
):
    _send(api, "opened", _pull(api))
    api.fake.add_pull("acme/app", 82, sha="c" * 40, ref="sync/next")
    forced = world.job("pr_review", pr=12, forced=True)
    original_pull = github_pulls.pull
    replacement = []
    errors = []
    triggered = False

    def replace_wait():
        try:
            replacement.append(
                world.report(
                    forced,
                    {
                        "verdict": {
                            "repo": "acme/app",
                            "pr": 12,
                            "head_sha": SHA,
                            "verdict": "REQUEST_CHANGES",
                            "findings": (
                                "- [BLOCKING] [WAITS-ON #82] replacement dependency"
                            ),
                            "range_start": None,
                            "oversized": [],
                        }
                    },
                )
            )
        except Exception as exc:  # noqa: BLE001 - surfaced below
            errors.append(exc)

    def replace_during_waiter_read(*args, **kwargs):
        nonlocal triggered
        found = original_pull(*args, **kwargs)
        if not triggered and args[2:] == ("acme/app", 12):
            triggered = True
            worker = threading.Thread(target=replace_wait)
            worker.start()
            worker.join(timeout=5)
            assert not worker.is_alive()
        return found

    monkeypatch.setattr(github_pulls, "pull", replace_during_waiter_read)

    _close_dependency(api, merged=merged)
    world.run_actions()

    assert triggered
    assert errors == []
    assert replacement[0].status_code == 200
    assert not [job for job in _jobs(api) if job["state"] == "queued"]
    assert _evidence(api) == {"on": 82}
    assert _evidence(api, "prreview-waiters:acme/app#81") == {}
    assert _evidence(api, "prreview-waiters:acme/app#82") == {"prs": [12]}
    assert not [action for action in _actions(api) if action["kind"] == "escalate"]
    assert "needs-human" not in {label["name"] for label in _pull(api)["labels"]}


def test_retarget_serializes_replacement_during_github_read(world, api, monkeypatch):
    api.fake.parents[("acme/app", 7)] = {
        "number": 50,
        "body": f"Integration branch: {EPIC_BRANCH}",
        "labels": [{"name": "epic"}],
        "repository_url": "https://api.github.com/repos/acme/control",
    }
    _pull(api)["body"] = "Closes #7\n\nWaits-on: #81"
    _pull(api)["base"]["ref"] = "sync/main"
    _send(api, "opened", _pull(api))
    world.run_actions()
    api.fake.add_pull("acme/app", 82, sha="c" * 40, ref="sync/next")
    forced = world.job("pr_review", pr=12, forced=True)
    original_set_base = github_pulls.set_base

    def delayed_retarget(*_args, **_kwargs):
        raise GitHubUnavailable(503, "PATCH /repos/{repo}/pulls/{number}")

    monkeypatch.setattr(github_pulls, "set_base", delayed_retarget)
    _close_dependency(api, merged=True)
    world.run_actions()
    monkeypatch.setattr(github_pulls, "set_base", original_set_base)
    api.db.execute(
        "UPDATE plane_actions SET not_before = CURRENT_TIMESTAMP "
        "WHERE kind = 'retarget'"
    )
    (retarget,) = action_store.claim_due(api.db, 1)
    assert retarget.kind == "retarget"

    begin_replacement = threading.Event()
    record_attempted = threading.Event()
    replacement_done = threading.Event()
    replacement = []
    errors = []
    original_record = review_wait._record
    original_pull = github_pulls.pull
    triggered = False

    def noticed_record(*args, **kwargs):
        record_attempted.set()
        return original_record(*args, **kwargs)

    def replace_wait():
        begin_replacement.wait(timeout=5)
        try:
            replacement.append(
                world.report(
                    forced,
                    {
                        "verdict": {
                            "repo": "acme/app",
                            "pr": 12,
                            "head_sha": SHA,
                            "verdict": "REQUEST_CHANGES",
                            "findings": (
                                "- [BLOCKING] [WAITS-ON #82] replacement dependency"
                            ),
                            "range_start": None,
                            "oversized": [],
                        }
                    },
                )
            )
        except Exception as exc:  # noqa: BLE001 - surfaced below
            errors.append(exc)
        finally:
            replacement_done.set()

    worker = threading.Thread(target=replace_wait)
    worker.start()

    def replace_during_retarget_read(*args, **kwargs):
        nonlocal triggered
        found = original_pull(*args, **kwargs)
        if not triggered and args[2:] == ("acme/app", 12):
            triggered = True
            begin_replacement.set()
            assert record_attempted.wait(timeout=5)
            assert not replacement_done.is_set()
        return found

    monkeypatch.setattr(review_wait, "_record", noticed_record)
    monkeypatch.setattr(github_pulls, "pull", replace_during_retarget_read)

    assert plane_actions.execute(api.app.state.services, retarget) == "done"
    worker.join(timeout=5)

    assert not worker.is_alive()
    assert triggered
    assert errors == []
    assert replacement[0].status_code == 200
    assert _pull(api)["base"]["ref"] == EPIC_BRANCH
    assert _evidence(api) == {"on": 82}

    world.run_actions()

    resume = [
        action for action in _actions(api) if action["kind"] in {"retarget", "enqueue"}
    ]
    assert [(action["kind"], action["state"]) for action in resume] == [
        ("retarget", "done"),
        ("enqueue", "skipped"),
    ]
    assert not [job for job in _jobs(api) if job["state"] == "queued"]
    assert _evidence(api, "prreview-waiters:acme/app#82") == {"prs": [12]}


def test_unstacked_waiter_is_only_reviewed(world, api):
    _send(api, "opened", _pull(api))

    _close_dependency(api, merged=True)

    assert len([job for job in _jobs(api) if job["state"] == "queued"]) == 1
    assert not [action for action in _actions(api) if action["kind"] == "retarget"]
    assert _evidence(api) == {}


def test_failed_retarget_does_not_queue_review(world, api, monkeypatch):
    api.fake.parents[("acme/app", 7)] = {
        "number": 50,
        "body": f"Integration branch: {EPIC_BRANCH}",
        "labels": [{"name": "epic"}],
        "repository_url": "https://api.github.com/repos/acme/control",
    }
    _pull(api)["body"] = "Closes #7\n\nWaits-on: #81"
    _pull(api)["base"]["ref"] = "sync/main"
    _send(api, "opened", _pull(api))

    def refused_retarget(*_args, **_kwargs):
        raise GitHubError(422, "PATCH /repos/{repo}/pulls/{number}")

    monkeypatch.setattr(github_pulls, "set_base", refused_retarget)

    _close_dependency(api, merged=True)

    assert not [job for job in _jobs(api) if job["state"] == "queued"]
    world.run_actions()
    resume = [
        action for action in _actions(api) if action["kind"] in {"retarget", "enqueue"}
    ]
    assert [(action["kind"], action["state"]) for action in resume] == [
        ("retarget", "failed"),
        ("enqueue", "skipped"),
    ]
    assert not [job for job in _jobs(api) if job["state"] == "queued"]


def test_waiter_without_state_retains_wait_for_redelivery(world, api):
    _send(api, "opened", _pull(api))
    _pull(api).pop("state")
    dependency = api.fake.pulls[("acme/app", 81)]
    dependency["state"] = "closed"
    dependency["merged"] = True
    payload = {
        "action": "closed",
        "repository": REPO,
        "sender": {"login": "alice", "type": "User"},
        "pull_request": dependency,
    }

    failed = api.webhook(
        "atc", "pull_request", payload, delivery="missing-waiter-state"
    )

    assert failed.status_code == 502
    assert _evidence(api) == {"on": 81}
    assert _evidence(api, "prreview-waiters:acme/app#81") == {"prs": [12]}
    assert not [
        action
        for action in _actions(api)
        if action["kind"] in {"retarget", "enqueue", "escalate"}
    ]
    assert _jobs(api) == []

    _pull(api)["state"] = "open"
    recovered = api.webhook(
        "atc", "pull_request", payload, delivery="missing-waiter-state"
    )

    assert recovered.status_code == 200
    assert len([job for job in _jobs(api) if job["state"] == "queued"]) == 1
    assert _evidence(api) == {}


def test_missing_dependency_merge_state_retains_wait_without_escalation(world, api):
    _send(api, "opened", _pull(api))
    dependency = api.fake.pulls[("acme/app", 81)]
    dependency["state"] = "closed"
    dependency.pop("merged", None)
    payload = {
        "action": "closed",
        "repository": REPO,
        "sender": {"login": "alice", "type": "User"},
        "pull_request": dependency,
    }

    failed = api.webhook(
        "atc", "pull_request", payload, delivery="missing-dependency-merge-state"
    )

    assert failed.status_code == 502
    assert _evidence(api) == {"on": 81}
    assert _evidence(api, "prreview-waiters:acme/app#81") == {"prs": [12]}
    assert not [
        action
        for action in _actions(api)
        if action["kind"] in {"retarget", "enqueue", "escalate"}
    ]
    assert _jobs(api) == []


@pytest.mark.parametrize(
    ("missing", "restore"),
    [
        ("dependency_head", "sync/main"),
        ("waiter_base", "main"),
    ],
)
def test_missing_merge_refs_retain_wait_for_redelivery(world, api, missing, restore):
    _send(api, "opened", _pull(api))
    dependency = api.fake.pulls[("acme/app", 81)]
    dependency["state"] = "closed"
    dependency["merged"] = True
    target = dependency["head"] if missing == "dependency_head" else _pull(api)["base"]
    target.pop("ref")
    payload = {
        "action": "closed",
        "repository": REPO,
        "sender": {"login": "alice", "type": "User"},
        "pull_request": dependency,
    }
    delivery = f"missing-{missing}"

    failed = api.webhook("atc", "pull_request", payload, delivery=delivery)

    assert failed.status_code == 502
    assert _evidence(api) == {"on": 81}
    assert _evidence(api, "prreview-waiters:acme/app#81") == {"prs": [12]}
    assert not [
        action
        for action in _actions(api)
        if action["kind"] in {"retarget", "enqueue", "escalate"}
    ]
    assert _jobs(api) == []

    target["ref"] = restore
    recovered = api.webhook("atc", "pull_request", payload, delivery=delivery)

    assert recovered.status_code == 200
    assert len([job for job in _jobs(api) if job["state"] == "queued"]) == 1
    assert _evidence(api) == {}


def test_retarget_without_state_retries_before_enqueue(world, api, monkeypatch):
    api.fake.parents[("acme/app", 7)] = {
        "number": 50,
        "body": f"Integration branch: {EPIC_BRANCH}",
        "labels": [{"name": "epic"}],
        "repository_url": "https://api.github.com/repos/acme/control",
    }
    _pull(api)["body"] = "Closes #7\n\nWaits-on: #81"
    _pull(api)["base"]["ref"] = "sync/main"
    _send(api, "opened", _pull(api))
    original_pull = github_pulls.pull
    waiter_reads = 0

    def incomplete_outbox_read(*args, **kwargs):
        nonlocal waiter_reads
        found = original_pull(*args, **kwargs)
        if args[2:] == ("acme/app", 12):
            waiter_reads += 1
            if waiter_reads > 1:
                return {key: value for key, value in found.items() if key != "state"}
        return found

    monkeypatch.setattr(github_pulls, "pull", incomplete_outbox_read)
    _close_dependency(api, merged=True)

    world.run_actions()

    resume = [
        action for action in _actions(api) if action["kind"] in {"retarget", "enqueue"}
    ]
    assert [(action["kind"], action["state"]) for action in resume] == [
        ("retarget", "pending"),
        ("enqueue", "pending"),
    ]
    assert "GET retarget pull request state" in resume[0]["last_error"]
    assert not [job for job in _jobs(api) if job["state"] == "queued"]

    monkeypatch.setattr(github_pulls, "pull", original_pull)
    api.db.execute(
        "UPDATE plane_actions SET not_before = CURRENT_TIMESTAMP "
        "WHERE kind = 'retarget'"
    )
    assert world.run_actions() >= 1
    assert _pull(api)["base"]["ref"] == EPIC_BRANCH
    assert len([job for job in _jobs(api) if job["state"] == "queued"]) == 1


def test_dependency_closed_unmerged_escalates(world, api):
    _send(api, "opened", _pull(api))

    _close_dependency(api, merged=False)

    (escalation,) = [action for action in _actions(api) if action["kind"] == "escalate"]
    assert escalation["payload"]["policy_id"] == "pr-review-dependency-closed"
    assert escalation["payload"]["reason"] == "dependency #81 was closed unmerged"
    assert _evidence(api) == {}
    assert _jobs(api) == []


def test_closed_waiter_is_skipped(world, api):
    _send(api, "opened", _pull(api))
    closed = api.fake.add_pull(
        "acme/app", 13, sha="c" * 40, ref="feat/issue-8", body="Waits-on: #81"
    )
    _send(api, "opened", closed)
    closed["state"] = "closed"

    _close_dependency(api, merged=True)

    (job,) = [job for job in _jobs(api) if job["state"] == "queued"]
    assert job["packet"]["pr"]["number"] == 12
    assert not [
        action
        for action in _actions(api)
        if action["number"] == 13
        and action["kind"] in {"retarget", "enqueue", "escalate"}
    ]
    assert _evidence(api, "prreview-wait:acme/app#13") == {}


def test_no_merge_action_is_ever_planned(world, api):
    _send(api, "opened", _pull(api))

    _close_dependency(api, merged=True)

    assert not [action for action in _actions(api) if "merge" in action["kind"]]


def _epic_child(api, *, base: str, labels=("autop",)):
    api.fake.parents[("acme/app", 7)] = {
        "number": 50,
        "body": f"Integration branch: {EPIC_BRANCH}",
        "labels": [{"name": "epic"}],
        "repository_url": "https://api.github.com/repos/acme/control",
    }
    pull = _pull(api)
    pull["body"] = "Closes #7"
    pull["base"]["ref"] = base
    pull["labels"] = [{"name": label} for label in labels]
    return pull


def test_base_moved_to_open_pr_head_is_retargeted_and_parked(world, api):
    pull = _epic_child(api, base="sync/main")

    _send(api, "edited", pull, changes={"base": {"from": EPIC_BRANCH}})

    retarget = next(action for action in _actions(api) if action["kind"] == "retarget")
    assert retarget["payload"]["base"] == EPIC_BRANCH
    assert _evidence(api) == {"on": 81}
    status = next(action for action in _actions(api) if action["kind"] == "status")
    assert status["payload"]["state"] == "pending"
    assert status["payload"]["description"] == "waiting for #81 to merge"
    assert _jobs(api) == []


def test_base_moved_elsewhere_is_retargeted_with_comment(world, api):
    pull = _epic_child(api, base="topic/unrelated")

    _send(api, "edited", pull, changes={"base": {"from": EPIC_BRANCH}})

    actions = _actions(api)
    retarget = next(action for action in actions if action["kind"] == "retarget")
    assert retarget["payload"]["base"] == EPIC_BRANCH
    comment = next(action for action in actions if action["kind"] == "comment_once")
    assert (
        "Epic child PRs must target their expected base" in comment["payload"]["body"]
    )
    assert _evidence(api) == {}
    assert _jobs(api) == []


@pytest.mark.parametrize("case", ["non-child", "unlabelled", "release"])
def test_base_change_ignored_for_non_children_and_release(world, api, case):
    pull = _pull(api)
    pull["body"] = ""
    pull["base"]["ref"] = "topic/unrelated"
    if case == "unlabelled":
        pull = _epic_child(api, base="topic/unrelated", labels=())
    elif case == "release":
        pull = _epic_child(api, base="topic/unrelated")
        pull["head"]["ref"] = EPIC_BRANCH

    _send(api, "edited", pull, changes={"base": {"from": EPIC_BRANCH}})

    assert _actions(api) == []
    assert _evidence(api) == {}
    assert _jobs(api) == []
