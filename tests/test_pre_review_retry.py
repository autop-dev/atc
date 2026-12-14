"""A clean incomplete pre-review repair is retryable on the same head (core
23baf41, #423, retry part only).

Ported from the core's `tests/test_pre_review.py` (retryable incomplete fix
keeps the draft, the next run spends the remaining attempt, partial pushes
exhaust the per-head allowance without a reset) and `tests/test_retro.py`
(a retrying repair stays a retrospective incident). Autop has no `retrying`
job state: a runner-failed retry ends `failed` with a pending status and the
retry note, as D80 did for the review-runtime outage. A changes-requested
run the runner completed ends `succeeded` with a note saying why the draft
is still held (spec 017).
"""

from __future__ import annotations

import datetime as dt
import hashlib

import pytest

from atc import verdicts
from atc.flows import gates, outcomes_pr, pre_review_cap, reconcile, retro, sweep
from atc.github import issues
from atc.store import WorkspaceStore, counters
from atc.store.leases import expire_leases
from tests.conftest import requires_db
from tests.test_verdicts import (  # noqa: F401
    MOVED,
    PRE_CONFIG,
    SHA,
    World,
    _attempt_state,
    _comments,
    fast_poll,
    pre,
    pre_block,
)
from tests.world import World as FlowWorld

pytestmark = requires_db

KEY = "pre_review:acme/app#12"
RETRYABLE = {
    "ok": False,
    "declined": False,
    "pushed_sha": "",
    "public_diagnostic": "subtype=incomplete_review; rc=0",
    "reason": "fix run reported incomplete_review",
}


def _retryable(**fix):
    return pre_block(
        "fix_retryable", verdict="REQUEST_CHANGES", fix={**RETRYABLE, **fix}
    )


def _counter(api, project):
    with api.db.transaction() as conn:
        row = conn.execute(
            "SELECT attempts, evidence FROM retry_state WHERE scope = %s "
            "AND state_key = %s",
            (project, KEY),
        ).fetchone()
    return (int(row["attempts"]), dict(row["evidence"])) if row else (0, {})


def _job_row(api, job_id):
    with api.db.transaction() as conn:
        return dict(
            conn.execute(
                "SELECT state, note FROM jobs WHERE id = %s", (job_id,)
            ).fetchone()
        )


def _pre_review_jobs(api):
    with api.db.transaction() as conn:
        rows = conn.execute(
            "SELECT id, state, packet FROM jobs WHERE kind = 'pre_review' "
            "ORDER BY created_at, id"
        ).fetchall()
    return [dict(row) for row in rows]


def _create(world):
    r = world.who.post(
        world.who.ws(f"/projects/{world.project}/jobs"),
        json={"kind": "pre_review", "repo_id": 8601, "pr": 12},
    )
    assert r.status_code == 201, r.text
    return r.json()


@pytest.fixture
def statuses(api):
    api.db.execute(
        "UPDATE app_installations SET permissions = "
        "'{\"statuses\": \"write\"}'::jsonb WHERE app = 'atc'"
    )


def test_a_retryable_incomplete_repair_keeps_the_draft_and_posts_nothing(
    pre,  # noqa: F811
    api,
    statuses,
):
    job = pre.job("pre_review")
    r = pre.complete(job, _retryable(), "fail")
    assert r.json()["job_state"] == "failed"
    row = _job_row(api, job["job_id"])
    assert row["note"] == outcomes_pr.PRE_REVIEW_RETRY_NOTE
    assert _comments(api) == []
    pull = api.fake.pulls[("acme/app", 12)]
    assert pull["draft"] is True and pull["labels"] == []
    assert pre.posts(job["job_id"]) is None
    (status,) = [
        s
        for s in api.fake.statuses.get(("acme/app", SHA), [])
        if s["context"].endswith("pre_review") and "retryable" in s["description"]
    ]
    assert status["state"] == "pending"
    # The charge is kept: the next run is the remaining ordinary attempt.
    assert _counter(api, pre.project)[0] == 1
    assert len(_pre_review_jobs(api)) == 1


def test_the_next_run_spends_the_remaining_attempt_then_hands_off(pre, api):  # noqa: F811
    first = pre.job("pre_review")
    pre.complete(first, _retryable(), "fail")
    second = pre.job("pre_review")
    pre.complete(second, _retryable(), "fail")
    assert _counter(api, pre.project)[0] == 2
    # Unchanged head at the cap (D80): a hand-off, never a publish.
    third = _create(pre)
    assert (third["state"], third["note"]) == (
        "needs_human",
        "pre-review attempts exhausted on unchanged head",
    )
    assert api.fake.pulls[("acme/app", 12)]["draft"] is True


def _set_pre_review_attempts(api, world, number, attempts, *, head=SHA):
    key = f"pre_review:acme/app#{number}"
    with api.db.transaction() as conn:
        for _ in range(attempts):
            counters.bump(conn, world.workspace_id, world.project, key)
        counters.set_evidence(
            conn, world.workspace_id, world.project, key, {"head": head}
        )
    return key


def test_configured_pre_review_attempts_govern_the_head_cap(api):
    config = {
        "agents": {"flows": {"pre_review": {"runtime": "codex"}}},
        "limits": {"pre_review_attempts": 4},
    }
    world = FlowWorld(api, config)
    for number in (20, 21):
        api.fake.add_pull("acme/app", number, sha=SHA, draft=True)
    api.fake.add_pull("acme/app", 22, sha=MOVED, draft=True)
    _set_pre_review_attempts(api, world, 20, 3)
    _set_pre_review_attempts(api, world, 21, 4)
    moved_key = _set_pre_review_attempts(api, world, 22, 4)

    assert world.create("pre_review", pr=20)["state"] == "queued"
    stopped = world.create("pre_review", pr=21)
    assert (stopped["state"], stopped["note"]) == (
        "needs_human",
        "pre-review attempts exhausted on unchanged head",
    )
    assert "after 4 attempts" in api.fake.comments[("acme/app", 21)][-1]["body"]
    assert world.create("pre_review", pr=22)["state"] == "queued"
    assert world.counter(moved_key) == 0


def test_changing_pre_review_attempts_never_touches_the_counter(api):
    world = FlowWorld(
        api,
        {"agents": {"flows": {"pre_review": {"runtime": "codex"}}}},
    )
    keys = []
    for number in (20, 21, 22):
        api.fake.add_pull("acme/app", number, sha=SHA, draft=True)
        keys.append(_set_pre_review_attempts(api, world, number, 2))

    assert world.create("pre_review", pr=20)["state"] == "needs_human"
    project_url = world.who.ws(f"/projects/{world.project}")
    config = world.who.get(project_url).json()["config"]
    raised = world.who.patch(
        project_url,
        json={"config": config | {"limits": {"pre_review_attempts": 3}}},
    )
    assert raised.status_code == 200, raised.text
    assert world.create("pre_review", pr=21)["state"] == "queued"
    lowered = world.who.patch(
        project_url,
        json={"config": config | {"limits": {"pre_review_attempts": 1}}},
    )
    assert lowered.status_code == 200, lowered.text
    assert world.create("pre_review", pr=22)["state"] == "needs_human"
    assert [world.counter(key) for key in keys] == [2, 2, 2]


def test_partial_pushes_exhaust_the_head_allowance_without_a_reset(pre, api):  # noqa: F811
    """A verified partial repair moves the head, but it is part of this
    failed sequence: its head becomes the sequence's, the count stays."""
    first = pre.job("pre_review")
    api.fake.pulls[("acme/app", 12)]["head"]["sha"] = MOVED
    pre.complete(first, _retryable(pushed_sha=MOVED), "fail")
    assert _counter(api, pre.project) == (1, {"head": MOVED})
    second = pre.job("pre_review")
    third_head = "c" * 40
    api.fake.pulls[("acme/app", 12)]["head"]["sha"] = third_head
    pre.complete(second, _retryable(pushed_sha=third_head), "fail")
    assert _counter(api, pre.project) == (2, {"head": third_head})
    third = _create(pre)
    assert third["state"] == "needs_human"


