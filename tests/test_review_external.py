"""Listed external reviewer bots become bounded address-review rounds (spec 070 US2)."""

import concurrent.futures
import copy
import json
import threading
import uuid

import pytest

from atc.api import runner_v1
from atc.flows import followups
from atc.flows import review_context as rc
from atc.github import pulls
from atc.store import WorkspaceStore, intake
from tests.conftest import requires_db
from tests.world import APP, REVIEW_ON, SHA, World, run

pytestmark = requires_db

REPO = {"id": APP["id"], "full_name": "acme/app", "default_branch": "main"}
LOGIN = "copilot-pull-request-reviewer[bot]"
# The author object GitHub's *webhook* carries for the same review the REST
# API attributes to LOGIN (example-co/web-admin#679, review 6041071617).
WEBHOOK_USER = {
    "login": "Copilot",
    "id": 175728472,
    "type": "Bot",
    "html_url": "https://github.com/apps/copilot-pull-request-reviewer",
}
MOVED = "e" * 40
ROUND_KEY = "extreview-rounds:acme/app#12"
TERMINAL_KEY = "prreview-terminal:acme/app#12"


@pytest.fixture(autouse=True)
def fast_poll(monkeypatch):
    monkeypatch.setattr(runner_v1, "CLAIM_POLL_SECONDS", 0.05)


def world(api, config=None):
    feedback = {"bots": {"*": [LOGIN]}, "max_rounds_per_head": 2}
    configured = REVIEW_ON | {"review": {"feedback": feedback}}
    made = World(api, configured if config is None else config)
    api.fake.add_pull("acme/app", 12, sha=SHA, ref="feat/x", labels=("autop",))
    return made


def _send(api, event, payload):
    """The delivery's recorded intake notes; the HTTP reply only says
    `applied`."""
    delivery = f"delivery-{uuid.uuid4()}"
    response = api.webhook(
        "atc",
        event,
        {"repository": REPO, "sender": {"login": LOGIN, "type": "Bot"}, **payload},
        delivery=delivery,
    )
    assert response.status_code == 200, response.text
    with api.db.transaction() as conn:
        return conn.execute(
            "SELECT outcome FROM webhook_deliveries WHERE delivery_id = %s",
            (delivery,),
        ).fetchone()["outcome"]


def _pr(sha=SHA, labels=("autop",)):
    return {
        "number": 12,
        "state": "open",
        "draft": False,
        "labels": [{"name": label} for label in labels],
        "head": {"sha": sha, "ref": "feat/x", "repo": {"full_name": "acme/app"}},
        "base": {"ref": "main"},
    }


def _external_review(state="commented", review_id=501, login=LOGIN, body="Summary"):
    return {
        "action": "submitted",
        "review": {
            "id": review_id,
            "state": state,
            "body": body,
            "user": {"login": login, "type": "Bot"},
            "author_association": "NONE",
        },
        "pull_request": _pr(),
    }


def _seed(api, review_id=501, state="commented", body="Summary", comments=None):
    review = _external_review(state, review_id, body=body)["review"]
    api.fake.reviews.setdefault(("acme/app", 12), []).append(review)
    api.fake.review_comments_by_review[("acme/app", review_id)] = (
        [
            {
                "id": review_id * 10,
                "path": "app.py",
                "line": 7,
                "side": "RIGHT",
                "diff_hunk": "@@ -7 +7 @@\n-old\n+new",
                "body": "Fix this.",
            }
        ]
        if comments is None
        else comments
    )


def _jobs(api):
    with api.db.transaction() as conn:
        rows = conn.execute(
            "SELECT id, idempotency_key, state, note, packet FROM jobs "
            "WHERE kind = 'address_review' ORDER BY created_at"
        ).fetchall()
    return [dict(row) for row in rows]


def _round_state(api):
    with api.db.transaction() as conn:
        row = conn.execute(
            "SELECT evidence FROM retry_state WHERE state_key = %s", (ROUND_KEY,)
        ).fetchone()
    return dict(row["evidence"]) if row else {}


def _terminal(api, made, head=SHA):
    api.db.execute(
        "INSERT INTO retry_state (workspace_id, scope, state_key, attempts, evidence) "
        "VALUES (%s, %s, %s, 0, %s)",
        (made.workspace_id, made.project, TERMINAL_KEY, f'{{"head": "{head}"}}'),
    )


