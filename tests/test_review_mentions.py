"""`@autop-coder` in a formal review body or an inline diff comment (core
f10f526, #415 spec 298 US1): one bounded coder round carrying that surface's
anchor, with the conversation mention's safety rules.

Ported from the core's tests/test_coder_mention.py (inline / review-body
routing, reviewer-bot fall-through, untrusted and loop-guarded silence) and
test_dispatcher.py (`test_queued_review_body_mention_keeps_review_identity_
and_inline_anchor`, `test_address_review_review_body_mention_posts_failure_
notice_without_reaction`, `test_address_review_mention_uses_the_review_
surface_focus_and_reaction`), adapted to webhook intake → plane-built packet
→ runner report → outbox.
"""

from __future__ import annotations

import pytest

from atc.api import runner_v1
from tests.conftest import requires_db
from tests.world import APP, SHA, World, run

pytestmark = requires_db

REPO = {"id": APP["id"], "full_name": "acme/app", "default_branch": "main"}
MENTION = "@autop-coder rename this helper"
HUNK = "@@ -39,3 +39,3 @@\n-old\n+new"


@pytest.fixture(autouse=True)
def fast_poll(monkeypatch):
    monkeypatch.setattr(runner_v1, "CLAIM_POLL_SECONDS", 0.05)


@pytest.fixture
def world(api):
    return World(api)


def send(api, event, payload, **kw):
    r = api.webhook(
        "atc",
        event,
        {"repository": REPO, "sender": {"login": "bob", "type": "User"}, **payload},
        **kw,
    )
    assert r.status_code == 200, r.text
    return r.json()["outcome"]


def jobs(api, kind="address_review"):
    with api.db.transaction() as conn:
        rows = conn.execute(
            "SELECT id, kind, state, packet, idempotency_key FROM jobs "
            "WHERE kind = %s ORDER BY created_at",
            (kind,),
        ).fetchall()
    return [dict(r) for r in rows]


def _pr(labels=()):
    return {
        "number": 12,
        "state": "open",
        "labels": [{"name": n} for n in labels],
        "head": {"sha": SHA, "ref": "feat/x", "repo": {"full_name": "acme/app"}},
        "base": {"ref": "main"},
    }


def _inline_comment(body=MENTION, *, login="bob", comment_id=99, **extra):
    return {
        "id": comment_id,
        "body": body,
        "user": {"login": login, "type": "Bot" if login.endswith("]") else "User"},
        "path": "app.py",
        "line": 41,
        "original_line": 40,
        "start_line": 39,
        "original_start_line": 38,
        "side": "RIGHT",
        "in_reply_to_id": 98,
        "diff_hunk": HUNK,
        "pull_request_url": "https://api.github.test/repos/acme/app/pulls/12",
        **extra,
    }


def _inline(body=MENTION, *, assoc="MEMBER", login="bob", labels=(), comment_id=99):
    comment = _inline_comment(body, login=login, comment_id=comment_id)
    return {
        "action": "created",
        "comment": comment | {"author_association": assoc},
        "pull_request": _pr(labels),
    }


def _review_payload(
    body=MENTION, *, assoc="MEMBER", login="bob", labels=(), state="commented"
):
    return {
        "action": "submitted",
        "review": {
            "id": 555,
            "state": state,
            "body": body,
            "user": {
                "login": login,
                "type": "Bot" if login.endswith("]") else "User",
            },
            "author_association": assoc,
        },
        "pull_request": _pr(labels),
    }


@pytest.fixture
def pr(api):
    fake = api.fake
    fake.add_pull("acme/app", 12, sha=SHA, labels=())
    fake.review_comments[("acme/app", 99)] = _inline_comment()
    fake.reviews[("acme/app", 12)] = [
        {
            "id": 555,
            "body": MENTION,
            "state": "COMMENTED",
            "user": {"login": "bob", "type": "User"},
        }
    ]
    return fake


