"""`@autop-coder` on a plain issue: the `issue_mention` job kind (core
f10f526, #414 / spec 298 US2; D86).

Ported from the core's tests/test_issue_coder_mention.py (trusted mentions
queue before the label gates, holds bypassed without label writes, untrusted
mentions consumed, one closed-issue refusal, redeliveries deduplicated) and
test_dispatcher.py (`test_issue_mention_runs_the_implement_contract_and_
completes_on_reply`, `…_failure_preserves_work_and_posts_a_marker_notice`,
`…_labels_and_publishes_a_new_branch_pr_without_issue_writes`,
`…_labels_and_publishes_an_advanced_existing_branch_pr`,
`test_unhandled_issue_mention_escalates_the_issue_not_a_pr`), adapted to
webhook intake → plane-built packet → protocol-4 claim → runner report →
outbox. Autop additions: the D85 epic hold, the protocol gate, one live
implement-or-mention per issue, lease-loss reconciliation.
"""

from __future__ import annotations

import pytest

from atc.api import runner_v1
from atc.flows import reconcile
from atc.protocol import PROTOCOL_MAX
from atc.store import counters
from tests.conftest import requires_db
from tests.test_intake import issue, jobs, send
from tests.world import APP, SHA, World, run

pytestmark = requires_db

MENTION = "@autop-coder implement this"
P4 = {"protocol_min": 1, "protocol_max": PROTOCOL_MAX}
KEY = f"issue_mention:{APP['id']}#7:4242"
EPIC = {
    "number": 40,
    "state": "open",
    "labels": [{"name": "epic"}, {"name": "human-task"}],
    "repository_url": "https://api.github.test/repos/acme/app",
    "body": "Integration branch: `epic/x`",
}
PRE_REVIEW_ON = {
    "agents": {
        "flows": {
            "pr_review": {"runtime": "claude"},
            "pre_review": {"runtime": "codex", "model": "gpt-5.6-sol"},
        }
    }
}


@pytest.fixture(autouse=True)
def fast_poll(monkeypatch):
    monkeypatch.setattr(runner_v1, "CLAIM_POLL_SECONDS", 0.05)


def _payload(
    *,
    body=MENTION,
    labels=(),
    state="open",
    login="example-user",
    assoc="OWNER",
    comment_id=4242,
):
    return {
        "action": "created",
        "issue": issue(7, labels=labels, state=state),
        "comment": {
            "id": comment_id,
            "body": body,
            "user": {"login": login},
            "author_association": assoc,
        },
    }


def _github(api, *, labels=(), body=MENTION, comment_id=4242, number=7):
    fake = api.fake
    fake.issues[("acme/app", number)] = issue(number, labels=labels, title="Export")
    fake.issue_comment_by_id[("acme/app", comment_id)] = {
        "id": comment_id,
        "body": body,
        "user": {"login": "example-user", "type": "User"},
        "issue_url": f"https://api.github.test/repos/acme/app/issues/{number}",
    }
    return fake


def _world(api, config=None):
    world = World(api, config)
    r = world.runner.register(
        protocol_max=PROTOCOL_MAX,
        repos_ready=["acme/app"],
        runtimes_ready=["claude", "codex"],
    )
    assert r.status_code == 200 and r.json()["protocol"] == PROTOCOL_MAX, r.text
    # Registering at protocol >= 3 plans clones of repos the runner lacks
    # (acme/control, D74); they would take these tests' claims.
    api.db.execute("DELETE FROM jobs WHERE kind = 'prepare_repo'")
    return world


@pytest.fixture
def world(api):
    return _world(api)


def _queued(world, api, **over):
    _github(api, **over)
    send(api, "issue_comment", _payload())
    (job,) = jobs(api, "issue_mention")
    return job


def _claim(world):
    claimed = world.runner.claim(**P4).json()["job"]
    assert claimed and claimed["kind"] == "issue_mention", claimed
    return claimed


def _outcome(api, delivery):
    with api.db.transaction() as conn:
        return conn.execute(
            "SELECT outcome FROM webhook_deliveries WHERE delivery_id = %s",
            (delivery,),
        ).fetchone()["outcome"]


