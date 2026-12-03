"""A runner's provider login fault on the plane (spec 029 US4, S4.1-S4.6).

The runner reports `provider_auth_fault` (the run block, the pre-review's
own run or its repair's `fix.run`) with its name. The plane settles it before
any flow tail: the claim's charge refunded, no verdict, no comment, no card
move, no review retry / review-runtime / unclassified / suppression
accounting, a `pending` status for review kinds, and the same work queued
again in the terminal transaction carrying the fault list — until the third
fault hands the PR or issue to a human.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from atc.api import runner_v1
from atc.flows import provider_auth, reconcile, suppression
from atc.github import issues
from atc.store import review_health
from atc.store.leases import expire_leases
from tests.conftest import requires_db
from tests.harness import RunnerClient
from tests.world import APP, CONTROL, SHA, World, run

pytestmark = requires_db

LINE = "API Error: 401 Missing bearer or basic authentication in header"
PRE_CONFIG = {
    "agents": {
        "flows": {
            "pr_review": {"runtime": "claude"},
            "pre_review": {"runtime": "codex", "model": "sol"},
        }
    }
}
# A second runner reports every project repo cloned, so registering it (at
# protocol 3 and up) plans no prepare_repo job it would claim instead.
CLONED = [APP["full_name"], CONTROL["full_name"]]


@pytest.fixture(autouse=True)
def fast_poll(monkeypatch):
    monkeypatch.setattr(runner_v1, "CLAIM_POLL_SECONDS", 0.05)


def _run(runtime="codex", line=LINE):
    return run(
        False, subtype=provider_auth.SUBTYPE, provider=runtime, terminal_reason=line
    )


def _pre_fault(runner="mini", line=LINE, head=SHA):
    block = {
        "repo": "acme/app",
        "pr": 12,
        "head_sha": head,
        "reviewer": "codex/sol",
        "result": provider_auth.SUBTYPE,
        "reason": f"reviewer login refused (codex): {line}",
        "reviewer_healthy": False,
        "run": _run(line=line),
    }
    return {"pre_review": block, "runner_name": runner}


def _retry_state(api):
    """Every record but the fault history itself (`provider-auth:<key>`)."""
    with api.db.transaction() as conn:
        rows = conn.execute(
            "SELECT state_key, attempts, evidence FROM retry_state "
            "WHERE state_key NOT LIKE 'provider-auth:%%' ORDER BY state_key"
        ).fetchall()
    return [dict(r) for r in rows]


def _history(api):
    with api.db.transaction() as conn:
        rows = conn.execute(
            "SELECT evidence FROM retry_state WHERE state_key LIKE 'provider-auth:%%'"
        ).fetchall()
    return [r["evidence"] for r in rows]


def _comments(api, n=12):
    return api.fake.comments.get(("acme/app", n), [])


def _status(world, kind):
    context = issues.status_context(kind)
    return [s for s in world.statuses(SHA) if s["context"] == context]


def _enqueues(world, job_id):
    return [a for a in world.actions(job_id) if a["kind"] == "enqueue"]


def _queued(api, kind):
    """The queued jobs of a kind, read straight after the report: the
    requeue is committed with the terminal transaction (FR-017)."""
    with api.db.transaction() as conn:
        rows = conn.execute(
            "SELECT id, idempotency_key, packet FROM jobs WHERE kind = %s "
            "AND state = 'queued'",
            (kind,),
        ).fetchall()
    return [dict(r) for r in rows]


def _key(api, job_id):
    with api.db.transaction() as conn:
        return conn.execute(
            "SELECT idempotency_key FROM jobs WHERE id = %s", (job_id,)
        ).fetchone()["idempotency_key"]


def _packet(api, job_id):
    with api.db.transaction() as conn:
        return conn.execute(
            "SELECT packet FROM jobs WHERE id = %s", (job_id,)
        ).fetchone()["packet"]


@pytest.fixture
def pre(api):
    api.fake.add_pull("acme/app", 12, sha=SHA, draft=True, labels=())
    return World(api, PRE_CONFIG)


def test_a_pre_review_fault_refunds_the_head_charge_and_posts_pending(pre, api):
    before = _retry_state(api)
    job = pre.job("pre_review", pr=12)
    assert pre.counter("pre_review:acme/app#12") == 1
    r = pre.report(job, _pre_fault(), "fail")
    assert r.json()["job_state"] == "skipped"
    note = provider_auth.NOTE.format(runner="mini", runtime="codex")
    assert pre.state(job["job_id"]) == {"state": "skipped", "note": note}
    # The charge is back and the head's evidence is as it was before the claim.
    assert _retry_state(api) == before
    pre.run_actions()
    final = _status(pre, "pre_review")[-1]
    assert (final["state"], final["description"]) == ("pending", note)
    assert _comments(api) == []
    assert api.fake.reviews.get(("acme/app", 12), []) == []
    assert api.fake.pulls[("acme/app", 12)]["draft"] is True


def test_a_pre_review_fault_requeues_once_with_the_fault_recorded(
    pre, api, monkeypatch
):
    """S4.4 / FR-017: the new job is queued when the terminal transaction
    commits — before, and without, any outbox action running."""
    monkeypatch.setattr(runner_v1, "actions", SimpleNamespace(run_due=lambda svc: 0))
    job = pre.job("pre_review", pr=12)
    key = _key(api, job["job_id"])
    pre.report(job, _pre_fault(), "fail")
    assert _enqueues(pre, job["job_id"]) == []
    (queued,) = _queued(api, "pre_review")
    assert queued["idempotency_key"] == key
    faults = queued["packet"]["auth_faults"]
    assert faults == {
        "count": 1,
        "faults": [{"runner": "mini", "runtime": "codex", "line": LINE}],
    }
    # S4.4: only a runner that advertises the route's runtime (codex) can
    # claim it; one with only claude leaves it queued.
    info = pre.who.post(pre.who.ws("/runners"), json={"name": "studio"}).json()
    claude_only = RunnerClient(api, info["enrollment_token"])
    claude_only.register(repos_ready=CLONED, runtimes_ready=["claude"])
    assert claude_only.claim().json()["job"] is None
    # The same work under the same logical key, claimable again.
    again = pre.runner.claim().json()["job"]
    assert again and again["job_id"] != job["job_id"]
    assert _packet(api, again["job_id"])["auth_faults"] == faults


def test_a_pre_review_repair_fault_is_settled_as_a_fault(pre, api):
    """The review completed; its repair's runtime refused the login, reported
    at `pre_review.fix.run`: no charge, no verdict, the same work again."""
    before = _retry_state(api)
    job = pre.job("pre_review", pr=12)
    outcome = _pre_fault()
    outcome["pre_review"] |= {
        "result": "verdict",
        "verdict": "REQUEST_CHANGES",
        "body": "**[BLOCKING]** fix the parser",
        "reviewer_healthy": True,
        "run": run(True),
        "fix": {"ok": False, "reason": "repair failed", "run": _run("claude")},
    }
    r = pre.report(job, outcome, "fail")
    assert r.json()["job_state"] == "skipped"
    note = provider_auth.NOTE.format(runner="mini", runtime="claude")
    assert pre.state(job["job_id"]) == {"state": "skipped", "note": note}
    assert _retry_state(api) == before
    (queued,) = _queued(api, "pre_review")
    assert queued["packet"]["auth_faults"] == {
        "count": 1,
        "faults": [{"runner": "mini", "runtime": "claude", "line": LINE}],
    }
    pre.run_actions()
    assert api.fake.reviews.get(("acme/app", 12), []) == []
    assert _comments(api) == []
    assert api.fake.pulls[("acme/app", 12)]["draft"] is True
    final = _status(pre, "pre_review")[-1]
    assert (final["state"], final["description"]) == ("pending", note)
    # FR-017: the copy keeps the repair's runtime (claude, `fix_route`) gated
    # as well as the review's (codex): a codex-only runner leaves it queued.
    info = pre.who.post(pre.who.ws("/runners"), json={"name": "studio"}).json()
    codex_only = RunnerClient(api, info["enrollment_token"])
    codex_only.register(repos_ready=CLONED, runtimes_ready=["codex"])
    assert codex_only.claim().json()["job"] is None
    again = pre.runner.claim().json()["job"]
    assert again and again["job_id"] == str(queued["id"])


def test_a_pr_review_fault_posts_no_verdict_and_leaves_review_health_alone(api):
    api.fake.add_pull("acme/app", 12, sha=SHA, ref="feat/12")
    world = World(api)
    job = world.job("pr_review", pr=12)
    outcome = {"note": "review failed", "run": _run("claude"), "runner_name": "mini"}
    assert world.report(job, outcome, "fail").json()["job_state"] == "skipped"
    world.run_actions()
    assert api.fake.reviews.get(("acme/app", 12), []) == []
    assert _comments(api) == []
    with api.db.transaction() as conn:
        health = review_health.state(conn, world.workspace_id, world.project, "claude")
    assert health["failures"] == []
    final = _status(world, "pr_review")[-1]
    assert final["state"] == "pending"
    assert final["description"] == provider_auth.NOTE.format(
        runner="mini", runtime="claude"
    )


def test_an_address_review_fault_leaves_the_retry_record_alone(api):
    fake = api.fake
    fake.add_pull("acme/app", 12, sha=SHA, ref="feat/issue-3")
    fake.issue_comment_by_id[("acme/app", 55)] = {
        "id": 55,
        "body": "@autop-coder please rename x",
        "user": {"login": "bob"},
        "issue_url": "https://api.github.test/repos/acme/app/issues/12",
    }
    world = World(api)
    before = _retry_state(api)
    job = world.job("address_review", pr=12, comment_id=55)
    outcome = {"run": _run("claude"), "sha": SHA, "runner_name": "mini"}
    assert world.report(job, outcome, "fail").json()["job_state"] == "skipped"
    assert _retry_state(api) == before
    (queued,) = _queued(api, "address_review")
    assert queued["packet"]["trigger_comment_id"] == 55
    world.run_actions()
    assert not any("attempt failed" in c["body"] for c in _comments(api))
    revise = [s for s in world.statuses() if s["context"] == "Autop / revise"]
    assert revise[-1]["state"] == "pending"


@pytest.fixture
def impl(api):
    api.fake.issues[("acme/app", 7)] = {
        "number": 7,
        "id": 7007,
        "body": "Do the thing",
        "state": "open",
        "labels": [{"name": "P1"}],
    }
    api.fake.add_card("acme", 1, "acme/app", 7, status="In Progress")
    return World(api)


def test_an_implement_fault_moves_no_card_and_charges_no_cap(impl, api):
    before = _retry_state(api)
    job = impl.job("implement", issue=7)
    outcome = {"run": _run(), "branch": "feat/issue-7", "runner_name": "mini"}
    assert impl.report(job, outcome, "fail").json()["job_state"] == "skipped"
    assert _retry_state(api) == before
    assert impl.counter("impl:acme/app#7:unclassified") == 0
    assert impl.counter(suppression.unchanged_key("acme/app", 7)) == 0
    assert len(_queued(api, "implement")) == 1
    impl.run_actions()
    assert api.fake.card("acme", 1, "acme/app", 7)["status"] == "In Progress"
    assert {"name": "needs-human"} not in api.fake.issues[("acme/app", 7)]["labels"]
    assert not _comments(api, 7)


def test_a_ci_fix_fault_refunds_its_charge(api):
    api.fake.add_pull("acme/app", 12, sha=SHA, ref="feat/issue-3")
    world = World(api)
    job = world.job("ci_fix", pr=12)
    assert world.counter("cifix:acme/app#12") == 1
    outcome = {"run": _run(), "runner_name": "mini"}
    assert world.report(job, outcome, "fail").json()["job_state"] == "skipped"
    assert world.counter("cifix:acme/app#12") == 0


def test_the_third_fault_hands_off_with_every_runner_named(pre, api):
    job = pre.job("pre_review", pr=12)
    states = []
    for n, runner in enumerate(("mini", "studio", "laptop")):
        line = f"{LINE} #{n}"
        states.append(pre.report(job, _pre_fault(runner, line), "fail").json())
        pre.run_actions()
        if n < 2:
            job = pre.runner.claim().json()["job"]
            assert job, n
    assert [s["job_state"] for s in states] == ["skipped", "skipped", "needs_human"]
    assert pre.state(job["job_id"]) == {
        "state": "needs_human",
        "note": provider_auth.CAP_NOTE,
    }
    assert _queued(api, "pre_review") == []
    (comment,) = _comments(api)
    # Each fault is named after the attempt's authenticated runner, never
    # the name a report claims.
    assert comment["body"].count("runner `mini` (codex)") == 3
    assert "studio" not in comment["body"] and "laptop" not in comment["body"]
    for n in range(3):
        assert f"{LINE} #{n}" in comment["body"]
    final = _status(pre, "pre_review")[-1]
    note = provider_auth.NOTE.format(runner="mini", runtime="codex")
    assert (final["state"], final["description"]) == ("pending", note)
    assert {"name": "needs-human"} in api.fake.pulls[("acme/app", 12)]["labels"]
    with api.db.transaction() as conn:
        row = conn.execute("SELECT reason FROM escalations").fetchone()
    assert row["reason"] == provider_auth.CAP_POLICY


def _escalations(api, reason):
    with api.db.transaction() as conn:
        rows = conn.execute(
            "SELECT scope, status, evidence FROM escalations WHERE reason = %s",
            (reason,),
        ).fetchall()
    return [dict(r) for r in rows]


def test_a_numberless_job_hands_off_to_the_console_at_the_cap(api):
    """FR-018: the day's retro has no PR or issue to comment on; its third
    fault opens an escalation on its target naming every runner, runtime
    and line, which its next ending that is not a login fault resolves."""
    world = World(api, runtimes=("claude",))
    world.create("retro")
    job = world.runner.claim().json()["job"]
    for n in range(3):
        outcome = {"run": _run("claude", f"{LINE} #{n}"), "runner_name": "mini"}
        state = world.report(job, outcome, "fail").json()["job_state"]
        if n < 2:
            assert state == "skipped"
            job = world.runner.claim().json()["job"]
            assert job and job["kind"] == "retro"
    assert state == "needs_human"
    assert world.state(job["job_id"])["note"] == provider_auth.CAP_NOTE
    assert _history(api) == []
    (row,) = _escalations(api, provider_auth.CAP_POLICY)
    assert row["scope"].startswith("retro:") and row["status"] == "open"
    reason = row["evidence"]["reason"]
    assert reason.count("runner `mini` (claude)") == 3
    for n in range(3):
        assert f"{LINE} #{n}" in reason
    listed = world.who.get(world.who.ws("/escalations")).json()
    assert [e["policy_id"] for e in listed] == [provider_auth.CAP_POLICY]
    # A later retro (the next day's key) that ends otherwise resolves it.
    with api.db.transaction() as conn:
        conn.execute(
            "UPDATE jobs SET idempotency_key = idempotency_key || ':old' "
            "WHERE kind = 'retro'"
        )
    world.create("retro")
    job = world.runner.claim().json()["job"]
    world.report(job, {"note": "runner crashed"}, "fail")
    (row,) = _escalations(api, provider_auth.CAP_POLICY)
    assert row["status"] == "resolved"


def test_the_incident_replayed_leaves_the_cap_at_zero(pre, api):
    job = pre.job("pre_review", pr=12)
    pre.report(job, _pre_fault(), "fail")
    pre.run_actions()
    job = pre.runner.claim().json()["job"]
    pre.report(job, _pre_fault(), "fail")
    pre.run_actions()
    assert pre.counter("pre_review:acme/app#12") == 0
    # The requeued third job passed `gates.check`: queued, not handed off.
    with api.db.transaction() as conn:
        rows = conn.execute(
            "SELECT state, note FROM jobs WHERE kind = 'pre_review' ORDER BY created_at"
        ).fetchall()
    assert [r["state"] for r in rows] == ["skipped", "skipped", "queued"]
    assert not any("exhausted" in c["body"] for c in _comments(api))


def test_wants_post_is_false_for_a_fault(pre, api):
    job = pre.job("pre_review", pr=12)
    r = pre.report(job, _pre_fault(), "fail")
    assert r.status_code == 200
    with api.db.transaction() as conn:
        posted = conn.execute(
            "SELECT count(*) AS n FROM review_posts WHERE job_id = %s",
            (job["job_id"],),
        ).fetchone()["n"]
    assert posted == 0
    pre.run_actions()
    assert api.fake.reviews.get(("acme/app", 12), []) == []
    assert _comments(api) == []


def test_a_retryable_fault_on_a_read_only_job_is_settled_not_retried(api):
    """FR-014: `retryable` on a non-mutating pr_review would requeue the same
    job on any runner without the fault record or the pending status; the
    login fault settles first."""
    api.fake.add_pull("acme/app", 12, sha=SHA, ref="feat/12")
    world = World(api)
    job = world.job("pr_review", pr=12)
    outcome = {"note": "login refused", "run": _run("claude")}
    r = world.report(job, outcome, "fail", retryable=True)
    assert r.json()["job_state"] == "skipped"
    (queued,) = _queued(api, "pr_review")
    assert queued["packet"]["auth_faults"]["count"] == 1
    with api.db.transaction() as conn:
        n = conn.execute(
            "SELECT count(*) AS n FROM attempts WHERE job_id = %s", (job["job_id"],)
        ).fetchone()["n"]
    assert n == 1  # never re-leased as the same job
    world.run_actions()
    final = _status(world, "pr_review")[-1]
    assert final["state"] == "pending"


def test_a_job_created_after_a_fault_is_the_requeue(pre, api, monkeypatch):
    """FR-017/FR-018: intake or a sweep that asks for the key right after the
    report, before any outbox action runs, finds the requeue already queued
    with the fault list; the third consecutive fault hands off."""
    monkeypatch.setattr(runner_v1, "actions", SimpleNamespace(run_due=lambda svc: 0))
    job = pre.job("pre_review", pr=12)
    for n in range(3):
        state = pre.report(job, _pre_fault(), "fail").json()["job_state"]
        if n == 2:
            break
        assert state == "skipped"
        raced = pre.create("pre_review", pr=12)
        assert _packet(api, raced["id"])["auth_faults"]["count"] == n + 1
        job = pre.runner.claim().json()["job"]
        assert job["job_id"] == raced["id"]
    assert state == "needs_human"
    assert pre.state(job["job_id"])["note"] == provider_auth.CAP_NOTE
    (hold,) = _history(api)  # held until a person removes needs-human
    assert (hold["count"], hold["hold"]) == (3, "pr:acme/app#12")
    pre.run_actions()
    (comment,) = _comments(api)
    assert comment["body"].count("runner `mini` (codex)") == 3


def test_another_ending_resets_the_consecutive_faults(pre, api):
    job = pre.job("pre_review", pr=12)
    pre.report(job, _pre_fault(), "fail")
    assert _history(api)[0]["count"] == 1
    pre.run_actions()
    job = pre.runner.claim().json()["job"]
    pre.report(job, {"note": "runner crashed"}, "fail")
    assert _history(api) == []


def test_the_pending_status_lands_on_the_reported_head(api):
    """FR-016: the status goes on the head the run reported, not the one the
    job was built for."""
    moved = "b" * 40
    api.fake.add_pull("acme/app", 12, sha=SHA, draft=True, labels=())
    world = World(api, PRE_CONFIG)
    job = world.job("pre_review", pr=12)
    world.report(job, _pre_fault(head=moved), "fail")
    world.run_actions()
    note = provider_auth.NOTE.format(runner="mini", runtime="codex")
    context = issues.status_context("pre_review")
    (status,) = [s for s in world.statuses(moved) if s["context"] == context]
    assert (status["state"], status["description"]) == ("pending", note)
    assert not [s for s in _status(world, "pre_review") if s["description"] == note]


def _unlabel(api, sender):
    pull = api.fake.pulls[("acme/app", 12)]
    pull["labels"] = [lb for lb in pull["labels"] if lb.get("name") != "needs-human"]
    r = api.webhook(
        "atc",
        "pull_request",
        {
            "repository": {
                "id": APP["id"],
                "full_name": "acme/app",
                "default_branch": "main",
            },
            "sender": sender,
            "action": "unlabeled",
            "label": {"name": "needs-human"},
            "pull_request": pull,
        },
    )
    assert r.status_code == 200, r.text


def test_the_cap_holds_the_key_until_needs_human_is_removed(pre, api, monkeypatch):
    """FR-018: the hand-off's label is a deferred action; a job intake or a
    sweep builds before it lands stops on the capped hold instead of
    restarting the faults, and the label's removal resumes afresh."""
    monkeypatch.setattr(runner_v1, "actions", SimpleNamespace(run_due=lambda svc: 0))
    job = pre.job("pre_review", pr=12)
    for n in range(3):
        state = pre.report(job, _pre_fault(), "fail").json()["job_state"]
        if n < 2:
            pre.run_actions()
            job = pre.runner.claim().json()["job"]
    assert state == "needs_human"
    # The escalation has not run yet: no label on the PR.
    assert {"name": "needs-human"} not in api.fake.pulls[("acme/app", 12)]["labels"]
    raced = pre.create("pre_review", pr=12)
    assert pre.state(raced["id"]) == {
        "state": "skipped",
        "note": provider_auth.HOLD_NOTE,
    }
    assert pre.runner.claim().json()["job"] is None
    pre.run_actions()
    assert {"name": "needs-human"} in api.fake.pulls[("acme/app", 12)]["labels"]
    api.fake.permissions[("acme/app", "bob")] = "write"
    _unlabel(api, {"login": "bob", "type": "User"})
    assert _history(api) == []
    resumed = pre.runner.claim().json()["job"]
    assert resumed and resumed["kind"] == "pre_review"
    assert "auth_faults" not in _packet(api, resumed["job_id"])


