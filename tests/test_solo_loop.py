"""US11 acceptance through the Solo task and runner APIs."""

import pytest

from atc.github import pulls
from tests.solo_world import REPO, SPEC, SoloWorld, solo_app
from tests.world import run

FINDING = "- [BLOCKING] greeting.txt:1 — name the operator in the greeting (spec: US1)"


@pytest.fixture
def solo_world(clean_env, db, tmp_path, request):
    app = solo_app(clean_env, db)
    try:
        world = SoloWorld(app, tmp_path, reviewer_rounds=getattr(request, "param", 2))
        try:
            yield world
        finally:
            world.runner.http.close()
            world.console.close()
    finally:
        app.state.services.releases.close()


def _start_draft(world):
    task = world.create_task()
    world.settle_plane()

    implement = world.claim("implement")
    packet = implement["packet"]
    assert packet["issue"]["number"] == task
    assert packet["spec"]["ref_line"] == world.spec_pin
    assert packet["spec"]["files"]["spec.md"] == SPEC

    branch = packet["branch"]
    head = world.push(branch, "Hello")
    change = world.open_draft(task, branch)
    world.report(
        implement,
        {"run": run(pr=str(change), pushed=True), "pr": change, "head_sha": head},
    )
    world.settle_plane()
    state = world.task_state(task)
    assert state["change"]["number"] == change
    assert state["change"]["draft"] is True
    assert state["approved_sha"] is None
    return task, change, branch, head


def _claim_review(world, kind, change, head):
    job = world.claim(kind)
    pr = job["packet"]["pr"]
    assert (pr["number"], pr["head_sha"]) == (change, head)
    return job


def _pre_review(world, job, **overrides):
    pr = job["packet"]["pr"]
    report = {
        "repo": REPO,
        "pr": pr["number"],
        "head_sha": pr["head_sha"],
        "result": "verdict",
        "verdict": "APPROVE",
        "blockers": False,
    }
    world.report(job, {"pre_review": report | overrides})
    world.settle_plane()


def _review(world, job, *, findings="", expected="succeeded"):
    pr = job["packet"]["pr"]
    world.report(
        job,
        {
            "verdict": {
                "repo": REPO,
                "pr": pr["number"],
                "head_sha": pr["head_sha"],
                "verdict": "REQUEST_CHANGES" if findings else "APPROVE",
                "findings": findings,
                "range_start": (job["packet"].get("incremental") or {}).get("start"),
                "oversized": [],
            }
        },
        expected=expected,
    )
    world.settle_plane()


def _revise(world, change, branch, head, replacement):
    job = world.claim("address_review")
    packet = job["packet"]
    assert (packet["pr"], packet["branch"], packet["head_sha"]) == (
        change,
        branch,
        head,
    )
    assert packet["source"] == "bot"
    assert packet["feedback"] == FINDING

    moved = world.push(branch, replacement)
    assert moved != head
    world.report(
        job,
        {
            "run": run(pushed=True),
            "sha": head,
            "remote_head_before": head,
            "pushed": True,
            "pushed_sha": moved,
        },
    )
    world.settle_plane()
    return moved


def test_task_to_approval(solo_world):
    world = solo_world
    task, change, branch, head = _start_draft(world)
    _pre_review(world, _claim_review(world, "pre_review", change, head))
    state = world.task_state(task)
    assert state["change"]["draft"] is False
    assert state["approved_sha"] is None

    first_review = _claim_review(world, "pr_review", change, head)
    _review(world, first_review, findings=FINDING)
    assert world.task_state(task)["approved_sha"] is None
    moved = _revise(world, change, branch, head, "Hello, operator")

    final_review = _claim_review(world, "pr_review", change, moved)
    _review(world, final_review)
    state = world.task_state(task)
    assert state["change"]["head_sha"] == state["approved_sha"] == moved
    assert [(review["state"], review["commit_id"]) for review in state["reviews"]] == [
        ("CHANGES_REQUESTED", head),
        ("APPROVED", moved),
    ]
    world.claim(None)
    assert world.forge.refused == []


def test_pre_review_repair_requeues_pre_review(solo_world):
    world = solo_world
    task, change, branch, head = _start_draft(world)
    review = _claim_review(world, "pre_review", change, head)
    repaired = world.push(branch, "Hello, operator")
    _pre_review(
        world,
        review,
        verdict="REQUEST_CHANGES",
        blockers=True,
        body=FINDING,
        fix={"ok": True, "pushed_sha": repaired},
    )

    state = world.task_state(task)
    assert state["change"]["draft"] is True
    assert state["change"]["head_sha"] == repaired != head
    assert state["approved_sha"] is None
    assert pulls.labels_of(world.pull(change)) == {"autop"}
    _claim_review(world, "pre_review", change, repaired)


@pytest.mark.parametrize("solo_world", [1], indirect=True)
def test_review_round_cap_stops_the_loop_with_needs_human(solo_world):
    world = solo_world
    task, change, branch, head = _start_draft(world)
    _pre_review(world, _claim_review(world, "pre_review", change, head))
    first_review = _claim_review(world, "pr_review", change, head)
    _review(world, first_review, findings=FINDING)
    moved = _revise(world, change, branch, head, "Hello, user")

    # The last allowed repair earns one verification on its new head.
    verification = _claim_review(world, "pr_review", change, moved)
    _review(world, verification, findings=FINDING, expected="needs_human")
    assert "needs-human" in pulls.labels_of(world.pull(change))
    assert world.task_state(task)["approved_sha"] is None
    world.claim(None)