def _issue_comments(api, number=7):
    return [c["body"] for c in api.fake.comments.get(("acme/app", number), [])]


def _label_writes(world):
    return [w for w in world.writes() if "label" in w["what"].lower()]


# ── intake ───────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("assoc", ["OWNER", "MEMBER", "COLLABORATOR"])
def test_a_trusted_mention_queues_before_the_label_gates(world, api, assoc):
    """No priority label: an ordinary comment would be ignored here."""
    _github(api)
    send(api, "issue_comment", _payload(assoc=assoc))
    (job,) = jobs(api, "issue_mention")
    assert jobs(api, "address_issue_comment") == []
    packet = job["packet"]
    assert packet["instruction"] == MENTION
    assert packet["comment_id"] == 4242 and packet["trigger_comment_id"] == 4242
    assert packet["mention_author"] == "example-user"
    assert packet["branch"] == "feat/issue-7" and packet["issue"] == 7
    assert packet["reply_only"] is False
    assert packet["min_protocol"] == 4
    assert packet["route"]["flow"] == "implement"
    assert packet["conventions"]["marker"] == "<!-- autop -->"
    context = packet["mention_context"]
    assert "--- Instruction (from @example-user, comment 4242) ---" in context
    assert "--- Issue ---\nTitle: Export" in context
    with api.db.transaction() as conn:
        key = conn.execute(
            "SELECT idempotency_key FROM jobs WHERE kind = 'issue_mention'"
        ).fetchone()["idempotency_key"]
    assert key == KEY


@pytest.mark.parametrize(
    "labels", [("P1", "needs-human", "blocked-on-question"), ("human-task",)]
)
def test_the_issues_own_holds_are_bypassed_without_label_writes(world, api, labels):
    _github(api, labels=labels)
    send(api, "issue_comment", _payload(labels=labels))
    assert [j["kind"] for j in jobs(api)] == ["issue_mention"]
    world.run_actions()
    assert _label_writes(world) == []


def test_an_epic_takes_replies_only(world, api):
    job = _queued(world, api, labels=("epic",))
    assert job["packet"]["reply_only"] is True


@pytest.mark.parametrize("assoc", ["NONE", "CONTRIBUTOR", "FIRST_TIMER", ""])
def test_an_untrusted_mention_is_consumed_without_falling_through(world, api, assoc):
    _github(api, labels=("P1",))
    send(api, "issue_comment", _payload(labels=("P1",), assoc=assoc), delivery="u1")
    assert jobs(api) == []
    assert "needs write standing" in _outcome(api, "u1")
    world.run_actions()
    assert _issue_comments(api) == []


def test_a_bot_mention_is_ignored(world, api):
    _github(api)
    send(api, "issue_comment", _payload(login="other[bot]"))
    assert jobs(api) == []


def test_a_closed_issue_gets_one_marked_refusal(world, api):
    _github(api)
    payload = _payload(state="closed")
    send(api, "issue_comment", payload, delivery="c1")
    world.run_actions()
    send(api, "issue_comment", payload, delivery="c2")
    world.run_actions()
    assert jobs(api) == []
    (body,) = _issue_comments(api)
    assert body.splitlines()[:2] == [
        "<!-- autop -->",
        "<!-- autop-mention-refused reason=closed -->",
    ]
    assert "issue is not open" in body and "Reopen it" in body
    assert "coder mention on issue #7: closed" in _outcome(api, "c1")


def test_a_human_task_epic_refuses_the_mention_once(world, api):
    """D85 + D86 operator default: the epic's owner decides every sub-issue."""
    _github(api)
    api.fake.parents[("acme/app", 7)] = EPIC
    send(api, "issue_comment", _payload(), delivery="h1")
    send(api, "issue_comment", _payload(comment_id=4243), delivery="h2")
    world.run_actions()
    assert jobs(api) == []
    (body,) = _issue_comments(api)
    assert "<!-- autop-mention-refused reason=human-task -->" in body
    assert "epic acme/app#40" in body and "`human-task`" in body
    assert "coder mention on issue #7: human-task" in _outcome(api, "h1")


