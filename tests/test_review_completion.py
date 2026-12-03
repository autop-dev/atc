"""The plane half of the address-review completion contract (core 829afa7):
the handled-trigger record and redelivery suppression (ae8fb3d #431,
2b3bc73 #508), the start-failure refund (2e83b2d #438), and the plane-posted
completion hand-off (66ffb7a #501).

Ported expectations: test_receiver.py
`test_completed_reply_only_comment_is_not_queued_again`, test_dispatcher.py
`test_address_review_records_verified_*`,
`test_address_review_completion_continuation_failure_replies_and_hands_off`,
`test_address_review_start_failure_*`, adapted to the report/outbox seam.
"""

from __future__ import annotations

import pytest

from atc.api import runner_v1
from atc.flows.review_completion import HANDOFF_BODY, handled_key
from tests.conftest import requires_db
from tests.world import APP, SHA, World, run

pytestmark = requires_db

REPO = {"id": APP["id"], "full_name": "acme/app", "default_branch": "main"}
HUMAN = {"login": "bob", "type": "User"}


@pytest.fixture(autouse=True)
def fast_poll(monkeypatch):
    monkeypatch.setattr(runner_v1, "CLAIM_POLL_SECONDS", 0.05)


def _comment(comment_id: int = 70, body: str = "please rename x") -> dict:
    return {
        "action": "created",
        "issue": {
            "number": 12,
            "pull_request": {},
            "labels": [{"name": "autop"}],
            "state": "open",
        },
        "comment": {
            "id": comment_id,
            "body": body,
            "user": {"login": "bob"},
            "author_association": "MEMBER",
        },
    }


@pytest.fixture
def pr(api):
    fake = api.fake
    fake.add_pull("acme/app", 12, sha=SHA, ref="feat/issue-3")
    for cid in (70, 71):
        fake.issue_comment_by_id[("acme/app", cid)] = {
            "id": cid,
            "body": "please rename x",
            "user": {"login": "bob"},
            "issue_url": "https://api.github.test/repos/acme/app/issues/12",
        }
    return World(api)


def send(api, payload, delivery):
    r = api.webhook(
        "atc",
        "issue_comment",
        {"repository": REPO, "sender": HUMAN, **payload},
        delivery=delivery,
    )
    assert r.status_code == 200, r.text
    return r.json()["outcome"]


def _claim(world):
    job = world.runner.claim().json()["job"]
    assert job and job["kind"] == "address_review", job
    return job


def _jobs(api) -> int:
    with api.db.transaction() as conn:
        return conn.execute("SELECT count(*) AS n FROM jobs").fetchone()["n"]


def _evidence(world, key):
    with world.api.db.transaction() as conn:
        row = conn.execute(
            "SELECT evidence FROM retry_state WHERE scope = %s AND state_key = %s",
            (world.project, key),
        ).fetchone()
    return dict(row["evidence"] or {}) if row else {}


def test_a_verified_no_change_reply_stops_a_redelivered_comment(pr, api):
    send(api, _comment(), "d1")
    job = _claim(pr)
    assert job["packet"]["trigger_comment_id"] == 70
    outcome = {
        "run": run(True),
        "sha": SHA,
        "consumed": True,
        "completion": {"effect": "reply", "reply_id": "IC_kw5"},
    }
    assert pr.report(job, outcome).json()["job_state"] == "succeeded"
    record = _evidence(pr, handled_key("acme/app", 12, 70, "issue"))
    assert record == {"reply_id": "IC_kw5", "job_id": job["job_id"]}
    before = _jobs(api)
    # A redelivery (GitHub's redeliver, or a new delivery id) is dropped...
    send(api, _comment(), "d2")
    with api.db.transaction() as conn:
        note = conn.execute(
            "SELECT outcome FROM webhook_deliveries WHERE delivery_id = 'd2'"
        ).fetchone()["outcome"]
    assert "review comment 70 already handled" in note
    assert _jobs(api) == before
    # ...but another comment on the same PR still starts its round.
    send(api, _comment(71), "d3")
    assert _jobs(api) == before + 1


@pytest.mark.parametrize(
    "completion",
    [
        {"effect": "pushed", "reply_id": ""},
        {"effect": "reply", "reply_id": ""},
        {"effect": "reply", "reply_id": "1; drop"},
        {"effect": "reply", "reply_id": True},
        "reply",
    ],
)
def test_only_a_verified_reply_id_is_recorded(pr, api, completion):
    send(api, _comment(), "d1")
    job = _claim(pr)
    pr.report(job, {"run": run(True), "sha": SHA, "completion": completion})
    assert _evidence(pr, handled_key("acme/app", 12, 70, "issue")) == {}