# ── intake ───────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("assoc", ["OWNER", "MEMBER", "COLLABORATOR"])
def test_a_trusted_inline_mention_queues_one_unlabeled_round(world, api, pr, assoc):
    send(api, "pull_request_review_comment", _inline(assoc=assoc))
    (job,) = jobs(api)
    packet = job["packet"]
    assert packet["source"] == "mention" and packet["mention_author"] == "bob"
    assert packet["trigger_comment_id"] == 99
    assert packet["comment_kind"] == "review"
    assert packet["feedback"] == MENTION
    # The durable anchor is the location only; the untrusted hunk lives in
    # the bounded context block (the core's jobs.py split).
    assert packet["anchor"] == {
        "path": "app.py",
        "line": 41,
        "original_line": 40,
        "start_line": 39,
        "original_start_line": 38,
        "side": "RIGHT",
        "in_reply_to_id": 98,
    }
    context = packet["mention_context"]
    assert context.index("--- Instruction") < context.index("--- Focus ---")
    assert context.index("--- Focus ---") < context.index("--- PR ---")
    assert "app.py:39-41 (RIGHT)" in context and "reply to comment 98" in context
    assert f"```diff\n{HUNK}\n```" in context
    # Inline and conversation ids are separate sequences: their keys differ.
    assert job["idempotency_key"].endswith(":mention:inline-99")


def test_a_trusted_review_body_mention_carries_the_review_identity(world, api, pr):
    send(api, "pull_request_review", _review_payload())
    (job,) = jobs(api)
    packet = job["packet"]
    assert packet["source"] == "mention" and packet["mention_author"] == "bob"
    assert packet["comment_kind"] == "pull_request_review"
    assert packet["review_id"] == 555 and packet["state"] == "commented"
    assert packet["trigger_comment_id"] is None
    assert "review 555 (commented)" in packet["mention_context"]
    assert job["idempotency_key"].endswith(":mention:review-555")


def test_the_reviewer_bots_quoted_handle_reaches_its_ordinary_round(world, api, pr):
    """A reviewer bot quoting the coder handle is feedback, never a command."""
    pr.pulls[("acme/app", 12)]["labels"] = [{"name": "autop"}]
    body = "- BLOCKING: ask @autop-coder to rename x"
    pr.reviews[("acme/app", 12)] = [
        {
            "id": 555,
            "body": body,
            "state": "CHANGES_REQUESTED",
            "user": {"login": "autop-reviewer[bot]", "type": "Bot"},
        }
    ]
    send(
        api,
        "pull_request_review",
        _review_payload(
            body,
            login="autop-reviewer[bot]",
            labels=("autop",),
            state="changes_requested",
            assoc="NONE",
        ),
    )
    (job,) = jobs(api)
    assert job["packet"]["source"] == "bot" and job["packet"]["review_id"] == 555


def test_an_untrusted_inline_mention_does_not_fall_through(world, api, pr):
    pr.pulls[("acme/app", 12)]["labels"] = [{"name": "autop"}]
    send(
        api,
        "pull_request_review_comment",
        _inline(assoc="CONTRIBUTOR", labels=("autop",)),
    )
    assert jobs(api) == []
    with api.db.transaction() as conn:
        (row,) = conn.execute(
            "SELECT outcome FROM webhook_deliveries "
            "WHERE event = 'pull_request_review_comment'"
        ).fetchall()
    assert "needs write standing" in row["outcome"]


def test_an_untrusted_review_body_mention_does_not_fall_through(world, api, pr):
    pr.pulls[("acme/app", 12)]["labels"] = [{"name": "autop"}]
    send(
        api,
        "pull_request_review",
        _review_payload(assoc="CONTRIBUTOR", labels=("autop",)),
    )
    assert jobs(api) == []


@pytest.mark.parametrize(
    ("body", "login"),
    [(MENTION, "someone-else[bot]"), (f"<!-- autop -->\n{MENTION}", "bob")],
)
def test_inline_bot_and_marker_mentions_are_silent(world, api, pr, body, login):
    send(api, "pull_request_review_comment", _inline(body, login=login))
    assert jobs(api) == []
    assert not api.fake.comments.get(("acme/app", 12))