def test_a_handle_free_comment_keeps_every_ordinary_gate(world, api):
    _github(api, body="please also do y")
    send(api, "issue_comment", _payload(body="please also do y"))
    assert jobs(api) == []  # no priority label


def test_a_redelivered_or_finished_mention_never_runs_again(world, api):
    _queued(world, api)
    send(api, "issue_comment", _payload(), delivery="again-1")
    assert len(jobs(api, "issue_mention")) == 1
    claimed = _claim(world)
    world.report(claimed, {"run": run(True), "completion": {"replied": True}})
    send(api, "issue_comment", _payload(), delivery="again-2")
    (job,) = jobs(api, "issue_mention")
    assert job["state"] == "succeeded"


# ── the builder re-reads ─────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("comment", "why"),
    [
        ({"body": "never mind"}, "no longer mentions the coder"),
        (
            {"issue_url": "https://api.github.test/repos/acme/app/issues/8"},
            "is not on issue #7",
        ),
        ({"user": {"login": "x[bot]", "type": "Bot"}}, "bots are ignored"),
    ],
)
def test_the_builder_refuses_what_github_no_longer_shows(world, api, comment, why):
    fake = _github(api)
    fake.issue_comment_by_id[("acme/app", 4242)].update(comment)
    send(api, "issue_comment", _payload(), delivery="b1")
    assert jobs(api) == []
    assert why in _outcome(api, "b1")


def test_the_builder_refuses_a_pull_request_or_a_closed_issue(world, api):
    fake = _github(api)
    fake.issues[("acme/app", 7)]["state"] = "closed"
    send(api, "issue_comment", _payload(), delivery="s1")
    assert jobs(api) == [] and "is not open" in _outcome(api, "s1")


# ── claim ────────────────────────────────────────────────────────────────────


def test_only_a_protocol_4_claim_takes_it(world, api):
    _queued(world, api)
    # A protocol-3 runner is refused at the floor (16, spec 027).
    assert world.runner.claim(protocol_max=3).status_code == 426
    claimed = _claim(world)
    assert claimed["protocol"] == PROTOCOL_MAX
    assert claimed["packet"]["instruction"] == MENTION


def test_the_claim_charges_the_issue_comment_counter_past_its_cap(world, api):
    _queued(world, api)
    with api.db.transaction() as conn:
        for _ in range(5):  # MAX_ISSUE_COMMENT_ATTEMPTS
            counters.bump(
                conn, world.workspace_id, world.project, "issuecomment:acme/app#7"
            )
    assert world.counter("issuecomment:acme/app#7") == 5
    _claim(world)
    assert world.counter("issuecomment:acme/app#7") == 6
    world.run_actions()
    assert [(r["path"], r["content"]) for r in api.fake.reactions] == [
        ("/repos/acme/app/issues/comments/4242/reactions", "eyes")
    ]


def test_a_live_implement_of_the_issue_holds_the_mention(world, api):
    _queued(world, api)
    api.fake.issues[("acme/app", 7)]["labels"] = [{"name": "P1"}]
    world.create("implement", issue=7)
    first = world.runner.claim(**P4).json()["job"]
    # One agent on `feat/issue-7` at a time, whichever was queued first.
    assert first["kind"] in {"implement", "issue_mention"}
    api.db.execute("UPDATE runners SET max_concurrent_jobs = 4")
    api.db.execute(
        "UPDATE runner_capabilities SET inventory = inventory || "
        "'{\"max_concurrent_jobs\": 4}'::jsonb"
    )
    assert world.runner.claim(**P4).json()["job"] is None
    world.report(first, {"run": run(False), "completion": {}}, action="fail")
    assert world.runner.claim(**P4).json()["job"] is not None


# ── settle ───────────────────────────────────────────────────────────────────


