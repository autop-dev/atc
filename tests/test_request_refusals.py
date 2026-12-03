"""Visible, one-time replies for refused human requests on pull requests."""

from __future__ import annotations

import re

import pytest

from atc.db import Rejected
from atc.flows.outcomes import MARKER
from tests.conftest import requires_db
from tests.test_review_mentions import (
    COMMAND,
    _conversation,
    _inline,
    _inline_comment,
    _review_payload,
    jobs,
    send,
)
from tests.world import SHA, World

pytestmark = requires_db

SPEC_ERROR = (
    f"Spec: stranger/specs@{'d' * 40}:specs/058-refused-request-reply/"
    "spec.md#user-story-1"
)


@pytest.fixture
def world(api):
    return World(api)


@pytest.fixture
def refused(world, api):
    fake = api.fake
    fake.issues[("acme/app", 7)] = {
        "number": 7,
        "body": SPEC_ERROR,
        "labels": [],
        "state": "open",
    }
    fake.add_pull("acme/app", 12, sha=SHA, labels=("autop",), body="Closes #7")
    fake.issue_comment_by_id[("acme/app", 55)] = {
        "id": 55,
        "body": COMMAND,
        "user": {"login": "bob", "type": "User"},
        "issue_url": "https://api.github.test/repos/acme/app/issues/12",
    }
    fake.review_comments[("acme/app", 99)] = _inline_comment(
        "Please rename this helper."
    )
    fake.reviews[("acme/app", 12)] = [
        {
            "id": 555,
            "body": "Please rename this helper.",
            "state": "COMMENTED",
            "user": {"login": "bob", "type": "User"},
        }
    ]
    return world


def _request_comments(api):
    return [
        comment
        for comment in api.fake.comments.get(("acme/app", 12), [])
        if "autop-request-refused" in comment["body"]
    ]


def _actions(api):
    with api.db.transaction() as conn:
        return [
            dict(row)
            for row in conn.execute(
                "SELECT dedup_key, kind, payload FROM plane_actions "
                "WHERE dedup_key LIKE 'request-refused:%' ORDER BY id"
            ).fetchall()
        ]


def _outcome(api, delivery):
    with api.db.transaction() as conn:
        return conn.execute(
            "SELECT outcome FROM webhook_deliveries WHERE delivery_id = %s",
            (delivery,),
        ).fetchone()["outcome"]


def test_a_refused_command_replies_once_on_the_pr(world, api, refused):
    send(api, "issue_comment", _conversation(COMMAND, labels=("autop",)), delivery="s1")
    outcome = _outcome(api, "s1")
    assert jobs(api) == []
    assert "address_review refused" in outcome and "replied" in outcome
    world.run_actions()
    (reply,) = _request_comments(api)
    body = reply["body"]
    assert MARKER in body
    assert "<!-- autop-request-refused trigger=comment-55 -->" in body
    assert "by bob" in body and "@bob" not in body
    assert "https://github.com/acme/app/pull/12#issuecomment-55" in body
    assert "not this project's control repo" in body
    assert "@autop-coder" in body


@pytest.mark.parametrize(
    ("event", "payload", "trigger", "fragment"),
    [
        (
            "issue_comment",
            _conversation("Please rename this helper.", labels=("autop",)),
            "comment-55",
            "#issuecomment-55",
        ),
        (
            "pull_request_review_comment",
            _inline("Please rename this helper.", labels=("autop",)),
            "inline-99",
            "#discussion_r99",
        ),
        (
            "pull_request_review",
            _review_payload("Please rename this helper.", labels=("autop",)),
            "review-555",
            "#pullrequestreview-555",
        ),
    ],
)
def test_refused_human_feedback_replies_with_its_trigger(
    world, api, refused, event, payload, trigger, fragment
):
    delivery = f"feedback-{trigger}"
    send(api, event, payload, delivery=delivery)
    outcome = _outcome(api, delivery)
    assert "address_review refused" in outcome and "replied" in outcome
    assert jobs(api) == []
    world.run_actions()
    (reply,) = _request_comments(api)
    assert f"trigger={trigger}" in reply["body"]
    assert f"https://github.com/acme/app/pull/12{fragment}" in reply["body"]


def test_redelivery_posts_no_second_reply(world, api, refused):
    payload = _conversation(COMMAND, labels=("autop",))
    send(api, "issue_comment", payload, delivery="first")
    world.run_actions()
    assert len(_actions(api)) == 1
    assert len(_request_comments(api)) == 1
    send(api, "issue_comment", payload, delivery="first")
    send(api, "issue_comment", payload, delivery="second")
    actions = _actions(api)
    assert [a["dedup_key"] for a in actions] == ["request-refused:8801#12:comment-55"]
    world.run_actions()
    assert len(_request_comments(api)) == 1


def test_the_reply_never_triggers_a_job(world, api, refused):
    send(api, "issue_comment", _conversation(COMMAND, labels=("autop",)))
    world.run_actions()
    body = _request_comments(api)[0]["body"]
    before = len(_actions(api))
    send(
        api,
        "issue_comment",
        _conversation(body, login="autop-atc[bot]", assoc="NONE", labels=("autop",)),
        delivery="reply",
    )
    outcome = _outcome(api, "reply")
    assert "bot author" in outcome or "marker" in outcome
    assert jobs(api) == []
    assert len(_actions(api)) == before