def test_a_failed_round_records_nothing_even_with_a_reply_id(pr, api):
    send(api, _comment(), "d1")
    job = _claim(pr)
    outcome = {
        "run": run(False, subtype="completion_missing"),
        "sha": SHA,
        "completion": {"effect": "reply", "reply_id": "5"},
    }
    pr.report(job, outcome, "fail")
    assert _evidence(pr, handled_key("acme/app", 12, 70, "issue")) == {}


def test_a_stale_report_records_nothing(pr, api):
    send(api, _comment(), "d1")
    job = _claim(pr)
    stale = dict(job, epoch=job["epoch"] + 1)
    outcome = {"run": run(True), "completion": {"effect": "reply", "reply_id": "5"}}
    assert pr.report(stale, outcome).status_code == 409
    assert _evidence(pr, handled_key("acme/app", 12, 70, "issue")) == {}


def test_the_record_is_scoped_to_its_project(pr, api):
    """Another tenant's project on the same org never sees the record."""
    send(api, _comment(), "d1")
    job = _claim(pr)
    pr.report(
        job,
        {"run": run(True), "completion": {"effect": "reply", "reply_id": "5"}},
    )
    with api.db.transaction() as conn:
        scopes = {
            r["scope"]
            for r in conn.execute(
                "SELECT scope FROM retry_state WHERE state_key LIKE "
                "'review-comment-handled:%%'"
            ).fetchall()
        }
    assert scopes == {pr.project}


def test_a_failed_resumed_turn_hands_off_with_one_plane_reply(pr, api):
    send(api, _comment(), "d1")
    job = _claim(pr)
    assert pr.counter("review-human:acme/app#12") == 1
    outcome = {
        "run": run(False, subtype="completion_missing", headline="no reply"),
        "sha": SHA,
        "consumed": False,
        "needs_human": True,
        "completion_handoff": True,
        "escalation": {
            "policy_id": "review-response-completion-continuation-failed",
            "reason": "Autop could not observe the required revision or marked "
            "no-change reply after one bounded same-session continuation.",
        },
    }
    r = pr.report(job, outcome, "fail")
    assert r.json()["job_state"] == "needs_human"
    assert pr.counter("review-human:acme/app#12") == 1  # the round keeps its charge
    comments = api.fake.comments[("acme/app", 12)]
    handoffs = [c for c in comments if c["body"].startswith(HANDOFF_BODY)]
    assert len(handoffs) == 1 and handoffs[0]["user"]["login"] == "autop-atc[bot]"
    assert "<!-- autop-review-complete -->" not in HANDOFF_BODY
    assert "NO_CHANGE" not in HANDOFF_BODY
    assert not any("attempt failed" in c["body"] for c in comments)
    labels = {x["name"] for x in api.fake.pulls[("acme/app", 12)]["labels"]}
    assert "needs-human" in labels
    with api.db.transaction() as conn:
        row = conn.execute("SELECT reason FROM escalations").fetchone()
    assert row["reason"] == "review-response-completion-continuation-failed"
    assert _evidence(pr, handled_key("acme/app", 12, 70, "issue")) == {}


@pytest.mark.parametrize("subtype", ["agent_start_failed", "agent_fast_exit"])
def test_two_start_failures_refund_the_attempt(pr, api, subtype):
    """2e83b2d: the renamed subtype refunds; a runner from before the rename
    still reports `agent_fast_exit` and is refunded the same way."""
    send(api, _comment(), "d1")
    job = _claim(pr)
    outcome = {
        "run": run(False, subtype=subtype),
        "sha": SHA,
        "needs_human": True,
        "escalation": {"reason": "Autop started two sessions that exited early."},
    }
    assert pr.report(job, outcome, "fail").json()["job_state"] == "needs_human"
    assert pr.counter("review-human:acme/app#12") == 0
    with api.db.transaction() as conn:
        row = conn.execute("SELECT reason FROM escalations").fetchone()
    assert row["reason"] == "review-response-agent-start-failed"
    assert not any(
        HANDOFF_BODY in c["body"] for c in api.fake.comments[("acme/app", 12)]
    )