def test_a_completion_reply_succeeds_with_hooray_and_resets_the_counter(world, api):
    _queued(world, api)
    claimed = _claim(world)
    assert world.counter("issuecomment:acme/app#7") == 1
    world.report(
        claimed, {"run": run(True), "completion": {"replied": True, "pr": None}}
    )
    world.run_actions()
    assert world.state(claimed["job_id"])["state"] == "succeeded"
    assert world.counter("issuecomment:acme/app#7") == 0
    assert [r["content"] for r in api.fake.reactions] == ["eyes", "hooray"]
    assert _label_writes(world) == []
    assert _issue_comments(api) == []
    assert not [a for a in world.actions(claimed["job_id"]) if a["kind"] == "card"]


def test_a_new_pr_is_labeled_and_marked_ready_without_issue_writes(world, api):
    fake = api.fake
    _queued(world, api)
    fake.add_pull("acme/app", 12, sha=SHA, ref="feat/issue-7", draft=True, labels=())
    claimed = _claim(world)
    world.report(
        claimed,
        {
            "run": run(True, pushed=True, pr="12"),
            "completion": {"replied": False, "pr": 12, "advanced": False},
            "pushed_sha": SHA,
        },
    )
    world.run_actions()
    assert world.state(claimed["job_id"])["state"] == "succeeded"
    assert fake.pulls[("acme/app", 12)]["draft"] is False
    assert {n["name"] for n in fake.pulls[("acme/app", 12)]["labels"]} == {"autop"}
    kinds = [a["kind"] for a in world.actions(claimed["job_id"])]
    assert "card" not in kinds and "escalate" not in kinds
    assert _issue_comments(api) == []


def test_an_advanced_pr_goes_to_pre_review_without_the_issue(api):
    fake = api.fake
    world = _world(api, PRE_REVIEW_ON)
    _queued(world, api)
    fake.add_pull("acme/app", 12, sha=SHA, ref="feat/issue-7", draft=True, labels=())
    claimed = _claim(world)
    world.report(
        claimed,
        {
            "run": run(True, pushed=True),
            "completion": {"replied": False, "pr": 12, "advanced": True},
        },
    )
    world.run_actions()
    assert fake.pulls[("acme/app", 12)]["draft"] is True
    (pre,) = jobs(api, "pre_review")
    # No issue: the pre-review must never move the issue's card.
    assert pre["packet"]["issue"] is None
    assert pre["packet"]["pr"]["number"] == 12


def _hand_back_actions(world, job_id):
    return [
        (a["kind"], a["number"], a["payload"])
        for a in world.actions(job_id)
        if a["kind"] in {"unlabel", "card", "enqueue"}
    ]


def test_a_published_mention_hands_a_held_issue_back(api):
    """C84: the maintainer's mention answered the hand-off, so a PR it moved
    clears `needs-human`, returns the card and lets the approval move it."""
    fake = api.fake
    world = _world(api, PRE_REVIEW_ON)
    job = _queued(world, api, labels=("P1", "needs-human"))
    assert job["packet"]["hand_back"] is True
    fake.add_pull("acme/app", 12, sha=SHA, ref="feat/issue-7", draft=True, labels=())
    claimed = _claim(world)
    world.report(
        claimed,
        {
            "run": run(True, pushed=True),
            "completion": {"replied": False, "pr": 12, "advanced": True},
        },
    )
    assert _hand_back_actions(world, claimed["job_id"]) == [
        ("unlabel", 7, {"label": "needs-human"}),
        ("card", 7, {"to": "In Progress", "from": ["Blocked"]}),
        (
            "enqueue",
            12,
            {
                "kind": "pre_review",
                "repo_id": APP["id"],
                "number": 12,
                "priority": "P1",
                "issue": 7,
            },
        ),
    ]
    world.run_actions()
    assert "needs-human" not in {
        n["name"] for n in fake.issues[("acme/app", 7)]["labels"]
    }
    (pre,) = jobs(api, "pre_review")
    assert pre["packet"]["issue"] == 7