def test_an_inline_mention_on_a_closed_pr_is_refused_once(world, api, pr):
    pr.pulls[("acme/app", 12)]["state"] = "closed"
    send(api, "pull_request_review_comment", _inline(), delivery="i1")
    send(api, "pull_request_review", _review_payload(), delivery="r1")
    world.run_actions()
    refusals = [
        c for c in api.fake.comments[("acme/app", 12)] if "mention-refused" in c["body"]
    ]
    # The refusal goes to the PR conversation whichever surface carried it.
    assert len(refusals) == 1 and "reason=closed" in refusals[0]["body"]
    assert jobs(api) == []


def test_a_review_body_mention_leaves_its_handle_free_inline_notes_alone(
    world, api, pr
):
    """The core's inline-delivery interaction: an unlabeled PR ignores a
    handle-free inline note; a labeled one gives it its ordinary round."""
    send(api, "pull_request_review", _review_payload())
    pr.review_comments[("acme/app", 100)] = _inline_comment(
        "handle-free note", comment_id=100
    )
    send(
        api,
        "pull_request_review_comment",
        _inline("handle-free note", comment_id=100),
    )
    assert [j["packet"]["source"] for j in jobs(api)] == ["mention"]
    pr.pulls[("acme/app", 12)]["labels"] = [{"name": "autop"}]
    send(
        api,
        "pull_request_review_comment",
        _inline("handle-free note", comment_id=100, labels=("autop",)),
        delivery="labeled",
    )
    assert [j["packet"]["source"] for j in jobs(api)] == ["mention", "human"]


# ── the round's plane tail ───────────────────────────────────────────────────


def _claim(world):
    claimed = world.runner.claim().json()["job"]
    assert claimed and claimed["kind"] == "address_review", claimed
    return claimed


def test_an_inline_mention_reacts_on_the_inline_comment(world, api, pr):
    send(api, "pull_request_review_comment", _inline())
    job = _claim(world)
    world.run_actions()
    eyes = [r for r in api.fake.reactions if r["content"] == "eyes"]
    assert [r["path"] for r in eyes] == ["/repos/acme/app/pulls/comments/99/reactions"]
    world.report(
        job, {"run": run(False), "sha": SHA, "failure_kind": "agent error"}, "fail"
    )
    world.run_actions()
    assert [r["content"] for r in api.fake.reactions] == ["confused"]
    notices = [
        c for c in api.fake.comments[("acme/app", 12)] if "attempt failed" in c["body"]
    ]
    assert len(notices) == 1


def test_a_review_body_mention_fails_with_a_notice_and_no_reaction(world, api, pr):
    send(api, "pull_request_review", _review_payload())
    job = _claim(world)
    world.report(
        job, {"run": run(False), "sha": SHA, "failure_kind": "agent error"}, "fail"
    )
    world.run_actions()
    assert api.fake.reactions == []
    notices = [
        c for c in api.fake.comments[("acme/app", 12)] if "attempt failed" in c["body"]
    ]
    assert len(notices) == 1 and notices[0]["body"].startswith("<!-- autop -->\n")


def test_a_completed_review_body_mention_never_consumes_the_review(world, api, pr):
    """The core's `review_feedback` split: a mention's review id is its
    identity, not a reviewer-feedback reservation."""
    send(api, "pull_request_review", _review_payload())
    job = _claim(world)
    outcome = {"run": run(True), "sha": SHA, "reaction": "hooray"}
    assert world.report(job, outcome).json()["job_state"] == "succeeded"
    with api.db.transaction() as conn:
        consumed = conn.execute(
            "SELECT 1 FROM retry_state WHERE state_key LIKE 'review-consumed:%'"
        ).fetchone()
    assert consumed is None


# ── a mention on a `needs-human` PR (D94 item 2, the core's order) ───────────


def _conversation(body=MENTION, *, assoc="MEMBER", login="bob", labels=()):
    return {
        "action": "created",
        "issue": {
            "number": 12,
            "pull_request": {},
            "labels": [{"name": n} for n in labels],
            "state": "open",
        },
        "comment": {
            "id": 55,
            "body": body,
            "user": {"login": login, "type": "User"},
            "author_association": assoc,
        },
    }