@pytest.mark.parametrize(
    ("outcome", "state"), [("complete", "succeeded"), ("fail", "failed")]
)
def test_completed_repairs_release_the_cap_for_their_new_heads(
    pre,  # noqa: F811
    api,
    outcome,
    state,
):
    """Control C27 (atc#34), restored by C46 (atc#68): a completed repair's
    push is a real moved head, so it is never pinned as the sequence's head.
    The never-reviewed head after two repair rounds gets its review instead
    of an "unchanged head" hand-off."""
    heads = [MOVED, "c" * 40]
    for head in heads:
        job = pre.job("pre_review")
        reviewed = job["packet"]["pr"]["head_sha"]
        api.fake.pulls[("acme/app", 12)]["head"]["sha"] = head
        done = pre_block(
            "verdict",
            head_sha=reviewed,
            verdict="REQUEST_CHANGES",
            blockers=True,
            fix={"ok": True, "declined": False, "pushed_sha": head},
        )
        assert pre.complete(job, done, outcome).json()["job_state"] == state
        # The evidence stays the reviewed head, not the pushed one.
        assert _counter(api, pre.project)[1] == {"head": reviewed}
    third = _create(pre)
    assert third["state"] == "queued"
    assert api.fake.pulls[("acme/app", 12)]["draft"] is True


def test_a_nonzero_repair_exit_keeps_the_draft(pre, api):  # noqa: F811
    job = pre.job("pre_review")
    pre.complete(
        job,
        pre_block(
            "fix_failed",
            fix={"public_diagnostic": "subtype=error_during_execution; rc=1"},
        ),
        "fail",
    )
    assert _comments(api) == []
    assert api.fake.pulls[("acme/app", 12)]["draft"] is True
    assert len(_pre_review_jobs(api)) == 1


def test_a_retrying_repair_remains_a_retrospective_incident(pre, api):  # noqa: F811
    job = pre.job("pre_review")
    pre.complete(job, _retryable(), "fail")
    project = WorkspaceStore(api.db, pre.who.workspace_id).project(pre.project)
    evidence = retro.compile_evidence(
        api.app.state.services,
        project,
        now=dt.datetime.now(dt.UTC) + dt.timedelta(seconds=1),
    )
    (incident,) = evidence["incidents"]
    assert incident["kind"] == "pre_review" and incident["state"] == "retrying"
    assert incident["reason"] == outcomes_pr.PRE_REVIEW_RETRY_NOTE


DECLINED = {
    "ok": True,
    "declined": True,
    "pushed_sha": "",
    "public_diagnostic": "",
    "reason": "declined every blocker with a spec rationale",
}
DECLINE_BODY = (
    "<!-- autop -->\n<!-- autop-review-complete -->\nDECLINE:\n"
    "reason: Spec SC-004 needs the run after US8, which this child PR cannot hold."
)


def _declined():
    return pre_block(
        "verdict",
        verdict="REQUEST_CHANGES",
        body="- [BLOCKING] SC-004 — no green nightly run",
        blockers=True,
        fix=dict(DECLINED),
    )


def _coder_decline(api, body=DECLINE_BODY, user="autop-coder[bot]"):
    api.fake.comments.setdefault(("acme/app", 12), []).append(
        {
            "id": 9001,
            "user": {"login": user},
            "body": body,
            "created_at": "2026-10-06T19:42:34Z",
        }
    )


def _end_arbitrations(api):
    """Spec 045: a decline queues a `review_arbitration` job that holds the
    head's next pre-review while live; these C34 tests are about the review
    after it, so it ends first."""
    api.db.execute(
        "UPDATE jobs SET state = 'succeeded' WHERE kind = 'review_arbitration'"
    )


def _packet(api, job_id):
    with api.db.transaction() as conn:
        return dict(
            conn.execute("SELECT packet FROM jobs WHERE id = %s", (job_id,)).fetchone()[
                "packet"
            ]
        )


def test_a_declined_repair_carries_its_decline_to_the_next_review_of_the_head(
    pre,  # noqa: F811
    api,
):
    """control#10: a decline is never approval (C15), so the head's next
    pre-review must see it — otherwise it re-raises the same finding and the
    per-head cap hands an honest decline to a person."""
    first = pre.job("pre_review")
    assert len(_packet(api, first["job_id"])["anchors"]) == 0
    _coder_decline(api)
    r = pre.complete(first, _declined(), "fail")
    assert r.json()["job_state"] == "failed"
    assert api.fake.pulls[("acme/app", 12)]["draft"] is True
    assert _counter(api, pre.project) == (1, {"head": SHA, "declined": SHA})
    _end_arbitrations(api)
    second = pre.job("pre_review")
    (anchor,) = _packet(api, second["job_id"])["anchors"]
    assert "CODER DECLINE ON THIS HEAD" in anchor
    assert "reason: Spec SC-004 needs the run after US8" in anchor
    # An approving review of the same head then publishes the draft.
    r = pre.complete(second, pre_block())
    assert r.json()["job_state"] == "succeeded"
    assert api.fake.pulls[("acme/app", 12)]["draft"] is False


def test_a_decline_from_another_author_is_not_carried(
    pre,  # noqa: F811
    api,
):
    first = pre.job("pre_review")
    _coder_decline(api, user="mallory")
    pre.complete(first, _declined(), "fail")
    # Untrusted author: no block even on the declined head.
    assert _packet(api, pre.job("pre_review")["job_id"])["anchors"] == []


def test_a_decline_on_an_older_head_is_not_context_for_a_new_one(pre, api):  # noqa: F811
    first = pre.job("pre_review")
    _coder_decline(api)
    pre.complete(first, _declined(), "fail")
    _end_arbitrations(api)
    api.fake.pulls[("acme/app", 12)]["head"]["sha"] = MOVED
    assert _packet(api, pre.job("pre_review")["job_id"])["anchors"] == []


def _unlabel(api, sender):
    pull = api.fake.pulls[("acme/app", 12)]
    pull["labels"] = [lb for lb in pull["labels"] if lb.get("name") != "needs-human"]
    r = api.webhook(
        "atc",
        "pull_request",
        {
            "repository": {
                "id": 8601,
                "full_name": "acme/app",
                "default_branch": "main",
            },
            "sender": sender,
            "action": "unlabeled",
            "label": {"name": "needs-human"},
            "pull_request": api.fake.pulls[("acme/app", 12)],
        },
    )
    assert r.status_code == 200, r.text
    return r.json()["outcome"]


def test_a_person_removing_needs_human_resumes_a_capped_draft(pre, api):  # noqa: F811
    """The cap's hand-off on an unchanged head: a write-access person's
    removal starts a fresh bounded sequence instead of re-capping at once."""
    for _ in range(2):
        pre.complete(pre.job("pre_review"), _retryable(), "fail")
    assert _create(pre)["state"] == "needs_human"
    api.fake.permissions[("acme/app", "bob")] = "write"
    _unlabel(api, {"login": "bob", "type": "User"})
    assert _counter(api, pre.project)[0] == 0
    resumed = pre.runner.claim().json()["job"]
    assert resumed["kind"] == "pre_review"


def test_a_bot_or_reader_removing_needs_human_does_not_resume(pre, api):  # noqa: F811
    for _ in range(2):
        pre.complete(pre.job("pre_review"), _retryable(), "fail")
    _unlabel(api, {"login": "autop-atc[bot]", "type": "Bot"})
    api.fake.permissions[("acme/app", "eve")] = "read"
    _unlabel(api, {"login": "eve", "type": "User"})
    assert _counter(api, pre.project)[0] == 2


def _implement_statuses(api):
    return [
        (s["state"], s["description"])
        for s in api.fake.statuses.get(("acme/app", SHA), [])
        if s["context"].endswith("implement")
    ]


def test_a_pre_review_approval_supersedes_an_implement_failure(
    pre,  # noqa: F811
    api,
    statuses,
):
    """runner#15: a C9 blocked run left `implement: failure` on the draft's
    head; once an independent pre-review approves that head, the stale
    failure must not hold automerge."""
    from atc.github import issues as gh_issues

    api.fake.statuses.setdefault(("acme/app", SHA), []).append(
        {
            "app": "atc",
            "context": gh_issues.status_context("implement"),
            "state": "failure",
            "description": "implementation blocked",
        }
    )
    r = pre.complete(pre.job("pre_review"), pre_block())
    assert r.json()["job_state"] == "succeeded"
    assert _implement_statuses(api)[-1] == (
        "success",
        outcomes_pr.IMPLEMENT_SUPERSEDED_NOTE,
    )


def test_a_pre_review_approval_leaves_a_passing_implement_status(
    pre,  # noqa: F811
    api,
    statuses,
):
    pre.complete(pre.job("pre_review"), pre_block())
    assert _implement_statuses(api) == []


def test_a_withheld_pre_review_leaves_the_implement_status(pre, api, statuses):  # noqa: F811
    pre.complete(pre.job("pre_review"), _declined(), "fail")
    assert _implement_statuses(api) == []


# ── spec 017: the job reports the run, not the gate ─────────────────────────