def test_a_hand_back_without_pre_review_moves_the_card_after_ready(world, api):
    _queued(world, api, labels=("needs-human",))
    api.fake.add_pull(
        "acme/app", 12, sha=SHA, ref="feat/issue-7", draft=True, labels=()
    )
    claimed = _claim(world)
    world.report(
        claimed,
        {
            "run": run(True, pushed=True, pr="12"),
            "completion": {"replied": False, "pr": 12, "advanced": False},
        },
    )
    kinds = [a["kind"] for a in world.actions(claimed["job_id"])]
    assert kinds.index("unlabel") < kinds.index("ready")
    cards = [
        a["payload"] for a in world.actions(claimed["job_id"]) if a["kind"] == "card"
    ]
    assert cards == [
        {"to": "In Progress", "from": ["Blocked"]},
        {"to": "Ready for Review", "pr": 12, "from": ["In Progress"]},
    ]


@pytest.mark.parametrize(
    "report",
    [
        # A reply answers a question; it does not resolve the hand-off.
        {"run": run(True), "completion": {"replied": True, "pr": None}},
        # A failed run leaves the hand-off standing, with its notice.
        {
            "run": run(False, subtype="publication_failed", result="push refused"),
            "completion": {"replied": False, "pr": 12, "advanced": True},
        },
    ],
)
def test_a_held_issue_keeps_its_hand_off_without_a_published_success(
    world, api, report
):
    _queued(world, api, labels=("needs-human",))
    api.fake.add_pull(
        "acme/app", 12, sha=SHA, ref="feat/issue-7", draft=True, labels=()
    )
    claimed = _claim(world)
    world.report(claimed, report, action="complete" if report["run"]["ok"] else "fail")
    world.run_actions()
    planned = world.actions(claimed["job_id"])
    assert not [a for a in planned if a["kind"] in {"unlabel", "card"}]
    assert "needs-human" in {
        n["name"] for n in api.fake.issues[("acme/app", 7)]["labels"]
    }


def test_an_epic_mention_never_hands_back(world, api):
    job = _queued(world, api, labels=("epic", "needs-human"))
    assert job["packet"]["hand_back"] is False


def test_a_failure_posts_one_marked_notice_and_confused(world, api):
    _queued(world, api)
    claimed = _claim(world)
    world.report(
        claimed,
        {
            "run": run(
                False,
                subtype="completion_missing",
                result="completion not observed: no reply, no PR, no push @someone",
            ),
            "completion": {"replied": False, "pr": None, "advanced": False},
            "preserved_branch": "feat/issue-7",
        },
        action="fail",
    )
    world.run_actions()
    assert world.state(claimed["job_id"])["state"] == "failed"
    (body,) = _issue_comments(api)
    assert body.startswith(
        "<!-- autop -->\nAutop attempt failed (completion not observed)"
    )
    assert "will not retry" in body
    assert "recovery branch `feat/issue-7`" in body
    assert "@someone" not in body  # runner text never pings
    assert [r["content"] for r in api.fake.reactions] == ["eyes", "confused"]
    assert world.counter("issuecomment:acme/app#7") == 1
    assert _label_writes(world) == []


def test_a_clean_exit_without_an_observed_effect_is_a_failure(world, api):
    _queued(world, api)
    claimed = _claim(world)
    world.report(claimed, {"run": run(True), "completion": {"replied": False}})
    world.run_actions()
    assert world.state(claimed["job_id"])["state"] == "failed"
    (body,) = _issue_comments(api)
    assert "(completion not observed)" in body


def test_a_publication_failure_names_its_kind(world, api):
    _queued(world, api)
    claimed = _claim(world)
    world.report(
        claimed,
        {"run": run(False, subtype="publication_check_failed", result="unproven")},
        action="fail",
    )
    world.run_actions()
    (body,) = _issue_comments(api)
    assert "(publication failed) — unproven" in body


# ── lease loss (D4) ──────────────────────────────────────────────────────────


def _reconciling(world, api, **over):
    job = _queued(world, api)
    packet = {**job["packet"], **over}
    api.db.execute(
        "UPDATE jobs SET state = 'reconciling', packet = %s, "
        "created_at = CURRENT_TIMESTAMP - INTERVAL '1 hour' WHERE kind = 'issue_mention'",
        (__import__("json").dumps(packet),),
    )