@pytest.fixture
def held(pr):
    """`pr` labelled `autop` + `needs-human`, with a conversation mention."""
    pr.pulls[("acme/app", 12)]["labels"] = [
        {"name": "autop"},
        {"name": "needs-human"},
    ]
    pr.issue_comment_by_id[("acme/app", 55)] = {
        "id": 55,
        "body": MENTION,
        "user": {"login": "bob"},
        "issue_url": "https://api.github.test/repos/acme/app/issues/12",
    }
    return pr


HELD = ("autop", "needs-human")


@pytest.mark.parametrize(
    ("event", "payload", "key"),
    [
        ("issue_comment", _conversation(labels=HELD), ":mention:55"),
        ("pull_request_review_comment", _inline(labels=HELD), ":mention:inline-99"),
        ("pull_request_review", _review_payload(labels=HELD), ":mention:review-555"),
    ],
)
def test_a_trusted_mention_on_a_needs_human_pr_starts_its_round(
    world, api, held, event, payload, key
):
    """A person typing the mention is explicitly asking for work (D94): the
    `needs-human` hold does not refuse it, and the label stays for a human
    to remove (the core never cleared it either)."""
    send(api, event, payload)
    (job,) = jobs(api)
    assert job["packet"]["source"] == "mention"
    assert job["idempotency_key"].endswith(key)
    claimed = _claim(world)
    outcome = {"run": run(True), "sha": SHA, "reaction": "hooray"}
    assert world.report(claimed, outcome).json()["job_state"] == "succeeded"
    world.run_actions()
    assert {"name": "needs-human"} in api.fake.pulls[("acme/app", 12)]["labels"]


def test_a_mention_round_at_the_human_cap_on_a_held_pr_still_runs(world, api, held):
    """The core: `attempts >= cap and not mention` — a trusted mention
    bypasses both the round cap and the hold that stops it."""
    with api.db.transaction() as conn:
        conn.execute(
            "INSERT INTO retry_state (workspace_id, scope, state_key, attempts) "
            "VALUES (%s, %s, 'review-human:acme/app#12', 5)",
            (world.workspace_id, world.project),
        )
    send(api, "issue_comment", _conversation(labels=HELD))
    claimed = _claim(world)
    assert claimed["packet"]["source"] == "mention"


@pytest.mark.parametrize(
    ("body", "login", "assoc"),
    [
        (MENTION, "bob", "CONTRIBUTOR"),  # no write standing
        (MENTION, "someone-else[bot]", "NONE"),  # a bot's loop
        (f"<!-- autop -->\n{MENTION}", "bob", "MEMBER"),  # our own marker
        ("please rename this helper", "bob", "MEMBER"),  # no mention: the hold
    ],
)
def test_every_other_guard_still_holds_on_a_needs_human_pr(
    world, api, held, body, login, assoc
):
    send(
        api, "issue_comment", _conversation(body, login=login, assoc=assoc, labels=HELD)
    )
    assert jobs(api) == []


def test_a_fork_or_closed_needs_human_pr_is_still_refused(world, api, held):
    held.pulls[("acme/app", 12)]["head"]["repo"] = {"full_name": "stranger/app"}
    send(api, "issue_comment", _conversation(labels=HELD), delivery="f1")
    world.run_actions()
    bodies = [c["body"] for c in api.fake.comments[("acme/app", 12)]]
    assert any("reason=fork" in b for b in bodies)
    assert jobs(api) == []


# ── the `/autop` command (D98) ───────────────────────────────────────────────

COMMAND = "/autop rename this helper"


@pytest.fixture
def commanded(pr):
    """`pr` whose three surfaces carry the `/autop` command, as GitHub
    re-reads them by id."""
    pr.review_comments[("acme/app", 99)] = _inline_comment(COMMAND)
    pr.reviews[("acme/app", 12)][0]["body"] = COMMAND
    pr.issue_comment_by_id[("acme/app", 55)] = {
        "id": 55,
        "body": COMMAND,
        "user": {"login": "bob"},
        "issue_url": "https://api.github.test/repos/acme/app/issues/12",
    }
    return pr


