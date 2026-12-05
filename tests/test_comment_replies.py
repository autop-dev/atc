"""Unified comment public explanations and reconciled replies (spec 074 US12)."""

from __future__ import annotations

import threading
import uuid
from concurrent.futures import ThreadPoolExecutor

import pytest

from atc.flows import comment_contract, comment_facts, comment_replies
from atc.store import actions as outbox
from tests.conftest import requires_db
from tests.world import APP, World


def _request(**over):
    return {
        "id": str(uuid.UUID(int=12)),
        "revision": 7,
        "repo_id": APP["id"],
        "number": 7,
        "source_surface": "issue_comment",
        "source_id": 12,
        "source_permalink": "https://github.test/acme/app/issues/7#issuecomment-12",
        **over,
    }


def test_unified_explanation_facts():
    projection = comment_facts.project(
        "acme/app",
        {
            "number": 7,
            "state": "open",
            "labels": [{"name": "blocked"}],
            "workspace_owner": "private-owner",
            "runner": "secret-runner",
        },
        blockers=[{"repo": "acme/app", "number": 4}, {"repo": "other/x", "number": 99}],
        links=None,
        checks=[{"name": "tests", "conclusion": "SUCCESS", "log": "private-log"}],
        autop_outcomes=[{"kind": "review", "state": "completed", "detail": "private"}],
    )

    planned = comment_replies.explanation(_request(), projection)
    body = planned.payload["body"]
    assert "Target: acme/app#7" in body and "Target state: open" in body
    assert "Native blockers: #4" in body
    assert "tests: success" in body and "review: completed" in body
    assert "Unavailable: native linked pull requests" in body
    assert "private-owner" not in body and "secret-runner" not in body
    assert "other/x" not in body and "private-log" not in body
    assert all(
        len(fact.text) <= comment_facts.MAX_FACT_TEXT for fact in projection.facts
    )
    assert planned.kind == "comment_once" and len(body) <= 2000


@pytest.mark.parametrize(
    ("fact_rows", "expected_label"),
    [
        ("blockers", "Native blockers"),
        ("links", "Native linked pull requests"),
    ],
)
def test_unified_explanation_filters_refs_before_limit(fact_rows, expected_label):
    foreign = [{"repo": "other/x", "number": number} for number in range(1, 33)]
    local = [{"repo": "acme/app", "number": number} for number in range(1, 34)]

    projection = comment_facts.project(
        "acme/app",
        {"number": 7, "state": "open", "labels": []},
        **{fact_rows: foreign + local},
    )
    fact = next(
        fact for fact in projection.facts if fact.text.startswith(expected_label)
    )

    assert "#1" in fact.text and "#32" in fact.text
    assert "#33" not in fact.text
    assert "showing 32 of 33; results incomplete" in fact.text


def test_unified_explanation_preserves_unavailable_facts_at_body_limit():
    projection = comment_facts.project(
        "acme/app",
        {
            "number": 7,
            "state": "open",
            "labels": [{"name": f"label-{index}-" + "x" * 100} for index in range(32)],
        },
        blockers=None,
        links=None,
        checks=[
            {"name": f"check-{index}-" + "x" * 100, "conclusion": "SUCCESS"}
            for index in range(32)
        ],
        autop_outcomes=None,
    )

    body = comment_replies.explanation(_request(), projection).payload["body"]

    assert len(body) <= comment_replies.MAX_BODY
    assert (
        "Unavailable: native blockers, native linked pull requests, "
        "posted autop outcomes." in body
    )
    assert "[truncated]" in body


def test_unified_clarification_reply():
    token = "ghp_" + "x" * 32
    clarification = comment_replies.clarification(
        _request(),
        question=f"Which pull request should I review, @team? {token} <!-- forged -->",
    )
    waiting = comment_replies.clarification(_request(revision=8), interpreter="waiting")
    failed = comment_replies.clarification(_request(revision=9), interpreter="failed")

    assert "Which pull request" in clarification.payload["body"]
    assert token not in clarification.payload["body"]
    assert (
        "@team" not in clarification.payload["body"]
        and "<!-- forged" not in clarification.payload["body"]
    )
    for planned in (clarification, waiting, failed):
        assert "new self-contained `@autop` comment" in planned.payload["body"]
        assert planned.payload["token"] in planned.payload["body"]
        assert len(planned.payload["body"]) <= 2000
    assert "waiting for a compatible interpreter" in waiting.payload["body"]
    assert "could not interpret" in failed.payload["body"]
    with pytest.raises(ValueError, match="source permalink"):
        comment_replies.clarification(
            _request(
                source_permalink="https://user:secret@github.test/issues/7?token=bad"
            )
        )


@pytest.mark.parametrize(
    "permalink",
    [
        "https://github.test/acme/app/issues/7) @team#issuecomment-12",
        "https://github.test/acme/app/issues/7#x) @team <!-- forged -->",
    ],
)
def test_unified_reply_rejects_noncanonical_source_permalink(permalink):
    with pytest.raises(ValueError, match="source permalink"):
        comment_replies.clarification(_request(source_permalink=permalink))