def _state_exists(api, key):
    with api.db.transaction() as conn:
        return (
            conn.execute(
                "SELECT 1 FROM retry_state WHERE state_key = %s", (key,)
            ).fetchone()
            is not None
        )


def _tuple(api):
    state = _round_state(api)
    return {key: state[key] for key in ("head", "rounds") if key in state}


def test_a_listed_bots_review_with_inline_comments_queues_one_address_review(api):
    world(api)
    comments = [
        {
            "path": "app.py",
            "line": 7,
            "side": "RIGHT",
            "diff_hunk": "@@ -7 +7 @@\n-old\n+new",
            "body": "Fix one.",
        },
        {
            "path": "lib.py",
            "start_line": 10,
            "line": 12,
            "side": "RIGHT",
            "body": "Fix two.",
        },
    ]
    _seed(api, comments=comments)
    _send(api, "pull_request_review", _external_review())
    (job,) = _jobs(api)
    packet = job["packet"]
    assert packet["source"] == "external" and packet["review_id"] == 501
    assert packet["state"] == "commented" and packet["trigger_comment_id"] is None
    assert packet["head_sha"] == SHA and "app.py:7 (RIGHT)" in packet["feedback"]
    assert "lib.py:10-12 (RIGHT)" in packet["feedback"]
    assert job["idempotency_key"] == f"address_review:{APP['id']}#12:review:501"
    assert _tuple(api) == {"head": SHA, "rounds": 1}


def test_the_webhooks_app_display_login_matches_the_listed_bot(api):
    """The webhook names Copilot's review `Copilot`; the list holds the REST
    login `copilot-pull-request-reviewer[bot]`. The App slug reconciles them,
    for the review and for its inline comments."""
    world(api)
    _seed(api)
    review = _external_review()
    review["review"]["user"] = dict(WEBHOOK_USER)
    assert "queued address_review acme/app#12" in _send(
        api, "pull_request_review", review
    )
    (job,) = _jobs(api)
    assert job["packet"]["source"] == "external"
    assert job["packet"]["review_id"] == 501
    assert "by copilot-pull-request-reviewer[bot]" in job["packet"]["feedback"]
    inline = {
        "action": "created",
        "comment": {
            "id": 91,
            "body": "Fix it",
            "user": dict(WEBHOOK_USER),
            "author_association": "NONE",
        },
        "pull_request": _pr(),
    }
    assert "external reviewer inline comment — carried by its review" in _send(
        api, "pull_request_review_comment", inline
    )
    assert len(_jobs(api)) == 1


@pytest.mark.parametrize(
    "user",
    [
        {
            "login": "Copilot",
            "type": "Bot",
            "html_url": "https://github.com/apps/other",
        },
        {"login": "Copilot", "type": "Bot"},
        {"login": "Copilot", "type": "User", "html_url": WEBHOOK_USER["html_url"]},
    ],
    ids=["other-app", "no-app-page", "not-a-bot"],
)
def test_a_display_login_without_the_listed_app_stays_unmatched(api, user):
    world(api)
    _seed(api)
    review = _external_review()
    review["review"]["user"] = user
    outcome = _send(api, "pull_request_review", review)
    assert "queued" not in outcome and "external" not in outcome
    assert _jobs(api) == [] and _tuple(api) == {}


@pytest.mark.parametrize(
    ("user", "expected"),
    [
        (WEBHOOK_USER, LOGIN),
        ({"login": "Copilot-Pull-Request-Reviewer[bot]", "type": "Bot"}, LOGIN),
        (
            {
                "login": "Copilot",
                "type": "Bot",
                "html_url": "https://github.com/apps/other",
            },
            "other[bot]",
        ),
        (
            {
                "login": "Copilot",
                "type": "Bot",
                "html_url": "https://github.com/Copilot",
            },
            "copilot",
        ),
        (
            {"login": "alice", "type": "User", "html_url": WEBHOOK_USER["html_url"]},
            "alice",
        ),
        ({}, ""),
    ],
    ids=["webhook-shape", "rest-shape", "other-app", "profile-url", "person", "empty"],
)
def test_bot_login_reconciles_the_webhook_and_rest_shapes(user, expected):
    assert rc.bot_login(user) == expected