def test_conversation_and_inline_ids_never_share_a_record():
    """Separate GitHub id sequences: the same number on the other surface is
    another comment (Autop keys the kind; the core keyed the id alone)."""
    issue = handled_key("acme/app", 12, 70, "issue")
    assert issue != handled_key("acme/app", 12, 70, "review")
    assert issue == handled_key("acme/app", 12, 70, "")  # a packet without a kind


# ── spec 301 (D94): a formal review body is a trigger of its own kind ────────


def _review(review_id: int = 88, body: str = "please rename x") -> dict:
    return {
        "action": "submitted",
        "review": {
            "id": review_id,
            "state": "commented",
            "body": body,
            "user": {"login": "bob", "type": "User"},
            "author_association": "MEMBER",
        },
        "pull_request": {
            "number": 12,
            "state": "open",
            "draft": False,
            "labels": [{"name": "autop"}],
            "head": {"sha": SHA, "ref": "feat/issue-3"},
            "base": {"ref": "main"},
        },
    }


def send_review(api, payload, delivery):
    r = api.webhook(
        "atc",
        "pull_request_review",
        {"repository": REPO, "sender": HUMAN, **payload},
        delivery=delivery,
    )
    assert r.status_code == 200, r.text
    return r.json()["outcome"]


@pytest.fixture
def reviewed(pr, api):
    api.fake.reviews[("acme/app", 12)] = [
        {
            "id": 88,
            "body": "please rename x",
            "state": "COMMENTED",
            "user": {"login": "bob"},
        }
    ]
    return pr


def test_a_review_body_no_change_reply_is_recorded_by_review_kind(reviewed, api):
    """Spec 301 (core 7e4261d): the review round's verified reply is keyed
    `pull_request_review:<id>` — never the inline (`review`) or
    conversation (`issue`) key of the same raw id."""
    send_review(api, _review(), "r1")
    job = _claim(reviewed)
    assert job["packet"]["review_id"] == 88
    assert job["packet"]["trigger_comment_id"] is None
    outcome = {
        "run": run(True),
        "sha": SHA,
        "consumed": True,
        "completion": {"effect": "reply", "reply_id": "IC_kw9"},
    }
    assert reviewed.report(job, outcome).json()["job_state"] == "succeeded"
    key = handled_key("acme/app", 12, 88, "pull_request_review")
    assert _evidence(reviewed, key) == {"reply_id": "IC_kw9", "job_id": job["job_id"]}
    for kind in ("issue", "review"):
        assert _evidence(reviewed, handled_key("acme/app", 12, 88, kind)) == {}


def test_the_review_record_alone_stops_a_redelivered_review(reviewed, api):
    """The handled record suppresses a redelivery by itself, even without
    the consumed-feedback row (a review-body mention never consumes, D86)."""
    from atc.flows.outcomes import consumed_key

    send_review(api, _review(), "r1")
    job = _claim(reviewed)
    reviewed.report(
        job,
        {
            "run": run(True),
            "sha": SHA,
            "completion": {"effect": "reply", "reply_id": "IC_kw9"},
        },
    )
    with api.db.transaction() as conn:
        conn.execute(
            "DELETE FROM retry_state WHERE state_key = %s",
            (consumed_key("acme/app", 12, 88),),
        )
    before = _jobs(api)
    send_review(api, _review(), "r2")
    with api.db.transaction() as conn:
        note = conn.execute(
            "SELECT outcome FROM webhook_deliveries WHERE delivery_id = 'r2'"
        ).fetchone()["outcome"]
    assert "review 88 already handled" in note
    assert _jobs(api) == before


def test_a_review_record_never_stops_a_comment_with_the_same_raw_id(reviewed, api):
    api.fake.issue_comment_by_id[("acme/app", 88)] = {
        "id": 88,
        "body": "please rename x",
        "user": {"login": "bob"},
        "issue_url": "https://api.github.test/repos/acme/app/issues/12",
    }
    send_review(api, _review(), "r1")
    job = _claim(reviewed)
    reviewed.report(
        job,
        {"run": run(True), "completion": {"effect": "reply", "reply_id": "5"}},
    )
    before = _jobs(api)
    send(api, _comment(88), "c1")
    assert _jobs(api) == before + 1


def test_review_and_comment_kinds_never_share_a_record():
    review = handled_key("acme/app", 12, 70, "pull_request_review")
    assert review not in {
        handled_key("acme/app", 12, 70, "issue"),
        handled_key("acme/app", 12, 70, "review"),
    }