def test_a_cancellation_ends_the_consecutive_faults(pre, api):
    """FR-018: two faults, an operator's cancellation, then a fault: the
    cancellation was a non-fault ending, so the count starts again at one."""
    job = pre.job("pre_review", pr=12)
    for _ in range(2):
        pre.report(job, _pre_fault(), "fail")
        pre.run_actions()
        job = pre.runner.claim().json()["job"]
    assert _history(api)[0]["count"] == 2
    assert pre.who.post(pre.who.ws(f"/jobs/{job['job_id']}/cancel")).is_success
    ended = pre.report(job, {"reason": "cancelled"}, "abandon").json()
    assert ended["job_state"] == "cancelled"
    # The abandon never reaches the flow's settle: the lease store clears it.
    assert _history(api) == []
    pre.create("pre_review", pr=12)
    job = pre.runner.claim().json()["job"]
    assert pre.report(job, _pre_fault(), "fail").json()["job_state"] == "skipped"
    (queued,) = _queued(api, "pre_review")
    assert queued["packet"]["auth_faults"]["count"] == 1


def test_an_exhausted_abandon_ends_the_consecutive_faults(api):
    """FR-018: two faults, then the requeue hands back every attempt
    (exhausted, not a fault): the next fault counts from one."""
    api.fake.add_pull("acme/app", 12, sha=SHA, ref="feat/12")
    world = World(api)
    fault = {"run": _run("claude"), "runner_name": "mini"}
    job = world.job("pr_review", pr=12)
    for _ in range(2):
        world.report(job, fault, "fail")
        world.run_actions()
        job = world.runner.claim().json()["job"]
    assert _history(api)[0]["count"] == 2
    while True:
        state = world.report(job, {"reason": "no clone"}, "abandon").json()
        if state["job_state"] != "queued":
            break
        job = world.runner.claim().json()["job"]
    assert state["job_state"] == "exhausted"
    assert _history(api) == []
    job = world.job("pr_review", pr=12)
    assert world.report(job, fault, "fail").json()["job_state"] == "skipped"
    (queued,) = _queued(api, "pr_review")
    assert queued["packet"]["auth_faults"]["count"] == 1


