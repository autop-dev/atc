"""The configurable implicit-human PR feedback gate (spec 070 US1)."""

import uuid

import pytest

from atc.flows import spec_defect
from tests.conftest import requires_db
from tests.world import APP, REVIEW_ON, SHA, World

pytestmark = requires_db

REPO = {"id": APP["id"], "full_name": "acme/app", "default_branch": "main"}


def world(api, humans):
    config = REVIEW_ON | {"review": {"feedback": {"humans": humans}}}
    made = World(api, config)
    api.fake.add_pull("acme/app", 12, sha=SHA, ref="feat/x", labels=("autop",))
    return made


def send(api, event, payload):
    """The delivery's recorded intake notes; the HTTP reply only says
    `applied`."""
    delivery = f"delivery-{uuid.uuid4()}"
    response = api.webhook(
        "atc",
        event,
        {"repository": REPO, "sender": {"login": "bob", "type": "User"}, **payload},
        delivery=delivery,
    )
    assert response.status_code == 200, response.text
    with api.db.transaction() as conn:
        return conn.execute(
            "SELECT outcome FROM webhook_deliveries WHERE delivery_id = %s",
            (delivery,),
        ).fetchone()["outcome"]


def jobs(api):
    with api.db.transaction() as conn:
        rows = conn.execute(
            "SELECT kind, packet FROM jobs ORDER BY created_at"
        ).fetchall()
    return [dict(row) for row in rows]


def _pr():
    return {
        "number": 12,
        "state": "open",
        "draft": False,
        "labels": [{"name": "autop"}],
        "head": {"sha": SHA, "ref": "feat/x", "repo": {"full_name": "acme/app"}},
        "base": {"ref": "main"},
    }


def _inline_comment(body="please fix this", comment_id=52):
    return {
        "id": comment_id,
        "body": body,
        "user": {"login": "bob", "type": "User"},
        "author_association": "CONTRIBUTOR",
        "path": "app.py",
        "line": 2,
        "side": "RIGHT",
        "pull_request_url": "https://api.github.test/repos/acme/app/pulls/12",
    }


def _delivery(surface, assoc, body="please fix this", item_id=51):
    user = {"login": "bob", "type": "User"}
    if surface == "conversation":
        return "issue_comment", {
            "action": "created",
            "issue": {"number": 12, "pull_request": {}, "labels": [{"name": "autop"}]},
            "comment": {
                "id": item_id,
                "body": body,
                "user": user,
                "author_association": assoc,
            },
        }
    if surface == "inline":
        return "pull_request_review_comment", {
            "action": "created",
            "comment": _inline_comment(body, item_id) | {"author_association": assoc},
            "pull_request": _pr(),
        }
    return "pull_request_review", {
        "action": "submitted",
        "review": {
            "id": item_id,
            "state": "commented",
            "body": body,
            "user": user,
            "author_association": assoc,
        },
        "pull_request": _pr(),
    }


@pytest.mark.parametrize("surface", ["conversation", "inline", "review"])
@pytest.mark.parametrize("assoc", ["CONTRIBUTOR", "NONE"])
@pytest.mark.parametrize("humans", ["any", "write"])
def test_any_admits_a_contributors_feedback_and_write_refuses_it(
    api, surface, assoc, humans
):
    world(api, humans)
    event, payload = _delivery(surface, assoc)
    if surface == "conversation":
        api.fake.issue_comment_by_id[("acme/app", 51)] = payload["comment"]
    elif surface == "inline":
        api.fake.review_comments[("acme/app", 51)] = payload["comment"]
    else:
        api.fake.reviews[("acme/app", 12)] = [payload["review"]]
    outcome = send(api, event, payload)
    if humans == "any":
        assert jobs(api)[0]["packet"]["source"] == "human"
    else:
        assert "needs write standing" in outcome and jobs(api) == []