def _pre_review_statuses(api, sha=SHA):
    return [
        (s["state"], s["description"])
        for s in api.fake.statuses.get(("acme/app", sha), [])
        if s["context"].endswith("pre_review")
    ]


def _publication_writes(api):
    return [
        w
        for w in api.fake.writes
        if w["what"] in {"ready", "labels", "requested_reviewers"}
    ]


def test_approving_pre_review_reports_files_it_did_not_read(
    pre,  # noqa: F811
    api,
    statuses,
):
    path = "generated/api[1]*.pb.go"
    job = pre.job("pre_review")
    r = pre.complete(job, pre_block(unreviewed_oversized=[path]))
    assert r.json()["job_state"] == "succeeded"
    assert api.fake.pulls[("acme/app", 12)]["draft"] is False
    assert _pre_review_statuses(api) == [
        ("pending", "pre-reviewing…"),
        ("success", "pre-review approved; 1 file(s) not pre-reviewed (size)"),
    ]
    (comment,) = _comments(api)
    body = comment["body"]
    assert body.startswith("<!-- autop -->\n## Pre-review did not read every file")
    assert '"generated/api[1]*.pb.go"' in body
    assert '`review.skip_files`: ["generated/api[[]1[]][*].pb.go"]' in body
    assert "final review cannot approve this PR" in body
    assert "excluded by `review.skip_files` or the PR is split" in body


def test_non_approving_pre_review_ignores_oversized_coverage(
    pre,  # noqa: F811
    api,
    statuses,
):
    report = _declined()
    report["pre_review"]["unreviewed_oversized"] = ["generated/api.pb.go"]
    r = pre.complete(pre.job("pre_review"), report, "fail")
    assert r.json()["job_state"] == "failed"
    assert api.fake.pulls[("acme/app", 12)]["draft"] is True
    assert _comments(api) == []
    assert _pre_review_statuses(api) == [
        ("pending", "pre-reviewing…"),
        ("failure", verdicts.PRE_REVIEW_HELD_NOTE),
    ]


@pytest.mark.parametrize(
    "malformed",
    ["generated/api.pb.go", [""], ["generated/api.pb.go", 7]],
)
def test_approving_pre_review_ignores_malformed_oversized_coverage(
    pre,  # noqa: F811
    api,
    statuses,
    malformed,
):
    report = pre_block(unreviewed_oversized=malformed)
    r = pre.complete(pre.job("pre_review"), report)
    assert r.json()["job_state"] == "succeeded"
    assert api.fake.pulls[("acme/app", 12)]["draft"] is False
    assert _comments(api) == []
    assert _pre_review_statuses(api) == [
        ("pending", "pre-reviewing…"),
        ("success", "pre-review approved"),
    ]


def test_a_changes_requested_verdict_without_blockers_succeeds_and_keeps_the_draft(
    pre,  # noqa: F811
    api,
    statuses,
):
    job = pre.job("pre_review")
    r = pre.complete(job, pre_block(verdict="REQUEST_CHANGES"))
    assert r.json()["job_state"] == "succeeded"
    note = outcomes_pr.PRE_REVIEW_CHANGES_NOTE
    assert note == "pre-review requested changes; still draft"
    assert _job_row(api, job["job_id"]) == {"state": "succeeded", "note": note}
    assert _attempt_state(api, job) == "succeeded"
    assert pre.attempt_outcome(job)["posted"]["state"] == "withheld"
    pull = api.fake.pulls[("acme/app", 12)]
    assert pull["draft"] is True and pull["labels"] == []
    assert _comments(api) == [] and _publication_writes(api) == []
    assert pre.posts(job["job_id"])["state"] == "withheld"
    assert _pre_review_statuses(api)[-1] == ("failure", note)
    assert _counter(api, pre.project)[0] == 1


@pytest.mark.parametrize("author", ["alice", "autop-coder"])
def test_a_pushed_repair_queues_one_fresh_review_even_after_a_coder_sweep(
    pre,  # noqa: F811
    api,
    statuses,
    author,
):
    api.fake.pulls[("acme/app", 12)]["author"] = {
        "login": author,
        "__typename": "Bot" if author == "autop-coder" else "User",
    }
    api.fake.pulls[("acme/app", 12)]["created_at"] = "2026-01-01T00:00:00Z"
    api.fake.pulls[("acme/app", 12)]["labels"] = [{"name": "autop"}]
    job = pre.job("pre_review")
    api.fake.pulls[("acme/app", 12)]["head"]["sha"] = MOVED
    block = pre_block(
        verdict="REQUEST_CHANGES",
        blockers=True,
        fix={"ok": True, "declined": False, "pushed_sha": MOVED},
    )
    r = pre.complete(job, block)
    assert r.json()["job_state"] == "succeeded"
    note = outcomes_pr.PRE_REVIEW_REPAIRED_NOTE
    assert note == "pre-review repair pushed; awaiting a fresh review of the new head"
    assert _job_row(api, job["job_id"]) == {"state": "succeeded", "note": note}
    assert _attempt_state(api, job) == "succeeded"
    assert _pre_review_statuses(api)[-1] == ("pending", note)
    # C27/C46: the charge stays, the completed push is not pinned (the
    # evidence stays the reviewed head), so the new head's review is queued.
    assert _counter(api, pre.project) == (1, {"head": SHA})
    assert api.fake.pulls[("acme/app", 12)]["draft"] is True
    assert _comments(api) == [] and _publication_writes(api) == []
    before_sweep = _pre_review_jobs(api)
    assert [review["state"] for review in before_sweep] == ["succeeded", "queued"]
    assert before_sweep[-1]["packet"]["pr"]["head_sha"] == MOVED
    if author == "autop-coder":
        project = WorkspaceStore(api.db, pre.who.workspace_id).project(pre.project)
        report = sweep.run(api.app.state.services, project)
        assert report["dispatched"] == [
            {"kind": "pre_review", "target": "acme/app#12", "state": "queued"}
        ]
        pre.run_actions()
    reviews = _pre_review_jobs(api)
    assert [review["id"] for review in reviews] == [r["id"] for r in before_sweep]
    assert [review["state"] for review in reviews] == ["succeeded", "queued"]
    assert reviews[-1]["packet"]["pr"]["head_sha"] == MOVED


@pytest.mark.parametrize(
    "live_change", ["hold", "closed", "ready", "paused", "reviewed"]
)
def test_a_repaired_head_is_rechecked_before_its_followup_is_queued(
    pre,  # noqa: F811
    api,
    monkeypatch,
    live_change,
):
    from atc import actions

    job = pre.job("pre_review")
    api.fake.pulls[("acme/app", 12)]["head"]["sha"] = MOVED
    block = pre_block(
        verdict="REQUEST_CHANGES",
        blockers=True,
        fix={"ok": True, "declined": False, "pushed_sha": MOVED},
    )
    with monkeypatch.context() as patch:
        patch.setattr(actions, "run_due", lambda *_args, **_kwargs: 0)
        assert pre.complete(job, block).json()["job_state"] == "succeeded"
    pull = api.fake.pulls[("acme/app", 12)]
    if live_change == "hold":
        pull["labels"].append({"name": "needs-human"})
    elif live_change == "closed":
        pull["state"] = "closed"
    elif live_change == "paused":
        api.db.execute(
            "UPDATE projects SET status = 'paused' WHERE id = %s", (pre.project,)
        )
    elif live_change == "reviewed":
        api.fake.comments[("acme/app", 12)] = [
            {
                "id": 9012,
                "user": {"login": "autop-reviewer[bot]"},
                "body": f"<!-- autop-pre-review verdict=APPROVE commit={MOVED} -->",
                "created_at": "2026-12-15T00:00:00Z",
            }
        ]
    else:
        pull["draft"] = False
    pre.run_actions()
    assert len(_pre_review_jobs(api)) == 1


def test_a_repaired_head_at_the_round_cap_gets_the_existing_handoff(api):
    api.fake.add_pull("acme/app", 12, sha=SHA, draft=True, labels=())
    world = FlowWorld(
        api,
        {
            **PRE_CONFIG,
            "limits": {"pre_review_rounds": 1},
        },
    )
    first = world.job("pre_review", pr=12)
    api.fake.pulls[("acme/app", 12)]["head"]["sha"] = MOVED
    report = pre_block(
        verdict="REQUEST_CHANGES",
        blockers=True,
        fix={"ok": True, "declined": False, "pushed_sha": MOVED},
    )
    assert world.report(first, report).json()["job_state"] == "succeeded"
    reviews = _pre_review_jobs(api)
    assert [job["state"] for job in reviews] == ["succeeded", "skipped"]
    assert reviews[-1]["packet"]["pr"]["head_sha"] == MOVED
    assert world.state(reviews[-1]["id"])["note"] == pre_review_cap.HANDOFF_NOTE
    assert world.counter(gates.pre_review_rounds_key("acme/app", 12)) == 0
    assert world.counter(KEY) == 0
    assert api.fake.pulls[("acme/app", 12)]["draft"] is False