def test_bot_rounds_and_suggestions_get_no_reply(world, api, refused):
    body = "- SHOULD: simplify the helper"
    api.fake.reviews[("acme/app", 12)] = [
        {
            "id": 555,
            "body": body,
            "state": "COMMENTED",
            "user": {"login": "autop-reviewer[bot]", "type": "Bot"},
        }
    ]
    send(
        api,
        "pull_request_review",
        _review_payload(
            body,
            login="autop-reviewer[bot]",
            assoc="NONE",
            labels=("autop",),
        ),
        delivery="bot-review",
    )
    outcome = _outcome(api, "bot-review")
    assert "address_review refused" in outcome
    suggestion = _inline(
        "```suggestion\nnew_name\n```",
        login="copilot[bot]",
        assoc="NONE",
        labels=("autop",),
        comment_id=101,
    )
    send(api, "pull_request_review_comment", suggestion, delivery="bot-suggestion")
    outcome = _outcome(api, "bot-suggestion")
    assert "bot author" in outcome
    assert _actions(api) == []


@pytest.mark.parametrize("case", ["held", "closed", "vanished", "misrouted"])
def test_held_closed_or_vanished_triggers_stay_silent(world, api, refused, case):
    event = "issue_comment"
    payload = _conversation("Please rename this helper.", labels=("autop",))
    if case == "held":
        api.fake.pulls[("acme/app", 12)]["labels"].append({"name": "needs-human"})
    elif case == "closed":
        api.fake.pulls[("acme/app", 12)]["state"] = "closed"
    elif case == "vanished":
        del api.fake.issue_comment_by_id[("acme/app", 55)]
    else:
        api.fake.review_comments[("acme/app", 99)].update(
            body=COMMAND,
            pull_request_url="https://api.github.test/repos/acme/app/pulls/13",
        )
        event = "pull_request_review_comment"
        payload = _inline(COMMAND, labels=("autop",))
    delivery = f"silent-{case}"
    send(api, event, payload, delivery=delivery)
    outcome = _outcome(api, delivery)
    assert "address_review refused" in outcome
    assert "refused silently" in outcome
    assert jobs(api) == [] and _actions(api) == []


def test_unrelated_does_not_exist_refusal_replies(world, api, refused, monkeypatch):
    def reject(*args, **kwargs):
        raise Rejected("the pinned spec revision does not exist")

    monkeypatch.setattr("atc.flows.followups.build", reject)
    send(
        api,
        "issue_comment",
        _conversation("Please rename this helper.", labels=("autop",)),
        delivery="missing-spec",
    )
    outcome = _outcome(api, "missing-spec")
    assert "replied" in outcome and "refused silently" not in outcome
    assert jobs(api) == [] and len(_actions(api)) == 1
    world.run_actions()
    assert "pinned spec revision does not exist" in _request_comments(api)[0]["body"]


def test_the_reason_is_redacted_and_clipped(world, api, refused, monkeypatch):
    secret = "ghs_" + "x" * 30
    reason = f"cannot use https://example.test/x?access_token={secret} " + "z" * 2000

    def reject(*args, **kwargs):
        raise Rejected(reason)

    monkeypatch.setattr("atc.flows.followups.build", reject)
    send(
        api,
        "issue_comment",
        _conversation("Please rename this helper.", labels=("autop",)),
    )
    world.run_actions()
    body = _request_comments(api)[0]["body"]
    assert secret not in body and "?access_token=" not in body
    match = re.search(r"was not started: (.*) Fix the cause", body, re.DOTALL)
    assert match and len(match.group(1)) <= 500


@pytest.mark.parametrize("case", ["fork", "reviewer", "route"])
def test_fork_reviewer_and_route_refusals_reply(world, api, refused, monkeypatch, case):
    expected = {
        "fork": "head lives in a fork",
        "reviewer": "Reviewer is not installed",
        "route": "address_review route refused by policy",
    }[case]
    if case == "fork":
        api.fake.pulls[("acme/app", 12)]["head"]["repo"] = {"full_name": "someone/app"}
    elif case == "reviewer":
        api.db.execute(
            "DELETE FROM installation_repos WHERE installation_id = 8812 "
            "AND repo_id = 8801"
        )
    else:
        from atc import routing

        api.fake.issues[("acme/app", 7)]["body"] = "No pinned spec."
        original = routing.flow_route

        def refuse(config, flow):
            if flow == "address_review":
                raise Rejected("address_review route refused by policy")
            return original(config, flow)

        monkeypatch.setattr(routing, "flow_route", refuse)
    delivery = f"reply-{case}"
    send(
        api,
        "issue_comment",
        _conversation("Please rename this helper.", labels=("autop",)),
        delivery=delivery,
    )
    outcome = _outcome(api, delivery)
    assert "replied" in outcome and jobs(api) == []
    world.run_actions()
    assert expected in _request_comments(api)[0]["body"]