def _expire(api, job_id):
    api.db.execute(
        "UPDATE leases SET expires_at = CURRENT_TIMESTAMP - INTERVAL '1 second' "
        "WHERE job_id = %s",
        (job_id,),
    )
    assert expire_leases(api.db) == 1


def test_an_expired_lease_exhaustion_ends_the_consecutive_faults(api):
    """FR-018: two faults, then the requeue loses every lease (exhausted, not
    a fault): work created under the key afterwards counts from one."""
    api.fake.add_pull("acme/app", 12, sha=SHA, ref="feat/12")
    world = World(api)
    fault = {"run": _run("claude"), "runner_name": "mini"}
    job = world.job("pr_review", pr=12)
    for _ in range(2):
        world.report(job, fault, "fail")
        world.run_actions()
        job = world.runner.claim().json()["job"]
    assert _history(api)[0]["count"] == 2
    while True:
        _expire(api, job["job_id"])
        state = world.state(job["job_id"])["state"]
        if state != "queued":
            break
        job = world.runner.claim().json()["job"]
    assert state == "exhausted"
    assert _history(api) == []
    job = world.job("pr_review", pr=12)
    assert world.report(job, fault, "fail").json()["job_state"] == "skipped"
    (queued,) = _queued(api, "pr_review")
    assert queued["packet"]["auth_faults"]["count"] == 1


