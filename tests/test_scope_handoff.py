"""Scope hand-off (control spec 072): an `address_issue_comment` run that
changed the issue body reaches the issue's open `feat/issue-N` PR as an
`address_review` triggered by the human's issue comment.

The case it answers: example-co/admin-web#267 — a maintainer's comment
widened the scope, the reply-only job recorded it in the body and noted it on
PR #270, and nothing ran until a second, explicit `@autop-coder` mention.
"""

from __future__ import annotations

import pytest

from atc.flows import followups, scope_handoff
from tests.conftest import requires_db
from tests.test_intake import issue, jobs
from tests.world import APP, SHA, World, run

pytestmark = requires_db

COMMENT = 501
REQUEST = "By default only return the limited lanes."
SCOPE_KEY = f"address_review:{APP['id']}#12:scope:{COMMENT}"


@pytest.fixture
def world(api):
    return World(api)


def _github(api, *, body="x", pr_labels=("autop",), pr=True):
    fake = api.fake
    fake.issues[("acme/app", 7)] = issue(body=body)
    fake.issue_comment_by_id[("acme/app", COMMENT)] = {
        "id": COMMENT,
        "body": REQUEST,
        "user": {"login": "example-user", "type": "User"},
        "issue_url": "https://api.github.test/repos/acme/app/issues/7",
    }
    if pr:
        fake.add_pull("acme/app", 12, sha=SHA, ref="feat/issue-7", labels=pr_labels)
    return fake


def _answered(world, api, *, edit=True, ok=True, meanwhile=None, **over):
    """Queue the reply-only job, claim it, let the 'agent' edit the body (or
    not), report, and drain the outbox (the enqueue runs there). `meanwhile`
    queues other work while the reply-only job runs."""
    fake = _github(api, **over)
    created = world.create("address_issue_comment", issue=7, comment_id=COMMENT)
    claimed = world.runner.claim().json()["job"]
    assert claimed and claimed["job_id"] == created["id"], claimed
    if meanwhile:
        meanwhile()
    if edit:
        fake.issues[("acme/app", 7)]["body"] = "x\n\n- `limited` filter, default on"
    world.report(claimed, {"run": run(ok)})
    world.run_actions()
    return claimed


def test_the_reply_only_job_records_the_body_digest(world, api):
    _github(api, body="the scope")
    world.create("address_issue_comment", issue=7, comment_id=COMMENT)
    (job,) = jobs(api, "address_issue_comment")
    packet = job["packet"]
    assert packet[scope_handoff.BODY_DIGEST] == scope_handoff.digest("the scope")
    assert packet["comment_id"] == COMMENT


def test_a_changed_body_queues_the_prs_update(world, api):
    _answered(world, api)
    (job,) = jobs(api, "address_review")
    packet = job["packet"]
    assert job["target"] == "acme/app#12" and job["state"] == "queued"
    assert packet["pr"] == 12 and packet["branch"] == "feat/issue-7"
    # The human's issue comment is the trigger: reactions and the counter
    # follow the person who asked, as for a comment on the PR.
    assert packet["source"] == "human"
    assert packet["trigger_comment_id"] == COMMENT
    assert packet["scope_issue"] == 7
    feedback = packet["feedback"]
    assert feedback.startswith("- [BLOCKING] Scope change on issue #7")
    assert "gh issue view 7 --repo acme/app" in feedback
    assert f"> {REQUEST}" in feedback
    with api.db.transaction() as conn:
        key = conn.execute(
            "SELECT idempotency_key FROM jobs WHERE kind = 'address_review'"
        ).fetchone()["idempotency_key"]
    assert key == SCOPE_KEY


def test_an_unchanged_body_queues_nothing(world, api):
    _answered(world, api, edit=False)
    assert jobs(api, "address_review") == []


def test_a_failed_run_plans_no_hand_off(world, api):
    claimed = _answered(world, api, ok=False)
    assert jobs(api, "address_review") == []
    kinds = [a["kind"] for a in world.actions(claimed["job_id"])]
    assert "enqueue" not in kinds


def test_without_an_open_pr_the_implement_run_reads_the_body(world, api):
    _answered(world, api, pr=False)
    assert jobs(api, "address_review") == []


@pytest.mark.parametrize("labels", [(), ("autop", "needs-human")])
def test_a_foreign_or_held_pr_is_left_to_a_person(world, api, labels):
    _answered(world, api, pr_labels=labels)
    assert jobs(api, "address_review") == []


@pytest.mark.parametrize("holder", ["implement", "issue_mention"])
def test_a_live_job_that_reads_the_body_holds_the_hand_off(world, api, holder):
    """An implement or coder mention on `feat/issue-7` reads the new body
    itself; a second agent on the branch would duplicate its work."""
    mention = 502

    def queue_holder():
        fake = api.fake
        fake.issues[("acme/app", 7)]["labels"] = [{"name": "P1"}]
        fake.issue_comment_by_id[("acme/app", mention)] = {
            "id": mention,
            "body": "@autop-coder add the filter",
            "user": {"login": "example-user", "type": "User"},
            "issue_url": "https://api.github.test/repos/acme/app/issues/7",
        }
        spec = {"kind": holder, "repo_id": APP["id"], "number": 7, "priority": "P1"}
        if holder == "issue_mention":
            spec["comment_id"] = mention
        services = api.app.state.services
        assert followups.enqueue(services, world.workspace_id, world.project, spec)

    _answered(world, api, meanwhile=queue_holder)
    assert [j["state"] for j in jobs(api, holder)] == ["queued"]
    assert jobs(api, "address_review") == []


def test_a_closed_issue_is_not_handed_off(world, api):
    fake = _github(api)
    world.create("address_issue_comment", issue=7, comment_id=COMMENT)
    claimed = world.runner.claim().json()["job"]
    fake.issues[("acme/app", 7)].update(body="changed", state="closed")
    world.report(claimed, {"run": run(True)})
    world.run_actions()
    assert jobs(api, "address_review") == []


def test_a_legacy_packet_without_the_digest_plans_nothing():
    class _Plan:
        items: list = []

        def add(self, *a, **kw):  # pragma: no cover - must not be called
            raise AssertionError("planned")

    class _Job:
        packet = {"issue": 7, "comment_id": COMMENT}
        repo_id, number = APP["id"], 7

    scope_handoff.settle(_Plan(), _Job())