def test_a_pushed_repair_on_an_unhealthy_runtime_keeps_the_failed_retry(
    pre,  # noqa: F811
    api,
    statuses,
    monkeypatch,
):
    """FR-006: an unhealthy reviewer runtime keeps today's `failed` retry even
    when the runner completed a repair with a valid pushed head."""
    monkeypatch.setattr(outcomes_pr.review_runtime, "settle", lambda *_: True)
    job = pre.job("pre_review")
    api.fake.pulls[("acme/app", 12)]["head"]["sha"] = MOVED
    block = pre_block(
        verdict="REQUEST_CHANGES",
        blockers=True,
        fix={"ok": True, "declined": False, "pushed_sha": MOVED},
    )
    r = pre.complete(job, block)
    assert r.json()["job_state"] == "failed"
    note = outcomes_pr.PRE_REVIEW_RETRY_NOTE
    assert _job_row(api, job["job_id"]) == {"state": "failed", "note": note}
    assert _pre_review_statuses(api)[-1] == ("pending", note)
    assert outcomes_pr.PRE_REVIEW_REPAIRED_NOTE not in [
        d for _, d in _pre_review_statuses(api)
    ]
    # The repair itself completed: its push is a moved head, not pinned (C27).
    assert _counter(api, pre.project) == (1, {"head": SHA})
    assert api.fake.pulls[("acme/app", 12)]["draft"] is True
    assert len(_pre_review_jobs(api)) == 1


def test_a_completed_repair_without_a_valid_pushed_head_is_not_a_pushed_repair(
    pre,  # noqa: F811
    api,
    statuses,
):
    """FR-003: a truthy `pushed_sha` that is no commit ID proves no new head,
    so the run keeps today's retry handling instead of the repaired note."""
    job = pre.job("pre_review")
    block = pre_block(
        verdict="REQUEST_CHANGES",
        blockers=True,
        fix={"ok": True, "declined": False, "pushed_sha": "not-a-commit"},
    )
    r = pre.complete(job, block)
    assert r.json()["job_state"] == "failed"
    note = outcomes_pr.PRE_REVIEW_RETRY_NOTE
    assert _job_row(api, job["job_id"]) == {"state": "failed", "note": note}
    assert _attempt_state(api, job) == "failed"
    assert _pre_review_statuses(api)[-1] == ("pending", note)
    assert outcomes_pr.PRE_REVIEW_REPAIRED_NOTE not in [
        d for _, d in _pre_review_statuses(api)
    ]
    assert _counter(api, pre.project) == (1, {"head": SHA})
    assert api.fake.pulls[("acme/app", 12)]["draft"] is True
    assert _comments(api) == [] and _publication_writes(api) == []


def test_a_declined_repair_succeeds_and_keeps_the_draft(
    pre,  # noqa: F811
    api,
    statuses,
):
    job = pre.job("pre_review")
    block = pre_block(
        verdict="REQUEST_CHANGES",
        blockers=True,
        fix={"ok": True, "declined": True, "pushed_sha": ""},
    )
    r = pre.complete(job, block)
    assert r.json()["job_state"] == "succeeded"
    note = outcomes_pr.PRE_REVIEW_DECLINED_NOTE
    assert note == "pre-review repair declined; still draft"
    assert _job_row(api, job["job_id"]) == {"state": "succeeded", "note": note}
    assert _pre_review_statuses(api)[-1] == ("failure", note)
    assert _counter(api, pre.project) == (1, {"head": SHA, "declined": SHA})
    pull = api.fake.pulls[("acme/app", 12)]
    assert pull["draft"] is True and pull["labels"] == []
    assert _publication_writes(api) == []
    assert len(_pre_review_jobs(api)) == 1


def test_succeeded_changes_requested_runs_spend_the_head_allowance(pre, api):  # noqa: F811
    for _ in range(2):
        r = pre.complete(pre.job("pre_review"), pre_block(verdict="REQUEST_CHANGES"))
        assert r.json()["job_state"] == "succeeded"
    assert _counter(api, pre.project)[0] == 2
    third = _create(pre)
    assert (third["state"], third["note"]) == (
        "needs_human",
        gates.PRE_REVIEW_HEAD_CAP_NOTE,
    )
    assert api.fake.pulls[("acme/app", 12)]["draft"] is True
    body = _comments(api)[-1]["body"]
    assert (
        "Autop stopped pre-reviewing after 2 attempts without a new PR head. "
        "Push a new commit, then remove the needs-human label to resume."
    ) in body


def test_failed_no_verdict_jobs_hand_off_with_the_public_failure(
    pre,  # noqa: F811
    api,
    statuses,
):
    reason = "read repository acme/runner: fetch failed for main: Repository not found"
    for _ in range(2):
        job = pre.job("pre_review")
        response = pre.runner.lease(
            job,
            "fail",
            outcome={"note": reason, "setup": "read_repo_checkout"},
            effect_free=True,
        )
        assert response.json()["job_state"] == "failed"
        assert _pre_review_statuses(api)[-1] == ("failure", reason)

    assert _create(pre)["state"] == "needs_human"
    body = _comments(api)[-1]["body"]
    assert f"> {reason}" in body
    assert "Fix the underlying failure, then remove the needs-human label" in body
    assert "Push a new commit" not in body


def test_a_succeeded_changes_requested_run_is_no_retrospective_incident(pre, api):  # noqa: F811
    pre.complete(pre.job("pre_review"), pre_block(verdict="REQUEST_CHANGES"))
    project = WorkspaceStore(api.db, pre.who.workspace_id).project(pre.project)
    evidence = retro.compile_evidence(
        api.app.state.services,
        project,
        now=dt.datetime.now(dt.UTC) + dt.timedelta(seconds=1),
    )
    assert evidence["incidents"] == []


def test_a_withheld_approval_keeps_its_reason_and_fails(pre, api, statuses):  # noqa: F811
    """FR-007: only the changes-requested withhold is a succeeded run; an
    approval the poster could not publish keeps its own reason."""
    job = pre.job("pre_review")
    api.fake.pulls[("acme/app", 12)]["head"]["sha"] = MOVED
    r = pre.complete(job, pre_block())
    assert r.json()["job_state"] == "failed"
    row = _job_row(api, job["job_id"])
    assert row["state"] == "failed" and "head moved" in row["note"]
    assert _pre_review_statuses(api)[-1] == ("failure", row["note"])


def test_a_refused_pre_review_post_still_fails(pre, api):  # noqa: F811
    job = pre.job("pre_review")
    with api.db.transaction() as conn:
        conn.execute("UPDATE projects SET status = 'paused'")
    r = pre.complete(job, pre_block(verdict="REQUEST_CHANGES"))
    assert r.json()["job_state"] == "failed"
    assert pre.attempt_outcome(job)["posted"]["state"] == "refused"
    assert api.fake.pulls[("acme/app", 12)]["draft"] is True


def test_a_failed_repair_reported_as_a_verdict_still_fails(pre, api):  # noqa: F811
    job = pre.job("pre_review")
    block = pre_block(
        verdict="REQUEST_CHANGES", blockers=True, fix={"ok": False, "pushed_sha": ""}
    )
    assert pre.complete(job, block).json()["job_state"] == "failed"
    # The poster and the settler agree: the attempt fails with the job.
    assert _attempt_state(api, job) == "failed"
    row = _job_row(api, job["job_id"])
    assert row == {"state": "failed", "note": verdicts.PRE_REVIEW_HELD_NOTE}
    assert api.fake.pulls[("acme/app", 12)]["draft"] is True


def test_lost_leases_on_an_unchanged_head_never_spend_the_cap(pre, api):  # noqa: F811
    """Control C47 (atc#68): a lease lost while the PR head stayed put had no
    effect; reconcile requeues it and refunds its claim charge, so repeated
    losses (a sleeping runner) never hand the draft off as exhausted. The
    job's own attempt budget still ends it; a fresh pre-review is not capped."""
    job = pre.job("pre_review")
    for loss in range(3):
        assert _counter(api, pre.project)[0] == 1
        api.db.execute(
            "UPDATE leases SET expires_at = CURRENT_TIMESTAMP - INTERVAL '1 second' "
            "WHERE job_id = %s",
            (job["job_id"],),
        )
        assert expire_leases(api.db) == 1
        assert reconcile.resolve(api.app.state.services) == 1
        assert _counter(api, pre.project)[0] == 0
        if loss < 2:
            assert pre.runner.claim().json()["job"]["job_id"] == job["job_id"]
    assert _job_row(api, job["job_id"])["state"] == "exhausted"
    assert _create(pre)["state"] == "queued"