def test_lease_loss_with_a_completion_reply_succeeds(world, api):
    _reconciling(world, api)
    api.fake.comments[("acme/app", 7)] = [
        {
            "id": 9,
            "body": "<!-- autop -->\n<!-- autop-review-complete -->\ndone",
            "user": {"login": "autop-coder[bot]"},
            "created_at": "2099-01-01T00:00:00Z",
        }
    ]
    assert reconcile.resolve(api.app.state.services) == 1
    assert jobs(api, "issue_mention")[0]["state"] == "succeeded"


def test_lease_loss_after_the_branch_moved_fails_with_a_notice(world, api):
    _reconciling(world, api, reconcile_base={"pr": None, "head": SHA})
    api.fake.branch_heads[("acme/app", "feat/issue-7")] = "d" * 40
    reconcile.resolve(api.app.state.services)
    world.run_actions()
    assert jobs(api, "issue_mention")[0]["state"] == "failed"
    (body,) = _issue_comments(api)
    assert "Autop attempt failed (lease lost)" in body
    assert _label_writes(world) == []


def test_lease_loss_with_nothing_observed_is_requeued(world, api):
    _reconciling(world, api, reconcile_base={"pr": None, "head": ""})
    reconcile.resolve(api.app.state.services)
    assert jobs(api, "issue_mention")[0]["state"] == "queued"


# ── the queue view ───────────────────────────────────────────────────────────


def test_the_queue_says_it_waits_for_a_protocol_4_runner(api):
    world = World(api)
    # Registered at 3 before the floor rose to 16 (spec 027).
    api.db.execute("UPDATE runners SET protocol = 3")
    _queued(world, api)
    r = world.who.get(world.who.ws(f"/projects/{world.project}/queue"))
    assert r.status_code == 200, r.text
    (item,) = [i for i in r.json()["items"] if i["kind"] == "issue_mention"]
    assert item["waiting_on"] == "a runner at protocol 4 or later (upgrade autop)"


def test_repeated_crashes_hand_off_the_issue_not_a_pr(world, api):
    """`test_unhandled_issue_mention_escalates_the_issue_not_a_pr`: the
    generic crash cap (core 26704e1) hands an issue_mention to its issue."""
    for comment_id in (4242, 4243):
        _github(api, comment_id=comment_id)
        send(api, "issue_comment", _payload(comment_id=comment_id))
        claimed = _claim(world)
        world.report(claimed, {"error": "RuntimeError"}, action="fail")
    escalations = [
        a for a in world.actions() if a["kind"] == "escalate" and a["number"] == 7
    ]
    assert [a["payload"]["entity"] for a in escalations] == ["issue"]
    assert escalations[0]["payload"]["policy_id"] == "unhandled-job-crash"


# ── the `/autop` command (D98) ───────────────────────────────────────────────

COMMAND = "/autop implement this"


def test_the_autop_command_is_a_mention_on_a_plain_issue(world, api):
    _github(api, body=COMMAND)
    send(api, "issue_comment", _payload(body=COMMAND))
    (job,) = jobs(api, "issue_mention")
    assert job["packet"]["instruction"] == COMMAND
    assert job["packet"]["mention_author"] == "example-user"
    with api.db.transaction() as conn:
        key = conn.execute(
            "SELECT idempotency_key FROM jobs WHERE kind = 'issue_mention'"
        ).fetchone()["idempotency_key"]
    assert key == KEY


@pytest.mark.parametrize(
    "body",
    [
        "please /autop implement this",
        "`/autop implement this`",
        "```\n/autop implement this\n```",
        "> /autop implement this",
        "/autopilot implement this",
        "/autoplay",
    ],
)
def test_a_command_elsewhere_keeps_every_ordinary_gate(world, api, body):
    _github(api, body=body)
    send(api, "issue_comment", _payload(body=body))
    assert jobs(api) == []  # no priority label


@pytest.mark.parametrize("assoc", ["NONE", "CONTRIBUTOR"])
def test_an_untrusted_command_is_consumed_without_falling_through(world, api, assoc):
    _github(api, labels=("P1",), body=COMMAND)
    payload = _payload(body=COMMAND, labels=("P1",), assoc=assoc)
    send(api, "issue_comment", payload, delivery="u1")
    assert jobs(api) == []
    assert "needs write standing" in _outcome(api, "u1")