def test_external_feedback_on_the_terminal_head_is_suppressed_at_intake(api):
    made = world(api)
    _terminal(api, made)
    _seed(api)

    outcome = _send(api, "pull_request_review", _external_review())

    assert "pr_review needs-human on unchanged head" in outcome
    assert _jobs(api) == [] and _round_state(api) == {}
    assert _state_exists(api, TERMINAL_KEY)


def test_the_shared_gate_suppresses_external_feedback_on_the_terminal_head(api):
    made = world(api)
    _terminal(api, made)
    _seed(api)
    project = WorkspaceStore(api.db, made.workspace_id).project(made.project)
    job = followups.build(
        api.app.state.services,
        project,
        {
            "kind": "address_review",
            "repo_id": APP["id"],
            "number": 12,
            "review_id": 501,
            "source": "external",
        },
    )

    stopped = followups.create(api.app.state.services, project, job)

    assert (stopped.state, stopped.note) == (
        "skipped",
        "needs-human on unchanged review head",
    )
    assert _state_exists(api, "review-consumed:acme/app#12:501")
    assert made.runner.claim().json()["job"] is None


def test_the_bots_inline_and_conversation_deliveries_build_nothing(api):
    world(api)
    inline = {
        "action": "created",
        "comment": {
            "id": 91,
            "body": "Fix it",
            "user": {"login": LOGIN, "type": "Bot"},
            "author_association": "NONE",
        },
        "pull_request": _pr(),
    }
    assert "external reviewer inline comment — carried by its review" in _send(
        api, "pull_request_review_comment", inline
    )
    conversation = {
        "action": "created",
        "issue": {"number": 12, "pull_request": {}, "labels": [{"name": "autop"}]},
        "comment": {
            "id": 92,
            "body": "Automated note",
            "user": {"login": LOGIN, "type": "Bot"},
            "author_association": "NONE",
        },
    }
    assert "bot author" in _send(api, "issue_comment", conversation)
    assert _jobs(api) == []


@pytest.mark.parametrize(
    "bots", [{}, {"acme/other": [LOGIN]}], ids=["unlisted", "other-repo"]
)
def test_an_unlisted_bot_or_another_repos_list_stays_bot_author(api, bots):
    world(api, REVIEW_ON | {"review": {"feedback": {"bots": bots}}})
    _seed(api)
    assert "bot author" in _send(api, "pull_request_review", _external_review())
    assert _jobs(api) == [] and _tuple(api) == {}


def test_a_review_without_findings_builds_nothing(api):
    world(api)
    for review_id, state in ((501, "approved"), (502, "commented")):
        _seed(api, review_id, state, body="", comments=[])
        assert "external review without findings — nothing to address" in _send(
            api, "pull_request_review", _external_review(state, review_id, body="")
        )
    _seed(api, 503, "changes_requested", body="Please fix this.", comments=[])
    _send(
        api,
        "pull_request_review",
        _external_review("changes_requested", 503, body="Please fix this."),
    )
    (job,) = _jobs(api)
    assert job["packet"]["feedback"] == "Please fix this."


def test_a_review_without_findings_at_the_round_cap_does_not_escalate(api):
    world(api)
    for review_id in (501, 502):
        _seed(api, review_id)
        _send(api, "pull_request_review", _external_review(review_id=review_id))
    _seed(api, 503, body="Summary", comments=[])
    outcome = _send(
        api,
        "pull_request_review",
        _external_review("commented", 503, body="Summary"),
    )
    assert "external review without findings — nothing to address" in outcome
    assert [job["state"] for job in _jobs(api)] == ["queued", "queued"]
    assert _tuple(api) == {"head": SHA, "rounds": 2}
    with api.db.transaction() as conn:
        escalations = conn.execute(
            "SELECT count(*) AS count FROM plane_actions WHERE kind = 'escalate'"
        ).fetchone()
    assert escalations["count"] == 0