def _reviewer_mention(api, body, *, assoc="OWNER", login="bob", user_type="User"):
    r = api.webhook(
        "atc",
        "issue_comment",
        {
            "repository": {
                "id": 8601,
                "full_name": "acme/app",
                "default_branch": "main",
            },
            "sender": {"login": login, "type": user_type},
            "action": "created",
            "issue": {"number": 12, "pull_request": {}, "labels": [], "state": "open"},
            "comment": {
                "id": 700,
                "body": body,
                "user": {"login": login, "type": user_type},
                "author_association": assoc,
            },
        },
    )
    assert r.status_code == 200, r.text


def _capped(pre, api):  # noqa: F811
    for _ in range(2):
        pre.complete(pre.job("pre_review"), _retryable(), "fail")
    assert _create(pre)["state"] == "needs_human"
    labels = [lb["name"] for lb in api.fake.pulls[("acme/app", 12)]["labels"]]
    assert "needs-human" in labels


RULING = "@autop-reviewer FR-012 does not apply to the allowlist; review the rest."


def test_a_maintainer_ruling_on_a_capped_draft_resumes_its_pre_review(pre, api):  # noqa: F811
    """Control C48 (atc#69): the ruling reaches the draft's gate. The counter
    resets, the hold comes off, and one pre-review carries the note in the
    reviewer's `prompt_append`; no forced pr_review races it."""
    _capped(pre, api)
    api.fake.permissions[("acme/app", "bob")] = "write"
    _reviewer_mention(api, RULING)
    assert _counter(api, pre.project)[0] == 0
    job = pre.runner.claim().json()["job"]
    assert job["kind"] == "pre_review"
    append = job["packet"]["prompt_append"]
    assert "MAINTAINER NOTE" in append and "FR-012 does not apply" in append
    assert pre.runner.claim().json()["job"] is None  # no forced pr_review
    labels = [lb["name"] for lb in api.fake.pulls[("acme/app", 12)]["labels"]]
    assert "needs-human" not in labels


@pytest.mark.parametrize(
    ("assoc", "login", "user_type"),
    [("CONTRIBUTOR", "eve", "User"), ("NONE", "eve", "User")],
)
def test_a_non_maintainer_mention_does_not_resume_a_capped_draft(
    pre,  # noqa: F811
    api,
    assoc,
    login,
    user_type,
):
    _capped(pre, api)
    _reviewer_mention(api, RULING, assoc=assoc, login=login, user_type=user_type)
    assert _counter(api, pre.project)[0] == 2
    assert pre.runner.claim().json()["job"] is None


def _repair_rounds(pre, api, n, *, final_body=None, suppress_last_followup=False):  # noqa: F811
    """`n` completed review-and-repair rounds, each pushing a new head."""
    for i in range(n):
        job = pre.job("pre_review")
        head = f"{i + 1:x}" * 40
        api.fake.pulls[("acme/app", 12)]["head"]["sha"] = head[:40]
        body = final_body if final_body is not None and i == n - 1 else "- [NIT] x — y"
        done = pre_block(
            "verdict",
            head_sha=job["packet"]["pr"]["head_sha"],
            verdict="REQUEST_CHANGES",
            body=body,
            blockers=True,
            fix={"ok": True, "declined": False, "pushed_sha": head[:40]},
        )
        if suppress_last_followup and i == n - 1:
            from unittest import mock

            from atc import actions

            with mock.patch.object(actions, "run_due", return_value=0):
                response = pre.complete(job, done)
            api.db.execute(
                "DELETE FROM plane_actions WHERE job_id = %s AND kind = 'enqueue'",
                (job["job_id"],),
            )
            pre.run_actions()
        else:
            response = pre.complete(job, done)
        assert response.json()["job_state"] == "succeeded"


ISSUE = 7
REVIEWER_BOT = "autop-reviewer[bot]"
FINDINGS = "- [BLOCKING] app.py:3 — the retry never stops\n- [NIT] app.py:9 — naming"


def _handed(api, config=None, *, base="main", final_body=None):
    """Spec 040: a draft linked natively to an open issue in In Progress,
    after `MAX_PRE_REVIEW_ROUNDS` repair rounds, with the Reviewer App's
    newest changes-requested review on the PR."""
    from atc.flows.outcomes import MAX_PRE_REVIEW_ROUNDS

    pull = api.fake.add_pull("acme/app", 12, sha=SHA, draft=True, labels=(), base=base)
    pull["closes"] = [ISSUE]
    api.fake.issues[("acme/app", ISSUE)] = {
        "number": ISSUE,
        "state": "open",
        "body": "work",
        "labels": [],
    }
    world = World(api, {**PRE_CONFIG, **(config or {})})
    api.fake.add_card("acme", 1, "acme/app", ISSUE, status="In Progress")
    _repair_rounds(
        world,
        api,
        MAX_PRE_REVIEW_ROUNDS,
        final_body=final_body,
        suppress_last_followup=True,
    )
    _review(api, FINDINGS)
    return world


def _review(api, body, submitted="2999-01-01T00:00:00Z"):
    api.fake.reviews.setdefault(("acme/app", 12), []).append(
        {
            "id": 9000 + len(api.fake.reviews[("acme/app", 12)]),
            "user": {"login": REVIEWER_BOT},
            "state": "CHANGES_REQUESTED",
            "body": body,
            "commit_id": api.fake.pulls[("acme/app", 12)]["head"]["sha"],
            "submitted_at": submitted,
        }
    )


def _create_for_issue(world):
    r = world.who.post(
        world.who.ws(f"/projects/{world.project}/jobs"),
        json={"kind": "pre_review", "repo_id": 8601, "pr": 12, "issue": ISSUE},
    )
    assert r.status_code == 201, r.text
    return r.json()


def _planned(api, job_id):
    with api.db.transaction() as conn:
        rows = conn.execute(
            "SELECT kind, state, last_error, result FROM plane_actions "
            "WHERE job_id = %s ORDER BY seq",
            (job_id,),
        ).fetchall()
    return [dict(row) for row in rows]


def _handoff_comment(api):
    (comment,) = [c for c in _comments(api) if "<!-- autop-action" in c["body"]]
    return comment["body"]


def _requests(api):
    return [w["body"] for w in api.fake.writes if w["what"] == "requested_reviewers"]


def _rounds(api, project):
    with api.db.transaction() as conn:
        row = conn.execute(
            "SELECT attempts FROM retry_state WHERE scope = %s AND state_key = %s",
            (project, "pre_review_rounds:acme/app#12"),
        ).fetchone()
    return int(row["attempts"]) if row else 0


def _round_evidence(api, world):
    with api.db.transaction() as conn:
        return counters.evidence(
            conn,
            world.who.workspace_id,
            world.project,
            gates.pre_review_rounds_key("acme/app", 12),
        )


def _comment_payload(api, job_id):
    with api.db.transaction() as conn:
        row = conn.execute(
            "SELECT payload FROM plane_actions WHERE job_id = %s AND kind = 'comment'",
            (job_id,),
        ).fetchone()
    return dict(row["payload"])


def test_pushed_repair_stores_blocking_lines_and_head(pre, api):  # noqa: F811
    job = pre.job("pre_review")
    reviewed = job["packet"]["pr"]["head_sha"]
    api.fake.pulls[("acme/app", 12)]["head"]["sha"] = MOVED
    body = (
        "- [BLOCKING] app.py:3 — retry forever\n"
        "- [SHOULD] app.py:4 — rename this\n"
        "- [BLOCKING] db.py:8 — transaction is split"
    )
    report = pre_block(
        "verdict",
        head_sha=reviewed,
        verdict="REQUEST_CHANGES",
        body=body,
        blockers=True,
        fix={"ok": True, "declined": False, "pushed_sha": MOVED},
    )
    assert pre.complete(job, report).json()["job_state"] == "succeeded"
    assert _round_evidence(api, pre) == {
        "blockers": (
            "- [BLOCKING] app.py:3 — retry forever\n"
            "- [BLOCKING] db.py:8 — transaction is split"
        ),
        "head": reviewed.lower(),
    }