def test_a_bot_command_is_ignored(world, api):
    _github(api, body=COMMAND)
    send(api, "issue_comment", _payload(body=COMMAND, login="other[bot]"))
    assert jobs(api) == []


def test_a_command_on_a_closed_issue_is_refused_once(world, api):
    _github(api, body=COMMAND)
    payload = _payload(body=COMMAND, state="closed")
    send(api, "issue_comment", payload, delivery="c1")
    world.run_actions()
    send(api, "issue_comment", payload, delivery="c2")
    world.run_actions()
    assert jobs(api) == []
    (body,) = _issue_comments(api)
    assert "<!-- autop-mention-refused reason=closed -->" in body


def test_a_command_on_a_human_task_epic_is_refused(world, api):
    _github(api, body=COMMAND)
    api.fake.parents[("acme/app", 7)] = EPIC
    send(api, "issue_comment", _payload(body=COMMAND), delivery="h1")
    world.run_actions()
    assert jobs(api) == []
    (body,) = _issue_comments(api)
    assert "<!-- autop-mention-refused reason=human-task -->" in body


def test_the_builder_refuses_a_command_edited_away(world, api):
    fake = _github(api, body=COMMAND)
    fake.issue_comment_by_id[("acme/app", 4242)]["body"] = "> /autop implement this"
    send(api, "issue_comment", _payload(body=COMMAND), delivery="b1")
    assert jobs(api) == []
    assert "no longer mentions the coder" in _outcome(api, "b1")


def test_a_provider_auth_fault_on_a_mention_requeues_it_under_its_key(world, api):
    """Spec 029 FR-014/FR-017: a mention's login fault settles `skipped`
    and the same comment's job is queued again under its key (replacing the
    skipped row), with no label writes (D86)."""
    _queued(world, api)
    claimed = _claim(world)
    fault = run(False, subtype="provider_auth_fault", provider="claude")
    r = world.report(claimed, {"run": fault}, action="fail")
    assert r.json()["job_state"] == "skipped"
    # Queued with the terminal transaction, before any outbox action runs.
    assert [j["state"] for j in jobs(api, "issue_mention")] == ["skipped", "queued"]
    world.run_actions()
    assert _label_writes(world) == []
    again = _claim(world)
    assert again["job_id"] != claimed["job_id"]
    assert again["packet"]["auth_faults"]["count"] == 1
    assert again["packet"]["comment_id"] == claimed["packet"]["comment_id"]


def test_removing_needs_human_resumes_a_mention_stopped_by_login_faults(world, api):
    """Spec 029 FR-018: a mention is keyed once by its comment, so nothing
    rebuilds it after the cap; removing `needs-human` from the issue queues
    the stopped mention again, with no faults carried over."""
    _queued(world, api)
    claimed = _claim(world)
    fault = run(False, subtype="provider_auth_fault", provider="claude")
    for n in range(3):
        r = world.report(claimed, {"run": fault}, action="fail")
        world.run_actions()
        if n < 2:
            claimed = _claim(world)
    assert r.json()["job_state"] == "needs_human"
    assert [j["state"] for j in jobs(api, "issue_mention")] == [
        "skipped",
        "skipped",
        "needs_human",
    ]
    assert {"name": "needs-human"} in api.fake.issues[("acme/app", 7)]["labels"]
    assert world.runner.claim(**P4).json()["job"] is None
    api.fake.issues[("acme/app", 7)]["labels"] = []
    removal = {
        "action": "unlabeled",
        "label": {"name": "needs-human"},
        "issue": issue(7, labels=()),
    }
    send(api, "issues", removal)
    resumed = _claim(world)
    assert resumed["packet"]["comment_id"] == claimed["packet"]["comment_id"]
    assert "auth_faults" not in resumed["packet"]
    with api.db.transaction() as conn:
        key = conn.execute(
            "SELECT idempotency_key FROM jobs WHERE id = %s", (resumed["job_id"],)
        ).fetchone()["idempotency_key"]
    assert key == KEY