def test_none_disables_implicit_feedback_but_not_mentions_or_the_re_arm(api):
    made = world(api, "none")
    api.db.execute(
        "INSERT INTO retry_state (workspace_id, scope, state_key, attempts, evidence) "
        "VALUES (%s, %s, 'prreview-terminal:acme/app#12', 0, %s)",
        (made.workspace_id, made.project, f'{{"head": "{SHA}"}}'),
    )
    event, payload = _delivery("conversation", "MEMBER")
    assert "human feedback disabled" in send(api, event, payload)
    event, payload = _delivery("review", "MEMBER", item_id=52)
    assert "human feedback disabled" in send(api, event, payload)
    assert jobs(api) == []
    with api.db.transaction() as conn:
        assert not conn.execute(
            "SELECT 1 FROM retry_state WHERE state_key = 'prreview-terminal:acme/app#12'"
        ).fetchone()

    event, payload = _delivery("conversation", "MEMBER", "@autop-coder fix it", 53)
    api.fake.issue_comment_by_id[("acme/app", 53)] = payload["comment"]
    send(api, event, payload)
    event, payload = _delivery("conversation", "MEMBER", "@autop-reviewer", 54)
    send(api, event, payload)
    assert {job["kind"] for job in jobs(api)} == {"address_review", "pr_review"}


@pytest.mark.parametrize("mention", ["@autop-coder fix it", "@autop-reviewer"])
def test_any_keeps_the_mention_gates(api, mention):
    world(api, "any")
    event, payload = _delivery("conversation", "CONTRIBUTOR", mention)
    outcome = send(api, event, payload)
    assert "needs write standing" in outcome and jobs(api) == []


def _reviewer_delivery(body, item_id=61):
    review = {
        "id": item_id,
        "state": "changes_requested",
        "body": body,
        "user": {"login": "autop-reviewer[bot]", "type": "Bot"},
        "author_association": "NONE",
    }
    return "pull_request_review", {
        "action": "submitted",
        "review": review,
        "pull_request": _pr(),
    }


def _held_review():
    return {
        "id": 60,
        "state": "CHANGES_REQUESTED",
        "body": f"{spec_defect.MARKER}\n{spec_defect.NOTICE}",
        "user": {"login": "autop-reviewer[bot]", "type": "Bot"},
    }


def test_reviewer_review_with_hold_marker_starts_no_job(api):
    world(api, "any")
    body = f"{spec_defect.MARKER}\n{spec_defect.NOTICE}\n\n- [BLOCKING] bug"
    event, payload = _reviewer_delivery(body)
    api.fake.reviews[("acme/app", 12)] = [payload["review"]]
    outcome = send(api, event, payload)
    assert "spec-defect hold — waiting for a person's decision" in outcome
    assert jobs(api) == []


def test_reviewer_review_without_marker_starts_repair(api):
    world(api, "any")
    body = "- [BLOCKING] app.py:1 — bug (spec: FR-007)"
    event, payload = _reviewer_delivery(body, 62)
    api.fake.reviews[("acme/app", 12)] = [payload["review"]]
    send(api, event, payload)
    assert jobs(api)[0]["packet"]["source"] == "bot"


def test_person_comment_during_hold_starts_repair(api):
    world(api, "any")
    api.fake.reviews[("acme/app", 12)] = [_held_review()]
    event, payload = _delivery("conversation", "MEMBER", "Keep the spec; fix X", 63)
    api.fake.issue_comment_by_id[("acme/app", 63)] = payload["comment"]
    send(api, event, payload)
    packet = jobs(api)[0]["packet"]
    assert packet["source"] == "human" and packet["feedback"] == "Keep the spec; fix X"


def test_person_review_during_hold_starts_repair(api):
    world(api, "any")
    event, payload = _delivery("review", "MEMBER", "Change the spec and fix X", 64)
    api.fake.reviews[("acme/app", 12)] = [_held_review(), payload["review"]]
    send(api, event, payload)
    packet = jobs(api)[0]["packet"]
    assert packet["source"] == "human"
    assert packet["feedback"] == "Change the spec and fix X"