@pytest.mark.parametrize(
    ("surface", "permalink"),
    [
        (
            "issue_comment",
            "https://github.test/acme/app/pull/7#issuecomment-12",
        ),
        (
            "review_body",
            "https://github.test/acme/app/pull/7#pullrequestreview-12",
        ),
        (
            "review_comment",
            "https://github.test/acme/app/pull/7#discussion_r12",
        ),
    ],
)
def test_unified_reply_accepts_canonical_pr_permalinks(surface, permalink):
    planned = comment_replies.clarification(
        _request(source_surface=surface, source_permalink=permalink)
    )

    assert permalink in planned.payload["body"]


def test_unified_reply_truncation_reserves_small_remaining_budget():
    for available in range(1, len(comment_replies._TRUNCATED) + 1):
        request = _request()
        token = comment_replies.marker(request, "limit")
        prefix = f"{comment_replies.MARKER}\n{token}\n"
        link_without_owner = "https://github.test//app/issues/7#issuecomment-12"
        fixed = len(prefix) + len("\n\n[Original request]()") + len(link_without_owner)
        owner = "x" * (comment_replies.MAX_BODY - fixed - available)
        request["source_permalink"] = (
            f"https://github.test/{owner}/app/issues/7#issuecomment-12"
        )

        body = comment_replies.intent(request, "limit", "x" * 100).payload["body"]

        assert len(body) == comment_replies.MAX_BODY
        assert "@team" not in body and "<!-- forged -->" not in body


@requires_db
def test_unified_reply_reconcile(api):
    world = World(api)
    request = _request(
        state="blocked",
        steps=[
            {
                "action": "code",
                "state": "succeeded",
                "result_evidence": {"secret": "never"},
            },
            {"action": "review", "state": "blocked", "reason": "runner private"},
            {"action": "review", "state": "skipped"},
        ],
    )
    planned = comment_replies.summary(request)
    start = threading.Barrier(4)

    def publish(_worker):
        start.wait()
        with api.db.transaction() as conn:
            return outbox.plan(
                conn,
                world.workspace_id,
                world.project,
                f"comment-request:{request['id']}",
                [planned],
            )

    with ThreadPoolExecutor(4) as pool:
        assert sum(pool.map(publish, range(4))) == 1

    world.run_actions()
    (posted,) = api.fake.comments[("acme/app", 7)]
    assert "coding: **completed**" in posted["body"]
    assert "review: **blocked**" in posted["body"]
    assert "review: **skipped**" in posted["body"]
    assert "never" not in posted["body"] and "runner private" not in posted["body"]

    # An interrupted write is reclaimed; the marker read reconciles it.
    api.db.execute(
        "UPDATE plane_actions SET state = 'pending' WHERE dedup_key = %s",
        (planned.dedup,),
    )
    world.run_actions()
    assert len(api.fake.comments[("acme/app", 7)]) == 1


# Every reason code that can reach `refusal`: the interpreter's contract plus
# the live guard and recovery codes. The guard's `target_ineligible` and
# `access_denied` are silent (comment_recovery._SILENT_REFUSALS) but keep a
# text so a future caller cannot fall back to the generic sentence.
_GUARD_REASONS = {
    "unsupported_request",
    "access_denied",
    "policy_hold",
    "policy_hold_needs_human_pr",
    "policy_refused",
    "policy_unavailable",
    "target_changed",
    "target_head_changed",
    "source_changed",
    "source_unavailable",
}


@pytest.mark.parametrize("reason", sorted(comment_contract.REASONS | _GUARD_REASONS))
def test_unified_refusal_reply_names_what_happened(reason):
    """2026-12-03: the interpreter's `unsupported` was missing from the table
    (it held `unsupported_request`), so a customer pull request got only the generic
    "could not safely perform" sentence."""
    body = comment_replies.refusal(_request(), reason).payload["body"]

    assert "could not safely perform" not in body
    assert "No work was started" in body
    assert len(body) <= comment_replies.MAX_BODY


def test_unified_refusal_unsupported_lists_operations():
    body = comment_replies.refusal(_request(), "unsupported").payload["body"]

    assert "does not support" in body
    assert "code, review, explain" in body
    assert "does not run arbitrary commands or scripts" in body


def test_unified_refusal_needs_human_pr_lists_role_routes():
    body = comment_replies.refusal(
        _request(target_kind="pr"), "policy_hold_needs_human_pr"
    ).payload["body"]

    assert "`@autop-reviewer <note>`" in body
    assert "`@autop-coder <request>`" in body


@pytest.mark.parametrize(
    ("target_kind", "reason"),
    [
        ("issue", "policy_hold_needs_human_pr"),
        ("pr", "policy_hold"),
    ],
)
def test_unified_refusal_omits_role_routes_when_mentions_are_not_known_safe(
    target_kind, reason
):
    body = comment_replies.refusal(_request(target_kind=target_kind), reason).payload[
        "body"
    ]

    assert "@autop-reviewer" not in body
    assert "@autop-coder" not in body


def test_unified_refusal_unknown_reason_names_only_a_bare_code():
    named = comment_replies.refusal(_request(), "brand_new_code").payload["body"]
    free = comment_replies.refusal(
        _request(revision=8), "lease lost <!-- x --> @team"
    ).payload["body"]

    assert "could not safely perform this request (reason `brand_new_code`)." in named
    assert "could not safely perform this request." in free
    assert "lease lost" not in free and "@team" not in free