def test_redelivering_queued_reviews_at_the_round_cap_is_idempotent(api):
    world(api)
    for review_id in (501, 502):
        _seed(api, review_id)
        _send(api, "pull_request_review", _external_review(review_id=review_id))
    for review_id in (501, 502):
        outcome = _send(
            api, "pull_request_review", _external_review(review_id=review_id)
        )
        assert "external review rounds exhausted" not in outcome
    assert [job["state"] for job in _jobs(api)] == ["queued", "queued"]
    assert _tuple(api) == {"head": SHA, "rounds": 2}
    with api.db.transaction() as conn:
        escalations = conn.execute(
            "SELECT count(*) AS count FROM plane_actions WHERE kind = 'escalate'"
        ).fetchone()
    assert escalations["count"] == 0


def test_the_round_counter_uses_the_built_jobs_head(api, monkeypatch):
    world(api)
    _seed(api)
    original_pull = pulls.pull
    calls = 0

    def move_head_after_read(client, token, repo, number):
        nonlocal calls
        pull = copy.deepcopy(original_pull(client, token, repo, number))
        calls += 1
        if calls == 1:
            api.fake.pulls[("acme/app", 12)]["head"]["sha"] = MOVED
        return pull

    monkeypatch.setattr(pulls, "pull", move_head_after_read)
    _send(api, "pull_request_review", _external_review())
    (job,) = _jobs(api)
    assert calls == 1
    assert _tuple(api) == {"head": job["packet"]["head_sha"], "rounds": 1}


def test_inline_comment_listing_failure_records_the_delivery_error(api):
    world(api)
    _seed(api)
    api.fake.review_comment_errors[("acme/app", 501)] = 403
    outcome = _send(api, "pull_request_review", _external_review())
    assert "GitHub read failed (403); nothing queued" in outcome
    assert _jobs(api) == []
    assert _tuple(api) == {}


def test_existing_holds_run_before_the_external_gate(api):
    made = world(api)
    _seed(api, 501, "approved", body="", comments=[])
    held = _external_review("approved", 501, body="")
    held["pull_request"] = _pr(labels=("autop", "needs-human"))
    assert "on automation hold" in _send(api, "pull_request_review", held)
    _seed(api, 502, "approved", body="", comments=[])
    unlabeled = _external_review("approved", 502, body="")
    unlabeled["pull_request"] = _pr(labels=())
    assert "not labeled autop/interactive" in _send(
        api, "pull_request_review", unlabeled
    )
    api.db.execute(
        "INSERT INTO retry_state (workspace_id, scope, state_key, attempts, evidence) "
        "VALUES (%s, %s, %s, 0, %s::jsonb)",
        (
            made.workspace_id,
            made.project,
            "review-consumed:acme/app#12:503",
            json.dumps({"job_id": "done"}),
        ),
    )
    _seed(api, 503, "approved", body="", comments=[])
    assert "already handled" in _send(
        api, "pull_request_review", _external_review("approved", 503, body="")
    )
    assert _jobs(api) == [] and _tuple(api) == {}


def test_the_round_cap_escalates_needs_human_and_a_new_head_restarts(api):
    world(api)
    for review_id in (501, 502):
        _seed(api, review_id)
        _send(api, "pull_request_review", _external_review(review_id=review_id))
    assert _tuple(api) == {"head": SHA, "rounds": 2}
    _seed(api, 503)
    outcome = _send(api, "pull_request_review", _external_review(review_id=503))
    assert (
        "external review rounds exhausted (2 on this head) — needs a human" in outcome
    )
    assert [job["state"] for job in _jobs(api)] == ["queued", "queued", "needs_human"]
    with api.db.transaction() as conn:
        action = conn.execute(
            "SELECT payload FROM plane_actions WHERE kind = 'escalate'"
        ).fetchone()
    assert action["payload"]["policy_id"] == "external-review-round-cap"
    # FR-008: the cap's own `needs-human` holds every later round until a
    # person removes it; only then does the moved head restart the count.
    pull = api.fake.pulls[("acme/app", 12)]
    assert "needs-human" in {label["name"] for label in pull["labels"]}
    pull["labels"] = [x for x in pull["labels"] if x["name"] != "needs-human"]
    pull["head"]["sha"] = MOVED
    _seed(api, 504)
    moved = _external_review(review_id=504)
    moved["pull_request"] = _pr(MOVED)
    _send(api, "pull_request_review", moved)
    assert _tuple(api) == {"head": MOVED, "rounds": 1}
    assert _jobs(api)[-1]["packet"]["head_sha"] == MOVED