def _surfaces(body=COMMAND, **kw):
    return [
        ("issue_comment", _conversation(body, **kw), ":mention:55"),
        ("pull_request_review_comment", _inline(body, **kw), ":mention:inline-99"),
        ("pull_request_review", _review_payload(body, **kw), ":mention:review-555"),
    ]


@pytest.mark.parametrize(("event", "payload", "key"), _surfaces())
def test_the_autop_command_is_a_mention_on_every_pr_surface(
    world, api, commanded, event, payload, key
):
    send(api, event, payload)
    (job,) = jobs(api)
    packet = job["packet"]
    assert packet["source"] == "mention" and packet["mention_author"] == "bob"
    assert packet["feedback"] == COMMAND
    assert job["idempotency_key"].endswith(key)


@pytest.mark.parametrize(
    "body",
    [
        "please /autop rename this helper",
        "`/autop rename this helper`",
        "```\n/autop rename this helper\n```",
        "> /autop rename this helper",
        "/autopilot rename this helper",
        "/autoplay",
    ],
)
@pytest.mark.parametrize("surface", [0, 1, 2])
def test_a_command_elsewhere_is_not_a_request(world, api, commanded, body, surface):
    """An unlabeled PR: an ordinary comment is ignored, so any job here would
    be a mis-read command."""
    event, payload, _ = _surfaces(body)[surface]
    send(api, event, payload)
    assert jobs(api) == []


@pytest.mark.parametrize(
    ("login", "assoc", "note"),
    [
        ("bob", "CONTRIBUTOR", "coder mention by CONTRIBUTOR"),
        ("other[bot]", "MEMBER", "bot author"),
    ],
)
@pytest.mark.parametrize("surface", [0, 1, 2])
def test_the_command_keeps_the_mentions_trust_rules(
    world, api, commanded, login, assoc, note, surface
):
    commanded.pulls[("acme/app", 12)]["labels"] = [{"name": "autop"}]
    event, payload, _ = _surfaces(login=login, assoc=assoc, labels=("autop",))[surface]
    if event == "issue_comment" and login.endswith("]"):
        payload["comment"]["user"]["type"] = "Bot"
    send(api, event, payload, delivery="t1")
    assert jobs(api) == []
    with api.db.transaction() as conn:
        (row,) = conn.execute(
            "SELECT outcome FROM webhook_deliveries WHERE delivery_id = 't1'"
        ).fetchall()
    assert note in row["outcome"]


def test_the_command_on_a_fork_pr_is_refused_once(world, api, commanded):
    commanded.pulls[("acme/app", 12)]["head"]["repo"] = {"full_name": "x/app"}
    send(api, "issue_comment", _conversation(COMMAND), delivery="c1")
    send(api, "pull_request_review", _review_payload(COMMAND), delivery="c2")
    world.run_actions()
    refusals = [
        c for c in api.fake.comments[("acme/app", 12)] if "mention-refused" in c["body"]
    ]
    assert len(refusals) == 1 and "reason=fork" in refusals[0]["body"]
    assert jobs(api) == []


@pytest.mark.parametrize("body", [COMMAND, "/autop review", MENTION])
def test_a_coder_request_on_a_release_pr_is_refused_once(world, api, commanded, body):
    """mail-web#1452: `/autop review` on a `main` → `production` release
    PR became an address_review whose head was the runner's base-clone branch.
    The head is the default branch, so the request is refused with one reply
    that points at the reviewer instead."""
    pull = commanded.pulls[("acme/app", 12)]
    pull["head"]["ref"] = "main"
    pull["base"]["ref"] = "production"
    send(api, "issue_comment", _conversation(body), delivery="r1")
    send(api, "issue_comment", _conversation(body), delivery="r2")
    world.run_actions()
    refusals = [
        c["body"]
        for c in api.fake.comments[("acme/app", 12)]
        if "mention-refused" in c["body"]
    ]
    assert len(refusals) == 1 and "reason=default_head" in refusals[0]
    assert "`@autop-reviewer`" in refusals[0]
    assert jobs(api) == []