def test_handoff_comment_quotes_stored_findings(api, monkeypatch):
    from atc.flows import pre_review_cap

    world = _handed(api)
    stored = "- [BLOCKING] worker.py:7 — retry forever"
    with api.db.transaction() as conn:
        counters.set_evidence(
            conn,
            world.who.workspace_id,
            world.project,
            gates.pre_review_rounds_key("acme/app", 12),
            {"blockers": stored, "head": SHA},
        )

    def unexpected_read(*_args, **_kwargs):
        raise AssertionError("stored findings must avoid a GitHub reviews read")

    monkeypatch.setattr(pre_review_cap.pulls, "reviews", unexpected_read)
    capped = _create_for_issue(world)
    payload = _comment_payload(api, capped["id"])
    assert payload["stored_blockers"] == stored
    body = _handoff_comment(api)
    assert f"````text\n{stored}\n````" in body
    assert pre_review_cap.NO_FINDINGS_LINE not in body


def test_handoff_without_stored_findings_reads_reviews(api, monkeypatch):
    from atc.flows import pre_review_cap

    world = _handed(api)
    real_reviews = pre_review_cap.pulls.reviews
    reads = []

    def recording_read(*args, **kwargs):
        reads.append((args, kwargs))
        return real_reviews(*args, **kwargs)

    monkeypatch.setattr(pre_review_cap.pulls, "reviews", recording_read)
    capped = _create_for_issue(world)
    assert reads and "stored_blockers" not in _comment_payload(api, capped["id"])
    body = _handoff_comment(api)
    assert "- [BLOCKING] app.py:3 — the retry never stops" in body
    assert pre_review_cap.NO_FINDINGS_LINE not in body


def test_stored_findings_are_redacted(api):
    token = "ghp_" + "Z" * 36
    finding = f"- [BLOCKING] auth.py:5 — leaked {token}"
    world = _handed(api, final_body=finding)
    evidence = _round_evidence(api, world)
    assert token not in str(evidence) and "[redacted]" in evidence["blockers"]
    capped = _create_for_issue(world)
    payload = _comment_payload(api, capped["id"])
    body = _handoff_comment(api)
    assert token not in str(payload)
    assert token not in body and "[redacted]" in body


def test_stored_findings_are_clipped_with_marker(api):
    from atc.flows import review_context as rc

    finding = "- [BLOCKING] big.py:1 — " + "x" * (rc.PRIOR_CONTEXT_MAX_BYTES + 1_000)
    world = _handed(api, final_body=finding)
    stored = _round_evidence(api, world)["blockers"]
    assert len(stored.encode()) <= rc.PRIOR_CONTEXT_MAX_BYTES
    assert stored.endswith(
        f"[… truncated by the receiver at {rc.PRIOR_CONTEXT_MAX_BYTES} bytes]"
    )


def test_approval_and_handoff_clear_stored_findings(pre, api):  # noqa: F811
    from atc.flows.outcomes import MAX_PRE_REVIEW_ROUNDS

    job = pre.job("pre_review")
    api.fake.pulls[("acme/app", 12)]["head"]["sha"] = MOVED
    report = pre_block(
        "verdict",
        head_sha=SHA,
        verdict="REQUEST_CHANGES",
        body="- [BLOCKING] app.py:3 — retry forever",
        blockers=True,
        fix={"ok": True, "declined": False, "pushed_sha": MOVED},
    )
    pre.complete(job, report)
    assert _round_evidence(api, pre)["blockers"]
    approval = pre.job("pre_review")
    pre.complete(approval, pre_block(head_sha=MOVED))
    assert _round_evidence(api, pre) == {}

    pull = api.fake.pulls[("acme/app", 12)]
    pull.update(draft=True, closes=[ISSUE])
    pull["head"]["sha"] = "e" * 40
    api.fake.issues[("acme/app", ISSUE)] = {
        "number": ISSUE,
        "state": "open",
        "body": "work",
        "labels": [],
    }
    api.fake.add_card("acme", 1, "acme/app", ISSUE, status="In Progress")
    _repair_rounds(
        pre,
        api,
        MAX_PRE_REVIEW_ROUNDS,
        final_body="- [BLOCKING] db.py:8 — transaction is split",
        suppress_last_followup=True,
    )
    _review(api, FINDINGS)
    assert _round_evidence(api, pre)["blockers"]
    _create_for_issue(pre)
    assert _round_evidence(api, pre) == {}


def test_no_blocking_or_no_push_keeps_stored_findings(pre, api):  # noqa: F811
    first = pre.job("pre_review")
    api.fake.pulls[("acme/app", 12)]["head"]["sha"] = MOVED
    pre.complete(
        first,
        pre_block(
            "verdict",
            head_sha=SHA,
            verdict="REQUEST_CHANGES",
            body="- [BLOCKING] app.py:3 — retry forever",
            blockers=True,
            fix={"ok": True, "declined": False, "pushed_sha": MOVED},
        ),
    )
    original = _round_evidence(api, pre)

    second = pre.job("pre_review")
    next_head = "c" * 40
    api.fake.pulls[("acme/app", 12)]["head"]["sha"] = next_head
    pre.complete(
        second,
        pre_block(
            "verdict",
            head_sha=MOVED,
            verdict="REQUEST_CHANGES",
            body="- [SHOULD] app.py:4 — rename this",
            blockers=True,
            fix={"ok": True, "declined": False, "pushed_sha": next_head},
        ),
    )
    assert _round_evidence(api, pre) == original

    third = pre.job("pre_review")
    pre.complete(
        third,
        pre_block(
            verdict="REQUEST_CHANGES",
            head_sha=next_head,
            body="- [BLOCKING] new.py:1 — no repair was pushed",
            blockers=True,
        ),
    )
    assert _round_evidence(api, pre) == original


def test_the_round_cap_hands_the_draft_to_review_with_its_findings(api):
    """Spec 040 S1/S2 (C50 narrowed): six productive rounds are a judgment
    call for a human reviewer, not a `needs-human` hold."""
    from atc.flows import pre_review_cap

    world = _handed(api, {"obligatory_reviewers": {"acme/app": ["bob"]}})
    head = api.fake.pulls[("acme/app", 12)]["head"]["sha"]
    capped = _create_for_issue(world)
    assert (capped["state"], capped["note"]) == ("skipped", pre_review_cap.HANDOFF_NOTE)
    planned = _planned(api, capped["id"])
    assert [a["kind"] for a in planned] == ["comment", "ready", "card", "reviewers"]
    assert [a["state"] for a in planned] == ["done"] * 4
    pull = api.fake.pulls[("acme/app", 12)]
    assert pull["draft"] is False
    assert "needs-human" not in [lb["name"] for lb in pull["labels"]]
    with api.db.transaction() as conn:
        assert (
            conn.execute(
                "SELECT 1 FROM escalations WHERE reason = %s",
                (pre_review_cap.POLICY,),
            ).fetchone()
            is None
        )
    body = _handoff_comment(api)
    assert "after 6 review-and-repair rounds without an approval" in body
    assert "ready for review" in body and "human reviewers are requested" in body
    assert "````text\n- [BLOCKING] app.py:3 — the retry never stops\n````" in body
    assert "[NIT]" not in body and "@" not in body.split("<!--")[0]
    assert _requests(api) == [{"reviewers": ["bob"], "team_reviewers": []}]
    reason = issues.round_cap_reason(6)
    identity = f"acme/app\x0012\x00{head}\x00{reason.key}\x00bob"
    marker = issues.REQUEST_MARKER.format(
        key=hashlib.sha256(identity.encode()).hexdigest()
    )
    explanation = _comments(api)[-1]["body"]
    assert explanation.startswith(marker) and reason.text in explanation
    # The explanation exists before the request (spec 011).
    order = [w["what"] for w in api.fake.writes if w["number"] == 12]
    assert order.index("comments") < order.index("requested_reviewers")
    assert api.fake.card("acme", 1, "acme/app", ISSUE)["status"] == "Ready for Review"
    assert _counter(api, world.project) == (0, {"readied": head})
    assert _rounds(api, world.project) == 0


def test_the_round_cap_falls_back_to_the_target_human(api):
    """S3: no obligatory reviewers, an automerge target names the human."""
    world = _handed(
        api, {"automerge": {"target": [{"base": "main", "human_reviewer": "@carol"}]}}
    )
    _create_for_issue(world)
    assert _requests(api) == [{"reviewers": ["carol"], "team_reviewers": []}]
    assert api.fake.pulls[("acme/app", 12)]["draft"] is False