def test_concurrent_external_reviews_cannot_exceed_the_round_cap(api, monkeypatch):
    world(
        api,
        REVIEW_ON
        | {
            "review": {
                "feedback": {
                    "bots": {"*": [LOGIN]},
                    "max_rounds_per_head": 1,
                }
            }
        },
    )
    for review_id in (501, 502):
        _seed(api, review_id)

    arrived = threading.Barrier(2)
    record_delivery = intake.record_delivery

    def record_together(*args, **kwargs):
        recorded = record_delivery(*args, **kwargs)
        arrived.wait(timeout=10)
        return recorded

    monkeypatch.setattr(intake, "record_delivery", record_together)
    with concurrent.futures.ThreadPoolExecutor(2) as pool:
        futures = [
            pool.submit(
                _send,
                api,
                "pull_request_review",
                _external_review(review_id=review_id),
            )
            for review_id in (501, 502)
        ]
        outcomes = [future.result(timeout=10) for future in futures]

    assert sum("queued address_review" in outcome for outcome in outcomes) == 1
    assert (
        sum("external review rounds exhausted" in outcome for outcome in outcomes) == 1
    )
    assert [job["state"] for job in _jobs(api)] == ["queued", "needs_human"]
    assert _tuple(api) == {"head": SHA, "rounds": 1}
    with api.db.transaction() as conn:
        escalations = conn.execute(
            "SELECT count(*) AS count FROM plane_actions WHERE kind = 'escalate'"
        ).fetchone()
    assert escalations["count"] == 1


def test_delayed_build_across_a_head_change_preserves_the_new_heads_count(
    api, monkeypatch
):
    world(
        api,
        REVIEW_ON
        | {
            "review": {
                "feedback": {
                    "bots": {"*": [LOGIN]},
                    "max_rounds_per_head": 1,
                }
            }
        },
    )
    _seed(api, 501)
    first_built = threading.Event()
    release_first = threading.Event()
    original_build = followups.build

    def delay_first_build(*args, **kwargs):
        record = original_build(*args, **kwargs)
        spec = args[2]
        if spec.get("review_id") == 501:
            first_built.set()
            assert release_first.wait(timeout=10)
        return record

    monkeypatch.setattr(followups, "build", delay_first_build)
    with concurrent.futures.ThreadPoolExecutor(1) as pool:
        delayed = pool.submit(
            _send, api, "pull_request_review", _external_review(review_id=501)
        )
        try:
            assert first_built.wait(timeout=10)
            api.fake.pulls[("acme/app", 12)]["head"]["sha"] = MOVED
            _seed(api, 502)
            moved = _external_review(review_id=502)
            moved["pull_request"] = _pr(MOVED)
            _send(api, "pull_request_review", moved)
        finally:
            release_first.set()
        delayed.result(timeout=10)

    _seed(api, 503)
    next_moved = _external_review(review_id=503)
    next_moved["pull_request"] = _pr(MOVED)
    outcome = _send(api, "pull_request_review", next_moved)

    assert "external review rounds exhausted (1 on this head)" in outcome
    assert [job["state"] for job in _jobs(api)] == [
        "queued",
        "queued",
        "needs_human",
    ]
    assert _round_state(api)["rounds_by_head"] == {SHA: 1, MOVED: 1}


def test_a_successful_external_run_consumes_the_review(api):
    made = world(api)
    _seed(api)
    _send(api, "pull_request_review", _external_review())
    claimed = made.runner.claim().json()["job"]
    assert claimed["packet"]["source"] == "external"
    assert (
        made.report(claimed, {"run": run(True), "sha": SHA}).json()["job_state"]
        == "succeeded"
    )
    with api.db.transaction() as conn:
        consumed = conn.execute(
            "SELECT evidence FROM retry_state WHERE state_key = %s",
            ("review-consumed:acme/app#12:501",),
        ).fetchone()
    assert consumed is not None
    assert "review 501 already handled" in _send(
        api, "pull_request_review", _external_review()
    )
    assert len(_jobs(api)) == 1
