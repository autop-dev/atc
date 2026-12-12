# ruff: noqa: F811
"""Draft-first dispatch (C15), with safe settlement of older draft jobs."""

import pytest

from atc import protocol
from tests.conftest import requires_db
from tests.harness import RunnerClient
from tests.test_implement_jobs import APP, _packet, alice, fast_poll  # noqa: F401
from tests.test_verdicts import pre, pre_block  # noqa: F401

pytestmark = requires_db


def configured(api, alice):
    who, project = alice
    response = who.patch(
        who.ws(f"/projects/{project}"),
        json={
            "config": {
                "agents": {
                    "flows": {"pre_review": {"runtime": "codex", "model": "sol"}}
                }
            }
        },
    )
    assert response.status_code == 200, response.text
    api.fake.issues[("acme/app", 7)] = {"number": 7, "body": "Do the thing"}
    return who, project


def test_implement_packet_defers_pre_review_until_after_draft_creation(api, alice):
    who, project = configured(api, alice)
    _, row = _packet(api, who, project)
    packet = row["packet"]
    assert packet["min_protocol"] == 10
    assert "pre_review" not in packet
    # C101: the runner drops the coder's own dedicated code review.
    assert packet["pre_review_follows"] is True


def test_implement_packet_without_pre_review_keeps_the_full_self_review(api, alice):
    who, project = alice
    api.fake.issues[("acme/app", 7)] = {"number": 7, "body": "Do the thing"}
    _, row = _packet(api, who, project)
    assert "pre_review_follows" not in row["packet"]


def test_implementation_requires_new_protocol_but_only_the_coder_runtime(api, alice):
    who, project = configured(api, alice)
    job, _ = _packet(api, who, project)
    info = who.post(who.ws("/runners"), json={"name": "mini"}).json()
    runner = RunnerClient(api, info["enrollment_token"])
    runner.register(
        protocol_max=protocol.PROTOCOL_MAX,
        repos_ready=["acme/app", "acme/control"],
        runtimes_ready=["claude"],
    )
    assert runner.claim(protocol_max=9).status_code == 426  # the floor, 16
    claimed = runner.claim(protocol_max=protocol.PROTOCOL_MAX).json()["job"]
    assert claimed["job_id"] == job["id"]


def test_draft_review_requires_its_reviewer_and_repair_runtimes(api, alice):
    who, project = configured(api, alice)
    api.fake.add_pull("acme/app", 12, sha="a" * 40, draft=True)
    response = who.post(
        who.ws(f"/projects/{project}/jobs"),
        json={"kind": "pre_review", "repo_id": APP["id"], "pr": 12},
    )
    assert response.status_code == 201, response.text
    info = who.post(who.ws("/runners"), json={"name": "reviewer"}).json()
    runner = RunnerClient(api, info["enrollment_token"])
    runner.register(repos_ready=["acme/app", "acme/control"], runtimes_ready=["codex"])
    assert runner.claim().json()["job"] is None
    runner.register(
        repos_ready=["acme/app", "acme/control"], runtimes_ready=["claude", "codex"]
    )
    assert runner.claim().json()["job"]["job_id"] == response.json()["id"]


@pytest.mark.parametrize(
    "result,extra",
    [
        ("fail_open", {"reason": "reviewer unavailable"}),
        ("fix_failed", {"fix": {"ok": False}}),
        (
            "verdict",
            {
                "verdict": "REQUEST_CHANGES",
                "blockers": True,
                "fix": {"ok": True, "declined": True},
            },
        ),
    ],
)
def test_legacy_draft_does_not_publish_failed_or_declined_pre_review(
    pre, api, result, extra
):
    job = pre.job("pre_review")
    pre.complete(job, pre_block(result, **extra))
    assert api.fake.pulls[("acme/app", 12)]["draft"] is True
    assert not api.fake.comments.get(("acme/app", 12))


@pytest.mark.parametrize("linked", [False, True])
def test_pre_review_publication_requires_the_native_issue_link(pre, api, linked):
    """Control spec 007: the draft's publication is a readiness transition;
    an unlinked worked issue withholds it (the sweep repairs the link)."""
    api.fake.issues[("acme/app", 7)] = {"number": 7, "state": "open", "labels": []}
    if linked:
        api.fake.pulls[("acme/app", 12)]["closes"] = [7]
    job = pre.job(kind="pre_review", issue=7)
    response = pre.complete(job, pre_block())
    pull = api.fake.pulls[("acme/app", 12)]
    assert pull["draft"] is not linked
    assert response.json()["job_state"] == ("succeeded" if linked else "failed")
    assert not any(w["what"] == "link" for w in api.fake.writes)
