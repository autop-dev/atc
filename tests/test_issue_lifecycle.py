"""C15: implementation → draft → pre-review/repair → ready → review."""

import pytest

from atc.protocol import PROTOCOL_MAX
from tests.conftest import requires_db
from tests.world import SHA, World, run

pytestmark = requires_db
REPAIRED = "b" * 40


def test_draft_repairs_require_fresh_approval_before_final_review(api):
    fake = api.fake
    fake.issues[("acme/app", 7)] = {"number": 7, "body": "x", "state": "open"}
    fake.add_card("acme", 1, "acme/app", 7, status="In Progress")
    fake.add_pull(
        "acme/app",
        21,
        sha=SHA,
        ref="feat/issue-7",
        draft=True,
        body="Closes #7",
        files=["app.py"],
    )
    world = World(
        api,
        {
            "agents": {
                "flows": {
                    "pre_review": {"runtime": "codex", "model": "sol"},
                    "pr_review": {"runtime": "claude"},
                }
            },
            "obligatory_reviewers": {"acme/app": ["bob"]},
        },
    )
    world.runner.register(
        protocol_max=PROTOCOL_MAX,
        repos_ready=["acme/app", "acme/control"],
        runtimes_ready=["claude", "codex"],
    )
    created = world.create("implement", issue=7)
    job = world.runner.claim(protocol_max=PROTOCOL_MAX).json()["job"]
    assert job["job_id"] == created["id"]
    result = world.report(job, {"run": run(True, pr="21"), "pr": 21, "head_sha": SHA})
    assert result.json()["job_state"] == "succeeded"
    assert fake.pulls[("acme/app", 21)]["draft"] is True
    assert fake.card("acme", 1, "acme/app", 7)["status"] == "In Progress"
    assert not world.writes("requested_reviewers")
    pre = world.runner.claim(protocol_max=PROTOCOL_MAX).json()["job"]
    assert pre["kind"] == "pre_review"
    fake.pulls[("acme/app", 21)]["head"]["sha"] = REPAIRED
    result = world.report(
        pre,
        {
            "pre_review": {
                "repo": "acme/app",
                "pr": 21,
                "head_sha": SHA,
                "result": "verdict",
                "verdict": "REQUEST_CHANGES",
                "blockers": True,
                "fix": {"ok": True, "pushed_sha": REPAIRED},
            }
        },
    )
    # Spec 017: a completed repair is a succeeded run; the draft stays held.
    assert result.json()["job_state"] == "succeeded"
    assert fake.pulls[("acme/app", 21)]["draft"] is True
    assert not world.writes("requested_reviewers")
    fresh = world.job("pre_review", pr=21, issue=7)
    assert fresh["packet"]["pr"]["head_sha"] == REPAIRED
    result = world.report(
        fresh,
        {
            "pre_review": {
                "repo": "acme/app",
                "pr": 21,
                "head_sha": REPAIRED,
                "result": "verdict",
                "verdict": "APPROVE",
                "blockers": False,
            }
        },
    )
    assert result.json()["job_state"] == "succeeded"
    assert fake.pulls[("acme/app", 21)]["draft"] is False
    assert fake.card("acme", 1, "acme/app", 7)["status"] == "Ready for Review"
    assert not world.writes("requested_reviewers")
    review = world.job("pr_review", pr=21)
    result = world.report(
        review,
        {
            "verdict": {
                "repo": "acme/app",
                "pr": 21,
                "head_sha": REPAIRED,
                "verdict": "APPROVE",
                "findings": "No blockers.",
            }
        },
    )
    assert result.json()["job_state"] == "succeeded"
    requests = world.writes("requested_reviewers")
    assert len(requests) == 1 and requests[0]["body"]["reviewers"] == ["bob"]


def test_blocking_final_review_does_not_request_routine_human_review(api):
    fake = api.fake
    fake.add_pull("acme/app", 21, sha=SHA, files=["app.py"])
    world = World(
        api,
        {
            "agents": {"flows": {"pr_review": {"runtime": "claude"}}},
            "obligatory_reviewers": {"acme/app": ["bob"]},
        },
    )
    job = world.job("pr_review", pr=21)
    world.report(
        job,
        {
            "verdict": {
                "repo": "acme/app",
                "pr": 21,
                "head_sha": SHA,
                "verdict": "REQUEST_CHANGES",
                "findings": "BLOCKING: incorrect result",
            }
        },
    )
    assert not world.writes("requested_reviewers")


@pytest.mark.parametrize("change", ["head", "draft", "closed"])
def test_delayed_reviewer_request_rechecks_the_approved_pr(api, monkeypatch, change):
    from atc import actions

    fake = api.fake
    fake.add_pull("acme/app", 21, sha=SHA, files=["app.py"])
    world = World(
        api,
        {
            "agents": {"flows": {"pr_review": {"runtime": "claude"}}},
            "obligatory_reviewers": {"acme/app": ["bob"]},
        },
    )
    job = world.job("pr_review", pr=21)
    with monkeypatch.context() as patch:
        patch.setattr(actions, "run_due", lambda *a, **k: 0)
        world.report(
            job,
            {
                "verdict": {
                    "repo": "acme/app",
                    "pr": 21,
                    "head_sha": SHA,
                    "verdict": "APPROVE",
                    "findings": "No blockers.",
                }
            },
        )
    pull = fake.pulls[("acme/app", 21)]
    if change == "head":
        pull["head"]["sha"] = REPAIRED
    elif change == "draft":
        pull["draft"] = True
    else:
        pull["state"] = "closed"
    world.run_actions()
    assert not world.writes("requested_reviewers")


def test_project_without_automated_review_requests_humans_at_ready(api):
    fake = api.fake
    fake.issues[("acme/app", 7)] = {"number": 7, "body": "x", "state": "open"}
    fake.add_pull("acme/app", 21, sha=SHA, ref="feat/issue-7", draft=True)
    world = World(api, {"obligatory_reviewers": {"acme/app": ["bob"]}})
    job = world.job("implement", issue=7)
    world.report(job, {"run": run(True, pr="21"), "pr": 21, "head_sha": SHA})
    assert fake.pulls[("acme/app", 21)]["draft"] is False
    assert world.writes("requested_reviewers")[0]["body"]["reviewers"] == ["bob"]


@pytest.mark.parametrize("verdict,requests", [("APPROVE", 1), ("REQUEST_CHANGES", 0)])
def test_reconciled_review_requests_humans_only_after_approval(api, verdict, requests):
    fake = api.fake
    fake.add_pull("acme/app", 21, sha=SHA, files=["app.py"])
    world = World(
        api,
        {
            "agents": {"flows": {"pr_review": {"runtime": "claude"}}},
            "obligatory_reviewers": {"acme/app": ["bob"]},
        },
    )
    job = world.job("pr_review", pr=21)
    detail = {
        "verdict": {
            "repo": "acme/app",
            "pr": 21,
            "head_sha": SHA,
            "verdict": verdict,
            "findings": "No blockers." if verdict == "APPROVE" else "BLOCKING: fix",
        }
    }
    fake.fail_writes = 1  # Review lands, but its HTTP response is lost.
    assert world.report(job, detail).status_code == 502
    assert world.report(job, detail).json()["job_state"] == "succeeded"
    assert len(fake.reviews[("acme/app", 21)]) == 1
    assert len(world.writes("requested_reviewers")) == requests