def test_a_reconciled_lease_exhaustion_ends_the_consecutive_faults(pre, api):
    """FR-018: mutating work whose lost leases reconcile to `exhausted` ended
    without a fault too: the next fault on the key counts from one."""
    job = pre.job("pre_review", pr=12)
    for _ in range(2):
        pre.report(job, _pre_fault(), "fail")
        pre.run_actions()
        job = pre.runner.claim().json()["job"]
    assert _history(api)[0]["count"] == 2
    while True:
        _expire(api, job["job_id"])
        assert reconcile.resolve(api.app.state.services) == 1
        state = pre.state(job["job_id"])["state"]
        if state != "queued":
            break
        job = pre.runner.claim().json()["job"]
    assert state == "exhausted"
    assert _history(api) == []
    pre.create("pre_review", pr=12)
    job = pre.runner.claim().json()["job"]
    assert pre.report(job, _pre_fault(), "fail").json()["job_state"] == "skipped"
    (queued,) = _queued(api, "pre_review")
    assert queued["packet"]["auth_faults"]["count"] == 1


def test_cancelling_a_queued_requeue_ends_the_consecutive_faults(pre, api):
    job = pre.job("pre_review", pr=12)
    pre.report(job, _pre_fault(), "fail")
    pre.run_actions()
    with api.db.transaction() as conn:
        queued = conn.execute(
            "SELECT id FROM jobs WHERE kind = 'pre_review' AND state = 'queued'"
        ).fetchone()["id"]
    assert _history(api)[0]["count"] == 1
    assert pre.who.post(pre.who.ws(f"/jobs/{queued}/cancel")).is_success
    assert pre.state(str(queued))["state"] == "cancelled"
    assert _history(api) == []