def test_the_round_cap_without_reviewers_still_readies_the_draft(api):
    """S3: neither configured: comment, ready and card, no request."""
    world = _handed(api)
    capped = _create_for_issue(world)
    planned = _planned(api, capped["id"])
    assert planned[-1]["result"] == {"note": "no reviewers configured"}
    assert _requests(api) == []
    assert _handoff_comment(api)
    assert api.fake.pulls[("acme/app", 12)]["draft"] is False
    assert api.fake.card("acme", 1, "acme/app", ISSUE)["status"] == "Ready for Review"


def test_the_round_cap_requests_reviewers_on_an_epic_base(api):
    """S4: C28's epic-base exemption does not apply to this hand-off."""
    world = _handed(
        api, {"obligatory_reviewers": {"acme/app": ["bob"]}}, base="epic/big"
    )
    _create_for_issue(world)
    assert _requests(api) == [{"reviewers": ["bob"], "team_reviewers": []}]


def _skipped_handoff(api, monkeypatch, between):
    """Plan the hand-off, run `between` (the change that lands between the
    gate's plan and its execution: the builder refuses a held issue and a
    closed PR), then execute the group."""
    from atc import actions

    world = _handed(api, {"obligatory_reviewers": {"acme/app": ["bob"]}})
    run_due = actions.run_due
    monkeypatch.setattr(actions, "run_due", lambda svc: 0)
    capped = _create_for_issue(world)
    between()
    run_due(api.app.state.services)
    assert capped["state"] == "skipped"
    comment, ready, card, reviewers = _planned(api, capped["id"])
    assert comment["state"] == "done" and _handoff_comment(api)
    assert ready["state"] == "skipped"
    # FR-002/S5: a skipped promotion skips the card move and the request.
    for rest in (card, reviewers):
        assert rest["state"] == "skipped"
        assert rest["last_error"] == "an earlier action of this group was skipped"
    assert api.fake.pulls[("acme/app", 12)]["draft"] is True
    assert api.fake.card("acme", 1, "acme/app", ISSUE)["status"] == "In Progress"
    assert _requests(api) == []
    return ready


def test_a_held_issue_keeps_the_capped_draft_a_draft(api, monkeypatch):
    """S5 (FR-008): the `ready` action keeps its hold check."""
    issue = api.fake.issues
    ready = _skipped_handoff(
        api,
        monkeypatch,
        lambda: issue[("acme/app", ISSUE)]["labels"].append({"name": "human-task"}),
    )
    assert "human-task" in ready["last_error"]


def test_a_closed_pr_skips_the_capped_hand_off(api, monkeypatch):
    """S5 (FR-008): a closed PR skips the promotion and the rest."""
    pulls = api.fake.pulls
    ready = _skipped_handoff(
        api, monkeypatch, lambda: pulls[("acme/app", 12)].update(state="closed")
    )
    assert ready["last_error"] == "PR is not open"


@pytest.mark.parametrize("kind", ["comment", "card"])
def test_a_skipped_hand_off_step_skips_every_later_row(api, monkeypatch, kind):
    """FR-002: every prerequisite gates the group, not only `ready`: a
    skipped comment or card move never lets the reviewer request run."""
    from atc import actions

    def skip(ctx, a):
        raise actions._Skip(f"{kind} withheld")

    monkeypatch.setitem(actions.HANDLERS, kind, skip)
    world = _handed(api, {"obligatory_reviewers": {"acme/app": ["bob"]}})
    capped = _create_for_issue(world)
    planned = _planned(api, capped["id"])
    kinds = [a["kind"] for a in planned]
    at = kinds.index(kind)
    assert planned[at]["state"] == "skipped"
    assert planned[at]["last_error"] == f"{kind} withheld"
    assert [a["state"] for a in planned[:at]] == ["done"] * at
    for rest in planned[at + 1 :]:
        assert rest["state"] == "skipped"
        assert rest["last_error"] == "an earlier action of this group was skipped"
    assert _requests(api) == []


def test_a_second_build_at_the_handed_head_plans_nothing(api):
    """S6 (FR-009): a stale pick of the same head comments only once."""
    from atc.flows import pre_review_cap

    world = _handed(api)
    _create_for_issue(world)
    api.fake.pulls[("acme/app", 12)]["draft"] = True  # the pick's stale view
    again = _create_for_issue(world)
    assert (again["state"], again["note"]) == (
        "skipped",
        pre_review_cap.ALREADY_HANDED_NOTE,
    )
    assert _planned(api, again["id"]) == []
    assert len([c for c in _comments(api) if "<!-- autop-action" in c["body"]]) == 1


def test_a_redrafted_new_head_starts_a_fresh_sequence(api):
    """S7: both counters were reset; the readied mark names the old head."""
    world = _handed(api)
    _create_for_issue(world)
    api.fake.pulls[("acme/app", 12)]["draft"] = True
    api.fake.pulls[("acme/app", 12)]["head"]["sha"] = "e" * 40
    fresh = _create_for_issue(world)
    assert fresh["state"] == "queued"
    assert _rounds(api, world.project) == 0


def test_the_round_cap_is_not_an_approval(api, statuses):
    """S8 (FR-010, C15): no approved evidence, no `success` status."""
    world = _handed(api)
    head = api.fake.pulls[("acme/app", 12)]["head"]["sha"]
    _create_for_issue(world)
    assert "approved" not in _counter(api, world.project)[1]
    assert "success" not in [state for state, _ in _pre_review_statuses(api, head)]


def test_quoted_findings_are_inert_redacted_and_clipped(api):
    """S9 (FR-005): mentions, tags, links and backtick runs stay inside a
    longer fence; secrets are redacted; the quote is clipped."""
    from atc.flows import review_context as rc

    world = _handed(api)
    token = "ghp_" + "Z" * 36
    lines = [
        "- [BLOCKING] ping @alice about <b>this</b> and [x](https://evil.example)",
        f"- [BLOCKING] a token {token} and a run `````` of backticks",
    ] + [f"- [BLOCKING] filler finding {i} " + "y" * 80 for i in range(80)]
    _review(api, "\n".join(lines), submitted="2999-06-01T00:00:00Z")
    _create_for_issue(world)
    body = _handoff_comment(api)
    fence = "`" * 7
    assert f"{fence}text\n" in body and body.count(fence) == 2
    quoted = body.split(f"{fence}text\n", 1)[1].split(f"\n{fence}", 1)[0]
    assert len(quoted.encode()) <= rc.PRIOR_CONTEXT_MAX_BYTES
    assert quoted.endswith(
        f"[… truncated by the receiver at {rc.PRIOR_CONTEXT_MAX_BYTES} bytes]"
    )
    assert token not in body and "[redacted]" in quoted
    assert "@alice" in quoted and "@" not in body.split(fence)[0]


def test_no_findings_say_so_instead_of_an_empty_fence(api):
    from atc.flows import pre_review_cap

    world = _handed(api)
    _review(api, "- [NIT] only a nit", submitted="2999-06-01T00:00:00Z")
    _create_for_issue(world)
    body = _handoff_comment(api)
    assert pre_review_cap.NO_FINDINGS_LINE in body and "```" not in body


def test_a_refused_findings_read_still_hands_the_draft_to_review(api, monkeypatch):
    """The quote is context: a refused reviews read says so instead of
    failing the comment and skipping the rest of the hand-off."""
    from atc.flows import pre_review_cap
    from atc.github.client import GitHubError

    def refused(*_args, **_kwargs):
        raise GitHubError(403, "GET /repos/{repo}/pulls/{number}/reviews")

    world = _handed(api)
    monkeypatch.setattr(pre_review_cap.pulls, "reviews", refused)
    _create_for_issue(world)
    assert pre_review_cap.NO_FINDINGS_LINE in _handoff_comment(api)
    assert api.fake.pulls[("acme/app", 12)]["draft"] is False


def test_no_reviewer_app_review_says_so_and_still_hands_off(api):
    """S9 (FR-005): the PR has no changes-requested review by the Reviewer
    App at all (a person's review is not quoted)."""
    from atc.flows import pre_review_cap

    world = _handed(api)
    api.fake.reviews[("acme/app", 12)] = [
        {
            "id": 9500,
            "user": {"login": "bob"},
            "state": "CHANGES_REQUESTED",
            "body": "- [BLOCKING] app.py:1 — a person's finding",
            "commit_id": api.fake.pulls[("acme/app", 12)]["head"]["sha"],
            "submitted_at": "2999-06-01T00:00:00Z",
        }
    ]
    _create_for_issue(world)
    body = _handoff_comment(api)
    assert pre_review_cap.NO_FINDINGS_LINE in body and "```" not in body
    assert "a person's finding" not in body
    assert api.fake.pulls[("acme/app", 12)]["draft"] is False


def test_an_ambiguous_newest_review_says_so_and_still_hands_off(api):
    """FR-005 edge case: two newest Reviewer App candidates share one
    timestamp, so neither is quoted."""
    from atc.flows import pre_review_cap

    world = _handed(api)
    _review(api, "- [BLOCKING] a.py:1 — first", submitted="2999-06-01T00:00:00Z")
    _review(api, "- [BLOCKING] b.py:1 — second", submitted="2999-06-01T00:00:00Z")
    _create_for_issue(world)
    body = _handoff_comment(api)
    assert pre_review_cap.NO_FINDINGS_LINE in body and "```" not in body
    assert "first" not in body and "second" not in body
    assert api.fake.pulls[("acme/app", 12)]["draft"] is False


def test_a_cut_quote_that_redaction_shrinks_keeps_the_clip_marker(api):
    """S9 (FR-005): more than the read bound of credential-heavy findings,
    which redaction shrinks back under the clip bound, still announces the
    cut with the plane's clip marker."""
    from atc.flows import review_context as rc

    world = _handed(api)
    token = "ghp_" + "Q" * 60
    lines = [f"- [BLOCKING] {token}" for _ in range(400)]
    assert len("\n".join(lines)) > 2 * rc.PRIOR_CONTEXT_MAX_BYTES
    _review(api, "\n".join(lines), submitted="2999-06-01T00:00:00Z")
    _create_for_issue(world)
    body = _handoff_comment(api)
    quoted = body.split("````text\n", 1)[1].split("\n````", 1)[0]
    assert len(quoted.encode()) <= rc.PRIOR_CONTEXT_MAX_BYTES
    assert quoted.endswith(
        f"[… truncated by the receiver at {rc.PRIOR_CONTEXT_MAX_BYTES} bytes]"
    )
    assert "ghp_" not in body and "…[truncated]" not in body


def test_an_outage_reading_the_target_human_retries_the_request(api, monkeypatch):
    """FR-006: the designated fallback is mandatory, so a GitHub outage
    while reading the PR leaves the request pending (not "no reviewers
    configured") and the retry requests the human once GitHub recovers."""
    from atc import actions

    world = _handed(
        api, {"automerge": {"target": [{"base": "main", "human_reviewer": "@carol"}]}}
    )
    real = actions.HANDLERS["reviewers"]

    def during_outage(ctx, action):
        api.fake.down = True
        try:
            return real(ctx, action)
        finally:
            api.fake.down = False

    monkeypatch.setitem(actions.HANDLERS, "reviewers", during_outage)
    capped = _create_for_issue(world)
    reviewers = _planned(api, capped["id"])[-1]
    assert reviewers["kind"] == "reviewers" and reviewers["state"] == "pending"
    assert _requests(api) == []
    monkeypatch.setitem(actions.HANDLERS, "reviewers", real)
    api.db.execute("UPDATE plane_actions SET not_before = CURRENT_TIMESTAMP")
    actions.run_due(api.app.state.services)
    reviewers = _planned(api, capped["id"])[-1]
    assert (reviewers["state"], reviewers["result"]) == (
        "done",
        {"requested": ["carol"]},
    )
    assert _requests(api) == [{"reviewers": ["carol"], "team_reviewers": []}]


def test_a_refused_read_of_the_target_human_is_not_no_reviewers(api, monkeypatch):
    """FR-006: a 403 reading the PR for the designated human records that
    failure on the row instead of "no reviewers configured"."""
    from atc import actions
    from atc.github.client import GitHubError

    world = _handed(
        api, {"automerge": {"target": [{"base": "main", "human_reviewer": "@carol"}]}}
    )
    real = actions.HANDLERS["reviewers"]

    def refused(*args, **kwargs):
        raise GitHubError(403, "pull")

    def while_refused(ctx, action):
        with monkeypatch.context() as m:
            m.setattr(actions.pulls, "pull", refused)
            return real(ctx, action)

    monkeypatch.setitem(actions.HANDLERS, "reviewers", while_refused)
    capped = _create_for_issue(world)
    reviewers = _planned(api, capped["id"])[-1]
    assert (reviewers["kind"], reviewers["result"]) == (
        "reviewers",
        {"note": "best effort: GitHub returned 403 for pull"},
    )
    assert _requests(api) == []


def test_an_unreadable_head_at_the_cap_plans_nothing(api):
    """Edge case (FR-009): without a head the readied mark could not stop a
    second hand-off, so nothing is planned and the next sweep retries."""
    from atc.flows import pre_review_cap
    from atc.flows.outcomes import Job, Plan

    world = _handed(api)
    workspace = world.who.workspace_id
    job = Job(
        id="00000000-0000-0000-0000-000000000136",
        workspace_id=workspace,
        project_id=world.project,
        kind="pre_review",
        repo_id=8601,
        repo="acme/app",
        packet={"pr": {"number": 12, "head_sha": ""}, "issue": ISSUE},
        config=dict(PRE_CONFIG),
    )
    with api.db.transaction() as conn:
        stop, plan = gates._pre_review(conn, job, Plan(job, "gate"))
    assert (stop.state, stop.note) == ("skipped", pre_review_cap.UNREADABLE_HEAD_NOTE)
    assert plan.items == []
    assert _rounds(api, world.project) == 6


def test_rounds_below_the_cap_keep_reviewing(pre, api):  # noqa: F811
    from atc.flows.outcomes import MAX_PRE_REVIEW_ROUNDS

    _repair_rounds(pre, api, MAX_PRE_REVIEW_ROUNDS - 1)
    assert _create(pre)["state"] == "queued"


def test_a_stale_pick_after_approval_skips_the_approved_head(pre, api, statuses):  # noqa: F811
    """atc#123: the sweep's stranded-draft pick read the PR as a draft just
    before its head's approval settled; once the approver freed the per-head
    key, the stale pick built a second pre-review, whose decline then posted
    `failure … still draft` on the ready, approved PR."""
    r = pre.complete(pre.job("pre_review"), pre_block())
    assert r.json()["job_state"] == "succeeded"
    assert _counter(api, pre.project) == (0, {"approved": SHA})
    approved = _pre_review_statuses(api)
    api.fake.pulls[("acme/app", 12)]["draft"] = True  # the pick's stale view
    late = _create(pre)
    assert (late["state"], late["note"]) == (
        "skipped",
        gates.PRE_REVIEW_APPROVED_HEAD_NOTE,
    )
    assert _pre_review_statuses(api) == approved


def test_a_new_head_after_approval_is_pre_reviewed_again(pre, api):  # noqa: F811
    pre.complete(pre.job("pre_review"), pre_block())
    api.fake.pulls[("acme/app", 12)]["head"]["sha"] = MOVED
    api.fake.pulls[("acme/app", 12)]["draft"] = True
    assert _create(pre)["state"] == "queued"


@pytest.mark.parametrize(
    "block, expected",
    [
        (
            pre_block("fail_open", reason="reviewer failed: error_max_turns"),
            "pre-review ended without a verdict (fail_open): "
            "reviewer failed: error_max_turns",
        ),
        (
            pre_block(
                "fix_failed",
                fix={"ok": False, "pushed_sha": "", "reason": "fix run crashed"},
            ),
            "pre-review ended without a verdict (fix_failed): fix run crashed",
        ),
    ],
)
def test_a_no_verdict_pre_review_names_the_runner_reason(
    pre,  # noqa: F811
    api,
    statuses,
    block,
    expected,
):
    """web#1434: a run without a verdict read "does not approve this job",
    the binding check's answer to its missing `verdict`, on the status and
    the job — the runner's reason was nowhere a person could see it."""
    job = pre.job("pre_review")
    assert pre.complete(job, block, "fail").json()["job_state"] == "failed"
    note = pre.attempt_outcome(job)["posted"]["note"]
    assert note == expected
    assert _job_row(api, job["job_id"])["note"] == expected
    assert _pre_review_statuses(api)[-1] == ("failure", expected)
    assert api.fake.pulls[("acme/app", 12)]["draft"] is True


def test_a_no_verdict_pre_review_for_another_head_is_still_unbound(
    pre,  # noqa: F811
    api,
):
    job = pre.job("pre_review")
    block = pre_block("fail_open", head_sha=MOVED, reason="reviewer failed")
    assert pre.complete(job, block, "fail").json()["job_state"] == "failed"
    note = pre.attempt_outcome(job)["posted"]["note"]
    assert (
        note
        == "pre-review outcome does not match this job: head SHA does not match the job"
    )
