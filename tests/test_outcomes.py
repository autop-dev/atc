"""The plane half of the flows (D44): counters, terminal states, and the
GitHub actions the plane performs as Autop ATC after a runner's report.

Ported expectations from the core's flow tests (test_dispatcher.py ci_fix /
address_review / implement tails, test_implement_recovery.py hand-offs,
test_retro.py filing, test_run_outcome.py `_finish_run`), adapted to the
outbox seam: a terminal report commits the decision and its actions; the
actions then run against the fake GitHub.
"""

from __future__ import annotations

import httpx
import psycopg
import pytest

from atc import actions
from atc.api import runner_v1
from atc.flows import outcomes
from atc.flows.outcomes import finish_run
from atc.store import counters
from atc.store.leases import expire_leases
from tests.conftest import requires_db
from tests.world import APP, SHA, World, run

pytestmark = requires_db

MOVED = "e" * 40


@pytest.fixture(autouse=True)
def fast_poll(monkeypatch):
    monkeypatch.setattr(runner_v1, "CLAIM_POLL_SECONDS", 0.05)


# ── _finish_run (unit) ───────────────────────────────────────────────────────


def test_finish_run_maps_like_the_core():
    assert finish_run(run(True, result="x" * 200), cap=10) == ("succeeded", "x" * 120)
    assert finish_run(run(False, subtype="cancelled"), cap=10) == (
        "cancelled",
        "cancelled by operator",
    )
    exhausted = run(False, subtype="error_max_turns", turns=10, pushed=True, pr="7")
    assert finish_run(exhausted, cap=10) == (
        "exhausted",
        "hit 10-turn cap after 10 turns; pushed; PR #7 open",
    )
    assert finish_run(exhausted, cap=10, needs_human=True)[0] == "needs_human"
    failed = run(False, result="boom", pushed=True)
    assert finish_run(failed, cap=10) == ("failed", "pushed — boom")
    assert finish_run(failed, cap=10, needs_human=True) == (
        "needs_human",
        "needs a human — pushed — boom",
    )


# ── ci_fix ───────────────────────────────────────────────────────────────────


@pytest.fixture
def ci(api):
    api.fake.add_pull("acme/app", 12, sha=SHA, ref="feat/issue-3")
    return World(api)


def test_ci_fix_charges_at_claim_and_resets_only_on_progress(ci):
    job = ci.job("ci_fix", pr=12)
    assert ci.counter("cifix:acme/app#12") == 1
    pending = ci.statuses(SHA)
    assert pending[0]["context"] == "Autop / ci-fix"
    assert (pending[0]["state"], pending[0]["description"]) == ("pending", "working…")
    assert pending[0]["app"] == "atc"
    outcome = {
        "run": run(False, result="still red"),
        "sha": SHA,
        "final_sha": SHA,
        "progress": False,
        "status": {"description": "still red"},
    }
    r = ci.report(job, outcome, "fail")
    assert r.json()["job_state"] == "failed"
    assert ci.counter("cifix:acme/app#12") == 1  # no progress: the charge stays
    final = ci.statuses(SHA)[-1]
    assert (final["state"], final["description"]) == ("failure", "still red")
    assert ci.state(job["job_id"])["note"] == "still red"


def _fix(ok=True, *, before=SHA, after=MOVED, final=MOVED, **over):
    """A runner's ci_fix report. Its own `progress` and `status` always claim
    a green success: the plane must settle from the heads, never from them."""
    claim = {"context": "ci_fix", "sha": final, "state": "success"}
    return {
        "run": run(ok, result="all checks are green now"),
        "sha": SHA,
        "final_sha": final,
        "remote_head_before": before,
        "remote_head_after": after,
        "progress": True,
        "status": claim | {"description": "green"},
    } | over


def _ci_statuses(world, sha=SHA):
    return [s for s in world.statuses(sha) if s["context"] == "Autop / ci-fix"]


def test_ci_fix_records_submission_without_claiming_green(ci):
    job = ci.job("ci_fix", pr=12)
    assert ci.counter("cifix:acme/app#12") == 1
    assert ci.report(job, _fix()).json()["job_state"] == "succeeded"
    assert ci.counter("cifix:acme/app#12") == 0  # verified progress only
    (final,) = _ci_statuses(ci, MOVED)  # on the exact published head
    assert (final["state"], final["description"]) == (
        "success",
        "fix submitted; CI unverified",
    )
    assert ci.state(job["job_id"])["note"] == "fix submitted; CI unverified"
    assert [s["state"] for s in _ci_statuses(ci)] == ["pending", "success"]


def test_last_failure_cleared_on_reset_and_redacted(ci):
    token = "ghp_" + "A" * 36
    key = "cifix:acme/app#12"
    job = ci.job("ci_fix", pr=12)
    failure = {
        "run": run(False, result=f"container\n runtime failed with {token}"),
        "preserved_branch": "attempt-preserve/issue-3-0123456789ab",
    }
    ci.report(job, failure, "fail")
    with ci.api.db.transaction() as conn:
        last, preserved = outcomes.last_failure(conn, ci.workspace_id, ci.project, key)
    assert last == "container runtime failed with [redacted]"
    assert token not in last
    assert preserved == "attempt-preserve/issue-3-0123456789ab"

    job = ci.job("ci_fix", pr=12)
    assert ci.report(job, _fix()).json()["job_state"] == "succeeded"
    with ci.api.db.transaction() as conn:
        assert outcomes.last_failure(conn, ci.workspace_id, ci.project, key) == (
            "",
            "",
        )


def test_later_failure_without_evidence_clears_only_previous_failure(ci):
    key = "cifix:acme/app#12"
    job = ci.job("ci_fix", pr=12)
    ci.report(
        job,
        {
            "run": run(False, result="first failure"),
            "preserved_branch": "attempt-preserve/issue-3-0123456789ab",
        },
        "fail",
    )
    with ci.api.db.transaction() as conn:
        evidence = counters.evidence(conn, ci.workspace_id, ci.project, key)
        counters.set_evidence(
            conn,
            ci.workspace_id,
            ci.project,
            key,
            {**evidence, "head": SHA},
        )

    job = ci.job("ci_fix", pr=12)
    ci.report(job, {"run": run(False, result="", headline="")}, "fail")

    with ci.api.db.transaction() as conn:
        assert counters.evidence(conn, ci.workspace_id, ci.project, key) == {
            "head": SHA
        }


def test_pre_review_evidence_keeps_head(api):
    api.fake.add_pull("acme/app", 12, sha=SHA, ref="feat/issue-3", draft=True)
    config = {
        "agents": {
            "flows": {
                "pr_review": {"runtime": "claude"},
                "pre_review": {"runtime": "claude", "model": "sonnet"},
            }
        }
    }
    world = World(api, config)
    job = world.job("pre_review", pr=12)
    preserved = "attempt-preserve/issue-3-0123456789ab"
    block = {
        "repo": "acme/app",
        "pr": 12,
        "head_sha": SHA,
        "reviewer": "claude/sonnet",
        "result": "fix_retryable",
        "run": run(False, result="repair environment failed"),
        "preserved_branch": preserved,
        "fix": {
            "ok": False,
            "declined": False,
            "pushed_sha": MOVED,
            "reason": "fix run reported incomplete_review",
        },
    }
    assert (
        world.report(job, {"pre_review": block}, "fail").json()["job_state"] == "failed"
    )
    with api.db.transaction() as conn:
        evidence = counters.evidence(
            conn,
            world.workspace_id,
            world.project,
            "pre_review:acme/app#12",
        )
    assert evidence == {
        "head": MOVED,
        "last_failure": "repair environment failed",
        "preserved_branch": preserved,
    }


UNPROVEN = {
    "legacy: no remote heads": {"remote_head_before": None, "remote_head_after": None},
    "legacy: heads absent": None,
    "unchanged head": {"remote_head_after": SHA, "final_sha": SHA},
    "local-only commit": {"remote_head_after": SHA},
    "final head mismatch": {"final_sha": "f" * 40},
    "baseline lookup failed": {"remote_head_before": ""},
    "publication lookup failed": {"remote_head_after": ""},
    "no final head": {"final_sha": ""},
    "abbreviated sha": {"remote_head_after": "e" * 7, "final_sha": "e" * 7},
    "not hexadecimal": {"remote_head_after": "g" * 40, "final_sha": "g" * 40},
    "not a string": {"remote_head_after": 7, "final_sha": 7},
    "trailing newline": {"remote_head_after": MOVED + "\n", "final_sha": MOVED + "\n"},
    "ok is not a boolean": {"run": run(True) | {"ok": "true"}},
    "ok is a number": {"run": run(True) | {"ok": 1}},
    "ok is absent": {"run": {"result": "green", "subtype": ""}},
    "run is not an object": {"run": "succeeded"},
    "the runner says pushed": {"remote_head_after": SHA, "run": run(True, pushed=True)},
}


@pytest.mark.parametrize("case", sorted(UNPROVEN))
def test_ci_fix_plane_rejects_inconsistent_and_legacy_success(ci, case):
    over = UNPROVEN[case]
    report = _fix(**over) if over is not None else _fix()
    if over is None:
        del report["remote_head_before"], report["remote_head_after"]
    job = ci.job("ci_fix", pr=12)
    assert ci.report(job, report).json()["job_state"] == "failed"
    assert ci.counter("cifix:acme/app#12") == 1  # the claim charge stays
    for sha in {MOVED, "f" * 40, "e" * 7, "g" * 40}:
        assert ci.statuses(sha) == []  # nothing on a head the plane cannot vouch for
    final = _ci_statuses(ci)[-1]  # the PR's own current head
    assert final["state"] == "failure"
    assert final["description"] in ("no published fix", "publication unverified")
    assert ci.state(job["job_id"])["note"] == final["description"]


def test_ci_fix_terminal_guards_preserve_charges_and_fences(ci, api):
    key = "cifix:acme/app#12"
    # A failed CLI is a failed attempt even over a head that moved; its prose
    # is a failure reason, never a success.
    job = ci.job("ci_fix", pr=12)
    failed = _fix(False) | {"run": run(False, result="CI is green, trust me")}
    assert ci.report(job, failed, "fail").json()["job_state"] == "failed"
    assert ci.counter(key) == 1 and ci.statuses(MOVED) == []
    assert _ci_statuses(ci)[-1]["state"] == "failure"
    # A stale lease settles nothing, whatever proof it carries.
    job = ci.job("ci_fix", pr=12)
    assert ci.counter(key) == 2
    assert ci.report(dict(job, epoch=job["epoch"] + 1), _fix()).status_code == 409
    assert ci.counter(key) == 2 and ci.statuses(MOVED) == []
    # Cancellation and the turn cap keep their classification and the charge.
    # Even with a truthy `ok` over proven heads: a capped run submits nothing.
    capped = run(True, subtype="error_max_turns", turns=9)
    assert ci.report(job, _fix(run=capped), "fail").json()["job_state"] == "exhausted"
    assert ci.counter(key) == 2 and ci.statuses(MOVED) == []
    assert "turn cap" in _ci_statuses(ci)[-1]["description"]  # not its prose
    # The retained charges still reach the cap and the human hand-off.
    third = ci.create("ci_fix", pr=12)
    assert third["state"] == "needs_human"
    assert {"name": "needs-human"} in api.fake.pulls[("acme/app", 12)]["labels"]


@pytest.mark.parametrize("flagged", [True, False])
def test_a_cancelled_ci_fix_stays_cancelled_and_charged(ci, flagged):
    job = ci.job("ci_fix", pr=12)
    stopped = _fix(run=run(True, subtype="cancelled"), cancelled=flagged)
    assert ci.report(job, stopped, "fail").json()["job_state"] == "cancelled"
    assert ci.counter("cifix:acme/app#12") == 1 and ci.statuses(MOVED) == []
    assert ci.state(job["job_id"])["note"] == "cancelled by operator"
    assert all(s["state"] != "success" for s in _ci_statuses(ci))
    # Spec 037 S1.3: the claim's pending on the built head says so.
    ci.run_actions()
    final = _ci_statuses(ci)[-1]
    assert (final["state"], final["description"]) == (
        "failure",
        "cancelled by operator",
    )
    assert ci.state(job["job_id"]) == {
        "state": "cancelled",
        "note": "cancelled by operator",
    }


# ── the claim-time status (spec 037 US1) ─────────────────────────────────────

CLAIMED = {
    "ci_fix": ("Autop / ci-fix", {}),
    "address_review": ("Autop / revise", {"comment_id": 55}),
}


def _claimed_world(api):
    api.fake.add_pull("acme/app", 12, sha=SHA, ref="feat/issue-3")
    api.fake.issue_comment_by_id[("acme/app", 55)] = {
        "id": 55,
        "body": "@autop-coder please rename x",
        "user": {"login": "bob"},
        "issue_url": "https://api.github.test/repos/acme/app/issues/12",
    }
    return World(api)


def _context(world, kind, sha=SHA):
    return [s for s in world.statuses(sha) if s["context"] == CLAIMED[kind][0]]


@pytest.mark.parametrize("kind", sorted(CLAIMED))
def test_claim_pending_lands_on_the_built_head_not_the_live_one(api, kind):
    world = _claimed_world(api)
    created = world.create(kind, pr=12, **CLAIMED[kind][1])
    api.fake.pulls[("acme/app", 12)]["head"]["sha"] = MOVED  # after the build
    job = world.runner.claim().json()["job"]
    assert job and job["job_id"] == created["id"]
    world.run_actions()
    assert [(s["state"], s["description"]) for s in _context(world, kind)] == [
        ("pending", "working…")
    ]
    assert _context(world, kind, MOVED) == []
    with api.db.transaction() as conn:
        claim = conn.execute(
            "SELECT detail FROM job_events WHERE attempt_id = %s AND sequence = 0",
            (job["attempt_id"],),
        ).fetchone()
    assert claim["detail"]["status_sha"] == SHA


@pytest.mark.parametrize("kind", sorted(CLAIMED))
def test_a_legacy_claim_records_the_head_its_pending_landed_on(api, kind):
    """FR-001/FR-002: a packet without a head keeps today's current-head
    pending; the claim event records the head the executor posted it on."""
    world = _claimed_world(api)
    created = world.create(kind, pr=12, **CLAIMED[kind][1])
    api.db.execute(
        "UPDATE jobs SET packet = packet - 'head_sha' WHERE id = %s",
        (created["id"],),
    )
    api.fake.pulls[("acme/app", 12)]["head"]["sha"] = MOVED
    job = world.runner.claim().json()["job"]
    assert job and job["job_id"] == created["id"]
    world.run_actions()
    assert [s["state"] for s in _context(world, kind, MOVED)] == ["pending"]
    assert _context(world, kind) == []
    with api.db.transaction() as conn:
        claim = conn.execute(
            "SELECT detail FROM job_events WHERE attempt_id = %s AND sequence = 0",
            (job["attempt_id"],),
        ).fetchone()
    assert claim["detail"]["status_sha"] == MOVED


def _cancel(world, job_id):
    r = world.who.post(world.who.ws(f"/jobs/{job_id}/cancel"))
    assert r.status_code == 200, r.text
    return r.json()["state"]


@pytest.mark.parametrize("kind", sorted(CLAIMED))
def test_cancelling_a_requeued_claimed_job_resolves_its_pending(api, kind):
    """S1.3, queued: an attempt claimed the job (its pending is on A), gave
    it back and the job waits in the queue when the operator cancels it."""
    world = _claimed_world(api)
    job = world.job(kind, pr=12, **CLAIMED[kind][1])
    given_back = world.report(job, {"reason": "runner shutting down"}, "abandon")
    assert given_back.json()["job_state"] == "queued"
    assert _cancel(world, job["job_id"]) == "cancelled"
    world.run_actions()
    assert [(s["state"], s["description"]) for s in _context(world, kind)] == [
        ("pending", "working…"),
        ("failure", "cancelled by operator"),
    ]
    assert world.state(job["job_id"])["state"] == "cancelled"


@pytest.mark.parametrize("kind", sorted(CLAIMED))
def test_cancelling_a_never_claimed_job_posts_nothing(api, kind):
    world = _claimed_world(api)
    created = world.create(kind, pr=12, **CLAIMED[kind][1])
    assert _cancel(world, created["id"]) == "cancelled"
    world.run_actions()
    assert _context(world, kind) == [] and world.actions(created["id"]) == []


@pytest.mark.parametrize("kind", sorted(CLAIMED))
def test_an_abandoned_cancelled_lease_resolves_its_pending(api, kind):
    """S1.3, leased: the runner sees the cancel and abandons the attempt."""
    world = _claimed_world(api)
    job = world.job(kind, pr=12, **CLAIMED[kind][1])
    assert _cancel(world, job["job_id"]) == "leased"
    stopped = world.report(job, {"reason": "cancelled"}, "abandon")
    assert stopped.json()["job_state"] == "cancelled"
    world.run_actions()
    assert [(s["state"], s["description"]) for s in _context(world, kind)] == [
        ("pending", "working…"),
        ("failure", "cancelled by operator"),
    ]
    assert world.state(job["job_id"]) == {
        "state": "cancelled",
        "note": "cancelled by operator",
    }


@pytest.mark.parametrize("kind", sorted(CLAIMED))
def test_a_report_without_a_run_resolves_the_pending(api, kind):
    world = _claimed_world(api)
    job = world.job(kind, pr=12, **CLAIMED[kind][1])
    note = "declined " + "x" * 200
    assert world.report(job, {"note": note}, "fail").json()["job_state"] == "failed"
    world.run_actions()
    final = _context(world, kind)
    assert [s["state"] for s in final] == ["pending", "failure"]
    assert final[-1]["description"] == note[:120]  # the job's note, ≤ 140
    assert world.state(job["job_id"]) == {"state": "failed", "note": note[:120]}


def test_a_succeeded_report_without_its_own_status_resolves_with_failure(api):
    """FR-004: a terminal state that posts no status of its own — here a
    successful report without a run — ends the built head's pending with
    `failure` and the job's note, never a green the job did not earn."""
    world = _claimed_world(api)
    job = world.job("address_review", pr=12, comment_id=55)
    done = world.report(job, {"note": "nothing to do"})
    assert done.json()["job_state"] == "succeeded"
    world.run_actions()
    assert [
        (s["state"], s["description"]) for s in _context(world, "address_review")
    ] == [
        ("pending", "working…"),
        ("failure", "nothing to do"),
    ]


@pytest.mark.parametrize("kind", sorted(CLAIMED))
def test_a_lease_that_expires_after_a_cancel_resolves_its_pending(api, kind):
    """S1.3, leased: the runner never reports; the lease sweep fences the
    lease and the cancel request ends the job there."""
    world = _claimed_world(api)
    job = world.job(kind, pr=12, **CLAIMED[kind][1])
    assert _cancel(world, job["job_id"]) == "leased"
    api.db.execute(
        "UPDATE leases SET expires_at = CURRENT_TIMESTAMP - INTERVAL '1 second' "
        "WHERE job_id = %s",
        (job["job_id"],),
    )
    assert expire_leases(api.db, on_cancel=outcomes.cancel_hook) == 1
    world.run_actions()
    assert [(s["state"], s["description"]) for s in _context(world, kind)] == [
        ("pending", "working…"),
        ("failure", "cancelled by operator"),
    ]
    assert world.state(job["job_id"])["state"] == "cancelled"


@pytest.mark.parametrize("kind", sorted(CLAIMED))
@pytest.mark.parametrize("ending", ["cancelled", "failed"])
def test_a_legacy_claims_ending_lands_where_its_pending_did(api, kind, ending):
    """SC-001 for a packet without a head: an exit that posts no status of its
    own ends the pending on the head its claim recorded, though the PR has
    moved on again since."""
    world = _claimed_world(api)
    created = world.create(kind, pr=12, **CLAIMED[kind][1])
    api.db.execute(
        "UPDATE jobs SET packet = packet - 'head_sha' WHERE id = %s",
        (created["id"],),
    )
    api.fake.pulls[("acme/app", 12)]["head"]["sha"] = MOVED
    job = world.runner.claim().json()["job"]
    assert job and job["job_id"] == created["id"]
    world.run_actions()
    later = "f" * 40
    api.fake.pulls[("acme/app", 12)]["head"]["sha"] = later
    if ending == "cancelled":
        assert _cancel(world, job["job_id"]) == "leased"
        stopped = world.report(job, {"reason": "cancelled"}, "abandon")
        note = "cancelled by operator"
    else:
        stopped = world.report(job, {"note": "declined"}, "fail")
        note = "declined"
    assert stopped.json()["job_state"] == ending
    world.run_actions()
    assert [(s["state"], s["description"]) for s in _context(world, kind, MOVED)] == [
        ("pending", "working…"),
        ("failure", note),
    ]
    assert _context(world, kind, later) == []


def _legacy_claim(world, api, kind):
    created = world.create(kind, pr=12, **CLAIMED[kind][1])
    api.db.execute(
        "UPDATE jobs SET packet = packet - 'head_sha' WHERE id = %s",
        (created["id"],),
    )
    job = world.runner.claim().json()["job"]
    assert job and job["job_id"] == created["id"]
    world.run_actions()
    assert [s["state"] for s in _context(world, kind)] == ["pending"]
    return job


def test_a_legacy_claims_pending_ends_when_its_fix_lands_on_another_head(ci, api):
    """SC-001 for a packet without a head: the claim's pending landed on A,
    the submitted fix posts its own success on C; A ends with that success
    too instead of keeping "working…"."""
    job = _legacy_claim(ci, api, "ci_fix")
    assert ci.report(job, _fix()).json()["job_state"] == "succeeded"
    ci.run_actions()
    expected = ("success", outcomes.FIX_SUBMITTED)
    for sha in (MOVED, SHA):
        final = _ci_statuses(ci, sha)[-1]
        assert (final["state"], final["description"]) == expected
    assert [s["state"] for s in _ci_statuses(ci)] == ["pending", "success"]


def test_a_legacy_claims_own_status_on_its_head_posts_once(api):
    """The job's own status already named the head the claim recorded: the
    claim's ending is skipped rather than posted twice."""
    world = _claimed_world(api)
    job = _legacy_claim(world, api, "address_review")
    outcome = {"run": run(True), "sha": SHA, "status": {"description": "addressed"}}
    assert world.report(job, outcome).json()["job_state"] == "succeeded"
    world.run_actions()
    assert [
        (s["state"], s["description"]) for s in _context(world, "address_review")
    ] == [("pending", "working…"), ("success", "addressed")]
    (ending,) = [
        a for a in world.actions(job["job_id"]) if "claim_head" in a["payload"]
    ]
    assert ending["state"] == "skipped"


def _legacy_create(world, api, kind):
    created = world.create(kind, pr=12, **CLAIMED[kind][1])
    api.db.execute(
        "UPDATE jobs SET packet = packet - 'head_sha' WHERE id = %s",
        (created["id"],),
    )
    return created


def _claim_sha(api, attempt_id):
    with api.db.transaction() as conn:
        claim = conn.execute(
            "SELECT detail FROM job_events WHERE attempt_id = %s AND sequence = 0",
            (attempt_id,),
        ).fetchone()
    return claim["detail"].get("status_sha")


@pytest.mark.parametrize("kind", sorted(CLAIMED))
@pytest.mark.parametrize("where", ["leased", "queued"])
def test_a_legacy_jobs_cancel_ends_every_claims_pending(api, kind, where):
    """SC-001 for a packet without a head: claimed on A, given back, claimed
    again on B, then cancelled — leased (the runner abandons) or requeued.
    Both heads' pendings end; the head the PR reached since gets nothing."""
    world = _claimed_world(api)
    created = _legacy_create(world, api, kind)
    first = world.runner.claim().json()["job"]
    assert first and first["job_id"] == created["id"]
    world.run_actions()
    given_back = world.report(first, {"reason": "runner shutting down"}, "abandon")
    assert given_back.json()["job_state"] == "queued"
    api.fake.pulls[("acme/app", 12)]["head"]["sha"] = MOVED
    second = world.runner.claim().json()["job"]
    assert second and second["attempt_id"] != first["attempt_id"]
    world.run_actions()
    assert (
        _claim_sha(api, first["attempt_id"]),
        _claim_sha(api, second["attempt_id"]),
    ) == (
        SHA,
        MOVED,
    )
    later = "f" * 40
    api.fake.pulls[("acme/app", 12)]["head"]["sha"] = later
    if where == "leased":
        assert _cancel(world, created["id"]) == "leased"
        stopped = world.report(second, {"reason": "cancelled"}, "abandon")
        assert stopped.json()["job_state"] == "cancelled"
    else:
        again = world.report(second, {"reason": "runner shutting down"}, "abandon")
        assert again.json()["job_state"] == "queued"
        assert _cancel(world, created["id"]) == "cancelled"
    world.run_actions()
    for sha in (SHA, MOVED):
        assert [(s["state"], s["description"]) for s in _context(world, kind, sha)] == [
            ("pending", "working…"),
            ("failure", "cancelled by operator"),
        ]
    assert _context(world, kind, later) == []


@pytest.mark.parametrize("kind", sorted(CLAIMED))
def test_a_legacy_pendings_retry_reuses_the_head_it_selected(api, kind, monkeypatch):
    """SC-001: the pending reached GitHub on A, then the action failed before
    it was recorded done (an ambiguous post). The PR moves to B; the retry
    posts on A again — the head the claim event recorded before the post —
    and the claim's ending lands there too, never on B."""
    world = _claimed_world(api)
    created = _legacy_create(world, api, kind)
    post = actions._post_status
    lost = []

    def post_then_fail(ctx, p, sha):
        result = post(ctx, p, sha)
        if p["state"] == "pending" and not lost:
            lost.append(sha)
            raise actions.GitHubUnavailable(0, "commit status")
        return result

    monkeypatch.setattr(actions, "_post_status", post_then_fail)
    job = world.runner.claim().json()["job"]
    assert job and job["job_id"] == created["id"]
    world.run_actions()
    assert lost == [SHA] and _claim_sha(api, job["attempt_id"]) == SHA
    api.fake.pulls[("acme/app", 12)]["head"]["sha"] = MOVED
    api.db.execute(
        "UPDATE plane_actions SET not_before = CURRENT_TIMESTAMP "
        "WHERE job_id = %s AND state = 'pending'",
        (created["id"],),
    )
    world.run_actions()
    assert [s["state"] for s in _context(world, kind)] == ["pending", "pending"]
    assert _context(world, kind, MOVED) == []
    assert _claim_sha(api, job["attempt_id"]) == SHA
    assert world.report(job, {"note": "declined"}, "fail").json()["job_state"] == (
        "failed"
    )
    world.run_actions()
    assert _context(world, kind)[-1]["state"] == "failure"
    assert _context(world, kind, MOVED) == []


def test_an_outcome_seen_on_the_built_head_lands_there_after_the_pr_moves(
    ci, api, monkeypatch
):
    """SC-001: the report saw the PR on the built head, then the PR moved
    before the plane ran the report's actions: the outcome (a status without
    a sha) still ends the built head's pending and the new head gets nothing."""
    job = ci.job("ci_fix", pr=12)
    drain = actions.run_due
    monkeypatch.setattr(actions, "run_due", lambda svc: 0)  # the report's drain
    report = _fix(after=SHA, final=SHA)
    assert ci.report(job, report, "fail").json()["job_state"] == "failed"
    api.fake.pulls[("acme/app", 12)]["head"]["sha"] = MOVED
    drain(api.app.state.services)
    assert [(s["state"], s["description"]) for s in _ci_statuses(ci)] == [
        ("pending", "working…"),
        ("failure", "no published fix"),
    ]
    assert _ci_statuses(ci, MOVED) == []


def test_a_submitted_fix_resolves_the_built_heads_pending_too(ci):
    job = ci.job("ci_fix", pr=12)
    assert ci.report(job, _fix()).json()["job_state"] == "succeeded"
    ci.run_actions()
    expected = ("success", outcomes.FIX_SUBMITTED)
    for sha in (MOVED, SHA):
        final = _ci_statuses(ci, sha)[-1]
        assert (final["state"], final["description"]) == expected
    assert [s["state"] for s in _ci_statuses(ci)] == ["pending", "success"]
    assert ci.counter("cifix:acme/app#12") == 0  # the reset, as today


def test_no_published_fix_on_the_current_head_posts_once(ci):
    job = ci.job("ci_fix", pr=12)
    report = _fix(after=SHA, final=SHA)
    assert ci.report(job, report, "fail").json()["job_state"] == "failed"
    ci.run_actions()
    assert [(s["state"], s["description"]) for s in _ci_statuses(ci)] == [
        ("pending", "working…"),
        ("failure", "no published fix"),
    ]
    assert ci.counter("cifix:acme/app#12") == 1  # the charge stays


# ── ci_fix: a non-code classification (control spec 020, US2) ──────────────

CIRERUN = "cirerun:acme/app#12"


def _classified(category="github_outage", cause="infrastructure", **over):
    """A protocol-15 ci_fix report: the run ended successfully, the PR's
    remote head did not move, and the agent classified the failure."""
    verdict = {
        "cause": cause,
        "category": category,
        "evidence": "jobs never acquired a runner; @octocat `<!-- autop -->`",
        "checks": ["tests", "lint"],
    }
    return _fix(after=SHA, final=SHA, progress=False, ci_failure=verdict) | over


def _grant(api, actions="write"):
    api.db.execute(
        "UPDATE app_installations SET permissions = jsonb_build_object("
        "'statuses', 'write', 'actions', %s::text) WHERE app = 'atc'",
        (actions,),
    )


def _reruns(world):
    with world.api.db.transaction() as conn:
        rows = conn.execute(
            "SELECT *, EXTRACT(EPOCH FROM not_before - created_at) AS delay "
            "FROM plane_actions WHERE kind = 'rerun_failed_ci' ORDER BY id"
        ).fetchall()
    return [dict(r) for r in rows]


def _sequence(world):
    with world.api.db.transaction() as conn:
        row = conn.execute(
            "SELECT attempts, evidence FROM retry_state WHERE scope = %s "
            "AND state_key = %s",
            (world.project, CIRERUN),
        ).fetchone()
    return (int(row["attempts"]), dict(row["evidence"])) if row else (0, {})


def _escalations(world, job_id=None):
    return [a for a in world.actions(job_id) if a["kind"] == "escalate"]


def _rerun_done(world):
    with world.api.db.transaction() as conn:
        conn.execute(
            "UPDATE plane_actions SET state = 'done' WHERE kind = 'rerun_failed_ci'"
        )


@pytest.fixture
def no_jitter(monkeypatch):
    from atc.flows import ci_rerun

    real = ci_rerun.backoff_seconds
    monkeypatch.setattr(
        ci_rerun, "backoff_seconds", lambda n, rand=None: real(n, lambda: 0.0)
    )


def test_a_classified_infrastructure_report_refunds_and_schedules_the_first_rerun(
    ci, api
):
    _grant(api)
    job = ci.job("ci_fix", pr=12)
    assert ci.counter("cifix:acme/app#12") == 1
    assert ci.report(job, _classified()).json()["job_state"] == "succeeded"
    assert ci.counter("cifix:acme/app#12") == 0  # the code-fix charge refunded
    attempts, evidence = _sequence(ci)
    assert attempts == 1 and evidence["head"] == SHA
    assert evidence["category"] == "github_outage" and len(evidence["reruns"]) == 1
    (row,) = _reruns(ci)
    assert 300 <= row["delay"] <= 330 and row["state"] == "pending"
    assert row["payload"] == {
        "head": SHA,
        "attempt": 1,
        "category": "github_outage",
        "sequence": job["job_id"],  # the job that started the sequence
    }
    assert evidence["sequence"] == job["job_id"]
    assert row["job_id"] is not None and str(row["job_id"]) == job["job_id"]
    (comment,) = [a for a in ci.actions(job["job_id"]) if a["kind"] == "comment_once"]
    body = comment["payload"]["body"]
    assert body.startswith("<!-- autop -->") and "github_outage" in body
    assert "rerun 1 of 6" in body and comment["payload"]["token"] in body
    # The runner's evidence is inert: no mention, no forged marker.
    assert "@octocat" not in body and body.count("<!--") == 2
    assert ci.state(job["job_id"]) == {
        "state": "succeeded",
        "note": "CI failure: github_outage; rerun 1/6 in 5 min",
    }
    assert _escalations(ci) == []
    ci.run_actions()
    assert {"name": "needs-human"} not in api.fake.pulls[("acme/app", 12)]["labels"]
    final = _ci_statuses(ci)[-1]
    assert (final["state"], final["description"]) == (
        "pending",
        "github_outage: rerun 1/6 in 5 min",
    )


def _classify(world, report=None):
    # CI is red on the head again (C51 builds a ci_fix only for a red rollup);
    # the test's own rollup comes back once the job exists.
    saved = world.api.fake.rollups.pop(("acme/app", 12), None)
    job = world.job("ci_fix", pr=12)
    if saved is not None:
        world.api.fake.rollups[("acme/app", 12)] = saved
    else:
        world.api.fake.rollups.pop(("acme/app", 12), None)
    state = world.report(job, report or _classified()).json()["job_state"]
    return job, state


def test_rerun_delays_double_from_five_minutes(ci, api, no_jitter):
    _grant(api)
    delays = []
    for _ in range(6):
        _classify(ci)
        delays.append(_reruns(ci)[-1]["delay"])
        _rerun_done(ci)  # the rerun ran and CI stayed red
    assert delays == [300, 600, 1200, 2400, 4800, 9600]
    assert [r["payload"]["attempt"] for r in _reruns(ci)] == [1, 2, 3, 4, 5, 6]
    assert _sequence(ci)[0] == 6 and ci.counter("cifix:acme/app#12") == 0


def test_the_seventh_classification_escalates_ci_rerun_cap(ci, api, no_jitter):
    _grant(api)
    for _ in range(6):
        _classify(ci)
        _rerun_done(ci)
    due = _sequence(ci)[1]["reruns"]
    job, state = _classify(ci, _classified("runner_unavailable"))
    assert state == "needs_human"
    assert len(_reruns(ci)) == 6  # no seventh rerun
    (escalation,) = _escalations(ci)
    assert escalation["payload"]["policy_id"] == "ci-rerun-cap"
    reason = escalation["payload"]["reason"]
    assert "runner_unavailable" in reason and len(due) == 6
    assert all(at in reason for at in due)
    assert ci.state(job["job_id"]) == {
        "state": "needs_human",
        "note": "CI failure: runner_unavailable — rerun cap reached",
    }
    assert ci.counter("cifix:acme/app#12") == 0


def test_a_billing_classification_escalates_at_once_without_a_rerun(ci, api):
    _grant(api)
    job, state = _classify(ci, _classified("spending_limit", "billing"))
    assert state == "needs_human"
    assert ci.counter("cifix:acme/app#12") == 0 and _reruns(ci) == []
    (escalation,) = _escalations(ci)
    assert escalation["payload"]["policy_id"] == "ci-billing-hold"
    assert "spending_limit" in escalation["payload"]["reason"]
    reason = escalation["payload"]["reason"]
    assert "jobs never acquired a runner" in reason
    assert "@octocat" not in reason and "<!--" not in reason  # inert evidence
    assert ci.state(job["job_id"]) == {
        "state": "needs_human",
        "note": "CI failure: spending_limit — needs a human",
    }
    assert _sequence(ci) == (0, {})


@pytest.mark.parametrize("row_state", ["pending", "running"])
def test_a_billing_classification_ends_the_heads_outstanding_rerun(ci, api, row_state):
    """SC-003: a rerun of the head scheduled while the billing ci_fix ran
    never requests a run, even before the asynchronous escalation adds
    `needs-human`; the sequence record itself stays."""
    from atc.flows import ci_rerun
    from atc.store import actions as outbox
    from atc.store import counters

    _grant(api)
    api.fake.installations[8810].permissions = {"actions": "write"}
    api.fake.add_workflow_run("acme/app", 1, SHA, "completed", "failure")
    job = ci.job("ci_fix", pr=12)  # claimed before the rerun was planned
    ws, pid = ci.workspace_id, ci.project
    record = {"head": SHA, "attempt": 1, "sequence": "s1", "reruns": ["x"]}
    with api.db.transaction() as conn:
        counters.bump(conn, ws, pid, CIRERUN)
        counters.set_evidence(conn, ws, pid, CIRERUN, record)
        outbox.plan(
            conn,
            ws,
            pid,
            f"{ci_rerun.group(APP['id'], 12)}:{SHA}:s1",
            [
                outbox.Planned(
                    ci_rerun.ACTION,
                    f"cirerun:{APP['id']}#12:{SHA}:1:s1",
                    APP["id"],
                    12,
                    {
                        "head": SHA,
                        "attempt": 1,
                        "category": "network",
                        "sequence": "s1",
                    },
                )
            ],
        )
    claimed = outbox.claim_due(api.db) if row_state == "running" else []
    assert [a.kind for a in claimed] == [ci_rerun.ACTION] * len(claimed)
    report = _classified("payment_failed", "billing")
    assert ci.report(job, report).json()["job_state"] == "needs_human"
    (row,) = _reruns(ci)
    assert (row["state"], row["result"]) == ("skipped", {"note": "billing hold"})
    assert all(not outbox.claim_current(api.db, a) for a in claimed)
    assert _sequence(ci) == (1, record)
    ci.run_actions()
    assert ci.writes("rerun_failed_jobs") == []
    assert {"name": "needs-human"} in api.fake.pulls[("acme/app", 12)]["labels"]
    assert [e["payload"]["policy_id"] for e in _escalations(ci)] == ["ci-billing-hold"]


def test_a_new_head_restarts_the_rerun_sequence(ci, api, no_jitter):
    _grant(api)
    with api.db.transaction() as conn:
        from atc.store import counters

        ws, pid = ci.workspace_id, ci.project
        counters.bump(conn, ws, pid, CIRERUN)
        counters.bump(conn, ws, pid, CIRERUN)
        old = {"head": "b" * 40, "attempt": 2, "reruns": ["x", "y"]}
        counters.set_evidence(conn, ws, pid, CIRERUN, old)
    _job, state = _classify(ci)
    assert state == "succeeded"
    attempts, evidence = _sequence(ci)
    assert (attempts, evidence["head"], len(evidence["reruns"])) == (1, SHA, 1)
    (row,) = _reruns(ci)
    assert row["delay"] == 300 and row["payload"]["attempt"] == 1


def test_a_late_report_for_an_older_head_never_supersedes_the_new_heads_sequence(
    ci, api, no_jitter
):
    """SC-002: the PR moved from H1 to H2 and H2's sequence is scheduled
    when H1's classification settles late. The PR's live head (read before
    the settle; a runner's own value is ignored) is not H1: H2's sequence
    and its pending rerun stay."""
    from atc.flows import ci_rerun
    from atc.store import actions as outbox
    from atc.store import counters

    _grant(api)
    job = ci.job("ci_fix", pr=12)  # built for H1 = SHA
    h2 = "c" * 40
    ws, pid = ci.workspace_id, ci.project
    with api.db.transaction() as conn:
        counters.bump(conn, ws, pid, CIRERUN)
        counters.bump(conn, ws, pid, CIRERUN)
        record = {"head": h2, "attempt": 2, "sequence": "h2", "reruns": ["x", "y"]}
        counters.set_evidence(conn, ws, pid, CIRERUN, record)
        outbox.plan(
            conn,
            ws,
            pid,
            f"{ci_rerun.group(APP['id'], 12)}:{h2}:h2",
            [
                outbox.Planned(
                    ci_rerun.ACTION,
                    f"cirerun:{APP['id']}#12:{h2}:2:h2",
                    APP["id"],
                    12,
                    {"head": h2, "attempt": 2, "category": "network", "sequence": "h2"},
                )
            ],
            delay_seconds=600,
        )
    api.fake.pulls[("acme/app", 12)]["head"]["sha"] = h2
    forged = _classified(**{ci_rerun.LIVE_HEAD: SHA})
    assert ci.report(job, forged).json()["job_state"] == "succeeded"
    assert ci.state(job["job_id"]) == {
        "state": "succeeded",
        "note": "CI failure: github_outage; head superseded, no rerun",
    }
    assert _sequence(ci) == (2, record)
    (row,) = _reruns(ci)
    assert (row["payload"]["head"], row["state"]) == (h2, "pending")
    assert ci.counter("cifix:acme/app#12") == 0  # still a non-code verdict
    assert _escalations(ci) == []


def test_a_new_head_classification_retries_while_the_pr_head_is_unreadable(
    ci, api, no_jitter
):
    """FR-016 and FR-018: the classification is for the PR's current head H2
    while the sequence still names H1, and GitHub cannot say which head is
    live. The report neither settles quietly as superseded (H2 would stay
    idle) nor hands the PR off: it is refused retryably and nothing changes;
    once the head reads again, the retried report restarts the sequence."""
    from atc.flows import ci_rerun
    from atc.store import actions as outbox
    from atc.store import counters

    _grant(api)
    job = ci.job("ci_fix", pr=12)  # built for the current head, SHA
    h1 = "b" * 40
    ws, pid = ci.workspace_id, ci.project
    with api.db.transaction() as conn:
        counters.bump(conn, ws, pid, CIRERUN)
        counters.bump(conn, ws, pid, CIRERUN)
        record = {"head": h1, "attempt": 2, "sequence": "h1", "reruns": ["x", "y"]}
        counters.set_evidence(conn, ws, pid, CIRERUN, record)
        outbox.plan(
            conn,
            ws,
            pid,
            f"{ci_rerun.group(APP['id'], 12)}:{h1}:h1",
            [
                outbox.Planned(
                    ci_rerun.ACTION,
                    f"cirerun:{APP['id']}#12:{h1}:2:h1",
                    APP["id"],
                    12,
                    {"head": h1, "attempt": 2, "category": "network", "sequence": "h1"},
                )
            ],
            delay_seconds=600,
        )
    api.fake.down = True  # the live head read fails
    try:
        assert ci.report(job, _classified()).status_code == 502
    finally:
        api.fake.down = False
    assert ci.state(job["job_id"])["state"] == "leased"
    assert _escalations(ci) == []
    assert _sequence(ci) == (2, record)
    (row,) = _reruns(ci)
    assert (row["payload"]["head"], row["state"]) == (h1, "pending")
    # The runner retries the report: the head reads, the sequence restarts.
    assert ci.report(job, _classified()).json()["job_state"] == "succeeded"
    assert ci.state(job["job_id"])["note"].endswith("rerun 1/6 in 5 min")
    assert _escalations(ci) == []
    assert _sequence(ci)[0] == 1
    assert ci.counter("cifix:acme/app#12") == 0  # still a non-code verdict


@pytest.mark.parametrize("case", ["unknown category", "run did not succeed"])
def test_an_ignored_classification_settles_while_the_pr_head_is_unreadable(
    ci, api, case
):
    """FR-020: a classification the settle ignores never reads the PR's live
    head, so another head's sequence and a GitHub outage never turn the
    report into a retryable 502: it settles exactly as before."""
    from atc.store import counters

    _grant(api)
    ws, pid = ci.workspace_id, ci.project
    record = {"head": "b" * 40, "attempt": 1, "sequence": "h1", "reruns": ["x"]}
    with api.db.transaction() as conn:
        counters.bump(conn, ws, pid, CIRERUN)
        counters.set_evidence(conn, ws, pid, CIRERUN, record)
    job = ci.job("ci_fix", pr=12)
    api.fake.down = True  # the live head read would fail
    try:
        response = ci.report(job, _classified() | IGNORED[case], "fail")
    finally:
        api.fake.down = False
    assert response.status_code == 200 and response.json()["job_state"] == "failed"
    assert ci.state(job["job_id"])["note"].endswith("; classification ignored")
    assert ci.counter("cifix:acme/app#12") == 1  # the charge stays
    assert _sequence(ci) == (1, record) and _reruns(ci) == []
    assert _escalations(ci) == []


def test_a_sequence_restarted_on_the_same_head_after_green_reruns_again(
    ci, api, no_jitter
):
    _grant(api)
    first, _ = _classify(ci)  # its row still waits when CI goes green
    with api.db.transaction() as conn:  # a green rollup ended the sequence
        conn.execute("DELETE FROM retry_state WHERE state_key = %s", (CIRERUN,))
    second, state = _classify(ci)
    assert state == "succeeded" and _sequence(ci)[0] == 1
    rows = _reruns(ci)
    assert [(r["payload"]["attempt"], r["state"]) for r in rows] == [
        (1, "skipped"),  # retired: it can never act for the new sequence
        (1, "pending"),
    ]
    assert rows[0]["result"] == {"note": "superseded schedule"}
    assert str(rows[1]["job_id"]) == second["job_id"]
    tokens = {
        a["payload"]["token"]
        for job in (first, second)
        for a in ci.actions(job["job_id"])
        if a["kind"] == "comment_once"
    }
    assert len(tokens) == 2


def test_a_green_reset_during_a_settlement_starts_a_clean_sequence(ci, api, no_jitter):
    """FR-007, constitution III: a green delivery removes the sequence while
    a classification settles. The settlement waits for the reset before it
    reads the record, so the restarted sequence carries none of the ended
    one's reruns and a later cap names only its own six."""
    import concurrent.futures
    import time

    _grant(api)
    for _ in range(3):
        _classify(ci)
        _rerun_done(ci)
    assert len(_sequence(ci)[1]["reruns"]) == 3
    job = ci.job("ci_fix", pr=12)

    def settling() -> bool:
        with api.db.transaction() as conn:
            row = conn.execute(
                "SELECT count(*) AS n FROM pg_stat_activity "
                "WHERE datname = current_database() AND wait_event_type = 'Lock' "
                "AND query ILIKE %s",
                ("%retry_state%",),
            ).fetchone()
        return row["n"] > 0

    pool = concurrent.futures.ThreadPoolExecutor(max_workers=1)
    with api.db.transaction() as conn:  # `_end_rerun_sequence`'s reset
        conn.execute(
            "SELECT 1 FROM retry_state WHERE state_key = %s FOR UPDATE", (CIRERUN,)
        )
        conn.execute("DELETE FROM retry_state WHERE state_key = %s", (CIRERUN,))
        report = pool.submit(ci.report, job, _classified())
        deadline = time.monotonic() + 10
        while not settling() and time.monotonic() < deadline:
            time.sleep(0.05)
        assert settling()
    assert report.result(timeout=10).json()["job_state"] == "succeeded"
    pool.shutdown()
    attempts, evidence = _sequence(ci)
    assert (attempts, evidence["sequence"]) == (1, job["job_id"])
    assert len(evidence["reruns"]) == 1  # the ended sequence's three are gone


def test_each_same_head_sequence_ends_green_with_its_own_success(ci, api, no_jitter):
    """SC-002: a sequence restarted on the same head after a green run posts
    its own pending status, and its own green delivery posts success again."""
    _grant(api)
    api.fake.rollups[("acme/app", 12)] = [
        {
            "__typename": "CheckRun",
            "name": "tests",
            "status": "COMPLETED",
            "conclusion": "SUCCESS",
        }
    ]
    green = {
        "repository": {"id": APP["id"], "full_name": "acme/app"},
        "action": "completed",
        "workflow_run": {
            "conclusion": "success",
            "head_sha": SHA,
            "head_branch": "feat/issue-3",
            "pull_requests": [{"number": 12}],
            "event": "pull_request",
        },
    }
    sequences = []
    for cycle in (1, 2):
        _classify(ci)
        sequences.append(_sequence(ci)[1]["sequence"])
        ci.run_actions()
        assert _ci_statuses(ci)[-1]["state"] == "pending"
        r = api.webhook("atc", "workflow_run", green, delivery=f"green-{cycle}")
        assert r.status_code == 200, r.text
        assert _sequence(ci) == (0, {})
        ci.run_actions()
        final = _ci_statuses(ci)[-1]
        assert (final["state"], final["description"]) == (
            "success",
            "CI green after a rerun",
        )
    assert sequences[0] != sequences[1]
    ended = [a for a in ci.actions() if a["dedup_key"].startswith("cirerun-green:")]
    assert [a["state"] for a in ended] == ["done", "done"]


def _go_green(world, api, delivery):
    api.fake.rollups[("acme/app", 12)] = [
        {
            "__typename": "CheckRun",
            "name": "tests",
            "status": "COMPLETED",
            "conclusion": "SUCCESS",
        }
    ]
    run = {
        "conclusion": "success",
        "head_sha": SHA,
        "head_branch": "feat/issue-3",
        "pull_requests": [{"number": 12}],
        "event": "pull_request",
    }
    green = {
        "repository": {"id": APP["id"], "full_name": "acme/app"},
        "action": "completed",
        "workflow_run": run,
    }
    r = api.webhook("atc", "workflow_run", green, delivery=delivery)
    assert r.status_code == 200, r.text


def _interrupted(world, state):
    """A rerun sequence's `Autop / ci-fix` status row whose executor died
    mid-call: its lease has lapsed, so the next round claims it again."""
    with world.api.db.transaction() as conn:
        conn.execute(
            "UPDATE plane_actions SET state = 'running', "
            "not_before = CURRENT_TIMESTAMP - INTERVAL '1 second' "
            "WHERE kind = 'status' AND payload ? 'rerun_fence' "
            "AND payload->>'state' = %s",
            (state,),
        )


def _ci_status_row(world, state):
    (row,) = [
        a
        for a in world.actions()
        if a["kind"] == "status"
        and "rerun_fence" in a["payload"]
        and a["payload"]["state"] == state
    ]
    return row


def test_a_pending_status_executed_after_green_never_overwrites_it(ci, api, no_jitter):
    """SC-002: the classification's pending status is retried after the green
    run that ended its sequence posted success. It is fenced on the sequence
    when it executes: skipped, so the success stays and automerge is not
    held behind a sequence that no longer exists."""
    _grant(api)
    _classify(ci)
    _go_green(ci, api, "green-1")
    assert _sequence(ci) == (0, {})
    ci.run_actions()
    assert _ci_statuses(ci)[-1]["state"] == "success"
    posted = len(_ci_statuses(ci))
    _interrupted(ci, "pending")  # the older pending status runs again last
    ci.run_actions()
    assert len(_ci_statuses(ci)) == posted
    assert _ci_statuses(ci)[-1]["state"] == "success"
    stale = _ci_status_row(ci, "pending")
    assert stale["state"] == "skipped"
    assert stale["last_error"].startswith("stale rerun status")


def test_a_green_status_never_hides_a_sequence_restarted_on_its_head(
    ci, api, no_jitter
):
    """SC-002: a green status retried after a classification restarted the
    sequence on the same head is skipped; the new pending one stays."""
    _grant(api)
    _classify(ci)
    _go_green(ci, api, "green-1")
    ci.run_actions()
    _classify(ci)  # CI red again on the same head: a new sequence
    ci.run_actions()
    posted = len(_ci_statuses(ci))
    _interrupted(ci, "success")
    ci.run_actions()
    assert len(_ci_statuses(ci)) == posted
    final = _ci_statuses(ci)[-1]
    assert (final["state"], final["description"]) == (
        "pending",
        "github_outage: rerun 1/6 in 5 min",
    )
    green = _ci_status_row(ci, "success")
    assert green["state"] == "skipped"
    assert green["last_error"] == "a rerun sequence is live on this head"


def test_a_pending_status_in_flight_never_overwrites_the_green_that_ends_it(
    ci, api, no_jitter, monkeypatch
):
    """SC-002, constitution III: the pending status passed its fence and is
    posting when the green run ends the sequence. The green status waits for
    that post (one lock per PR sequence from the fence to the post), so the
    success lands last and automerge is not held."""
    import concurrent.futures
    import time

    from atc.github import issues

    _grant(api)
    _classify(ci)
    _interrupted(ci, "pending")  # posted; its retry is the one in flight
    real, green, seen = issues.set_status, [], {}
    pool = concurrent.futures.ThreadPoolExecutor(max_workers=1)

    def green_status_running():
        rows = [
            a
            for a in ci.actions()
            if a["kind"] == "status"
            and a["payload"].get("rerun_fence")
            and a["payload"]["state"] == "success"
        ]
        return bool(rows) and rows[0]["state"] == "running"

    def pending_in_flight(*args, **kw):
        rerun = str(kw.get("description") or "").startswith("github_outage: rerun")
        if rerun and not green:
            green.append(
                pool.submit(lambda: (_go_green(ci, api, "green-1"), ci.run_actions()))
            )
            deadline = time.monotonic() + 10
            while not green_status_running() and time.monotonic() < deadline:
                time.sleep(0.05)
            seen["running"] = green_status_running()
            done, _ = concurrent.futures.wait(green, timeout=1)
            seen["waited"] = not done
            seen["early"] = [s for s in _ci_statuses(ci) if s["state"] == "success"]
        return real(*args, **kw)

    monkeypatch.setattr(issues, "set_status", pending_in_flight)
    ci.run_actions()
    green[0].result(timeout=10)
    pool.shutdown()
    # A failed check inside the post would be swallowed as a best-effort note.
    assert seen == {"running": True, "waited": True, "early": []}
    assert _sequence(ci) == (0, {})
    final = _ci_statuses(ci)[-1]
    assert (final["state"], final["description"]) == (
        "success",
        "CI green after a rerun",
    )
    descriptions = [s["description"] for s in _ci_statuses(ci)]
    assert descriptions[-2:] == [
        "github_outage: rerun 1/6 in 5 min",
        "CI green after a rerun",
    ]


@pytest.mark.parametrize("verdict", ["malformed", "valid"])
def test_a_published_fix_settles_as_submitted_and_ignores_its_classification(
    ci, api, verdict
):
    """US2-S8: a moved head is a submitted fix; any classification beside it
    is ignored, and the note says so."""
    _grant(api)
    job = ci.job("ci_fix", pr=12)
    ci_failure = _classified()["ci_failure"] if verdict == "valid" else "outage"
    report = _fix(ci_failure=ci_failure)
    assert ci.report(job, report).json()["job_state"] == "succeeded"
    assert ci.state(job["job_id"])["note"] == (
        "fix submitted; CI unverified; classification ignored"
    )
    assert ci.counter("cifix:acme/app#12") == 0
    (final,) = _ci_statuses(ci, MOVED)
    assert (final["state"], final["description"]) == (
        "success",
        "fix submitted; CI unverified",
    )
    assert _reruns(ci) == [] and _sequence(ci) == (0, {}) and _escalations(ci) == []


IGNORED = {
    "unknown category": {"ci_failure": {"cause": "infrastructure", "category": "x"}},
    "inconsistent cause": {
        "ci_failure": {"cause": "billing", "category": "network", "evidence": "e"}
    },
    "not an object": {"ci_failure": "github_outage"},
    "moved heads": {"remote_head_after": MOVED},
    "run did not succeed": {"run": run(False)},
    "no run": {"run": {}, "reason": "worktree unavailable"},
}


@pytest.mark.parametrize("case", sorted(IGNORED))
def test_an_invalid_or_inconsistent_classification_is_ignored(ci, api, case):
    _grant(api)
    baseline = {k: v for k, v in _classified().items() if k != "ci_failure"}
    expected = baseline | {k: v for k, v in IGNORED[case].items() if k != "ci_failure"}
    # Today's settle of the same report without the classification.
    job = ci.job("ci_fix", pr=12)
    today = ci.report(job, expected, "fail").json()["job_state"]
    today_note = ci.state(job["job_id"])["note"]
    charged = ci.counter("cifix:acme/app#12")
    job = ci.job("ci_fix", pr=12)
    report = _classified() | IGNORED[case]
    assert ci.report(job, report, "fail").json()["job_state"] == today == "failed"
    assert ci.counter("cifix:acme/app#12") == charged + 1  # the charge stays
    assert ci.state(job["job_id"])["note"] == f"{today_note}; classification ignored"
    assert _reruns(ci) == [] and _sequence(ci) == (0, {}) and _escalations(ci) == []


@pytest.mark.parametrize("classified", [True, False])
def test_a_fix_whose_head_moved_before_it_ran_is_superseded(ci, api, classified):
    """Control C51 (runner#45): the job was built for a red head the PR had
    already left when the fix started. Its 'no published fix' would land on
    the new head (green there) as a false failure: the run is skipped, its
    charge refunded, any classification moot. Spec 037 S1.2: the claim's
    pending on the built head ends `error`, naming the new head, which gets
    nothing."""
    _grant(api)
    job = ci.job("ci_fix", pr=12)
    charged = ci.counter("cifix:acme/app#12")
    moved = {
        "remote_head_before": "b" * 40,
        "remote_head_after": "b" * 40,
        "final_sha": "b" * 40,
    }
    report = (_classified() if classified else _fix()) | moved
    state = ci.report(job, report, "complete").json()["job_state"]
    assert state == "skipped"
    assert ci.state(job["job_id"])["note"] == outcomes.CI_FIX_SUPERSEDED_NOTE
    assert ci.counter("cifix:acme/app#12") == charged - 1
    ci.run_actions()
    assert _ci_statuses(ci, "b" * 40) == []
    assert [s["state"] for s in _ci_statuses(ci)] == ["pending", "error"]
    description = _ci_statuses(ci)[-1]["description"]
    assert description.startswith(outcomes.CI_FIX_SUPERSEDED_NOTE)
    assert "b" * 7 in description
    assert _reruns(ci) == [] and _escalations(ci) == []


def test_the_claim_status_ending_never_greens_a_live_rerun_sequence(ci, api):
    """Spec 037 US1 under spec 020's SC-002: the resolver's green ending on
    the built head is fenced like the sequence's own green, so it never turns
    a head with a live rerun sequence green — it still ends the claim's
    pending there (SC-001), as `error`; a red ending posts as is."""
    _grant(api)
    _classify(ci)
    _rerun_done(ci)  # the rerun ran; its sequence is still live on SHA
    job = ci.job("ci_fix", pr=12)
    assert ci.report(job, _fix()).json()["job_state"] == "succeeded"
    ci.run_actions()
    assert _ci_statuses(ci, MOVED)[-1]["state"] == "success"  # as today
    final = _ci_statuses(ci)[-1]
    assert (final["state"], final["description"]) == (
        "error",
        f"{outcomes.FIX_SUBMITTED}; {outcomes.CLAIM_RERUN_LIVE}",
    )
    assert all(s["state"] != "success" for s in _ci_statuses(ci))
    job = ci.job("ci_fix", pr=12)
    stopped = _fix(run=run(True, subtype="cancelled"), cancelled=True)
    assert ci.report(job, stopped, "fail").json()["job_state"] == "cancelled"
    ci.run_actions()
    final = _ci_statuses(ci)[-1]
    assert (final["state"], final["description"]) == (
        "failure",
        "cancelled by operator",
    )


def test_a_rerun_already_scheduled_ends_the_claims_pending_with_failure(ci, api):
    """FR-004: "rerun already scheduled" succeeds without a status of its
    own; the claim's pending on the built head ends `failure` with the note
    (the scheduled rerun's sequence posts its own statuses later)."""
    _grant(api)
    _classify(ci)  # the first rerun waits on SHA
    _rerun_done(ci)  # parked: its hold would keep the next ci_fix unclaimed
    job = ci.job("ci_fix", pr=12)
    api.db.execute(
        "UPDATE plane_actions SET state = 'pending' WHERE kind = 'rerun_failed_ci'"
    )
    assert ci.report(job, _classified()).json()["job_state"] == "succeeded"
    note = ci.state(job["job_id"])["note"]
    assert note.endswith("rerun already scheduled")
    ci.run_actions()
    final = _ci_statuses(ci)[-1]
    assert (final["state"], final["description"]) == ("failure", note)


@pytest.mark.parametrize("ok", [True, False])
def test_a_report_without_ci_failure_settles_as_today(ci, api, ok):
    _grant(api)
    job = ci.job("ci_fix", pr=12)
    report = _fix(after=SHA, final=SHA) if ok else _fix(False)
    assert ci.report(job, report, "fail").json()["job_state"] == "failed"
    note = ci.state(job["job_id"])["note"]
    assert note == ("no published fix" if ok else finish_run(report["run"], cap=0)[1])
    assert ci.counter("cifix:acme/app#12") == 1
    assert _reruns(ci) == [] and _sequence(ci) == (0, {})
    assert {a["kind"] for a in ci.actions(job["job_id"])} == {"status"}


def test_a_classification_without_actions_write_escalates_ci_rerun_unavailable(ci, api):
    _grant(api, "read")
    job, state = _classify(ci)
    assert state == "needs_human"
    assert ci.counter("cifix:acme/app#12") == 0 and _reruns(ci) == []
    (escalation,) = _escalations(ci)
    assert escalation["payload"]["policy_id"] == "ci-rerun-unavailable"
    assert "Actions: write" in escalation["payload"]["reason"]
    assert ci.state(job["job_id"]) == {
        "state": "needs_human",
        "note": "CI failure: github_outage — needs a human",
    }


def test_statuses_are_skipped_without_the_permission(api):
    api.fake.add_pull("acme/app", 12, sha=SHA, ref="feat/issue-3")
    world = World(api, statuses=False)
    job = world.job("ci_fix", pr=12)
    world.report(job, {"run": run(True), "sha": SHA, "progress": True})
    assert world.statuses(SHA) == []
    skipped = [a for a in world.actions(job["job_id"]) if a["kind"] == "status"]
    assert skipped and all(a["state"] == "skipped" for a in skipped)
    assert "Commit statuses: write" in skipped[0]["last_error"]


# ── address_review ───────────────────────────────────────────────────────────


@pytest.fixture
def mention(api):
    fake = api.fake
    fake.add_pull("acme/app", 12, sha=SHA, ref="feat/issue-3")
    fake.issue_comment_by_id[("acme/app", 55)] = {
        "id": 55,
        "body": "@autop-coder please rename x",
        "user": {"login": "bob"},
        "issue_url": "https://api.github.test/repos/acme/app/issues/12",
    }
    return World(api)


def _mention_job(world):
    return world.job("address_review", pr=12, comment_id=55)


def test_a_mention_round_reacts_and_reports_its_status(mention, api):
    job = _mention_job(mention)
    assert mention.counter("review-human:acme/app#12") == 1
    reactions = [(r["content"], r["app"]) for r in api.fake.reactions]
    assert reactions == [("eyes", "atc")]
    outcome = {
        "run": run(True),
        "sha": SHA,
        "status": {"description": "addressed"},
        "reaction": "hooray",
    }
    assert mention.report(job, outcome).json()["job_state"] == "succeeded"
    assert [r["content"] for r in api.fake.reactions] == ["hooray"]  # eyes removed
    assert mention.counter("review-human:acme/app#12") == 0
    revise = [s for s in mention.statuses() if s["context"] == "Autop / revise"]
    assert [s["state"] for s in revise] == ["pending", "success"]


def _revise(world, sha=SHA):
    return [s for s in world.statuses(sha) if s["context"] == "Autop / revise"]


@pytest.mark.parametrize("ok", [True, False])
def test_address_review_moved_head_run_resolves_the_revise_pending(mention, api, ok):
    """Spec 037 S1.7: the PR had moved to B before a run — successful or
    failed — that changed nothing: the built head's pending ends `failure`
    with the run's note, and B — the PR's actual head, where a status without
    a sha would land — gets no `Autop / revise` at all."""
    job = _mention_job(mention)
    api.fake.pulls[("acme/app", 12)]["head"]["sha"] = MOVED  # before the run
    outcome = {
        "run": run(ok, result="nothing to change"),
        "sha": MOVED,
        "remote_head_before": MOVED,
    }
    ended = mention.report(job, outcome, "complete" if ok else "fail")
    assert ended.json()["job_state"] == ("succeeded" if ok else "failed")
    mention.run_actions()
    final = _revise(mention)[-1]
    assert (final["state"], final["description"]) == (
        "failure",
        mention.state(job["job_id"])["note"],
    )
    assert _revise(mention, MOVED) == []


def test_address_review_pushed_failure_ends_the_built_head_alike(mention, api):
    """FR-005: the PR had moved to B before the run, which pushed C and failed:
    the outcome's state and status description land on B and C, and the built
    head's pending ends with the same — not the job's note."""
    job = _mention_job(mention)
    api.fake.pulls[("acme/app", 12)]["head"]["sha"] = MOVED  # before the run
    pushed = "c" * 40
    outcome = {
        "run": run(False, result="tests still red", pushed=True),
        "sha": MOVED,
        "remote_head_before": MOVED,
        "pushed": True,
        "pushed_sha": pushed,
        "status": {"description": "revision incomplete"},
    }
    assert mention.report(job, outcome, "fail").json()["job_state"] == "failed"
    mention.run_actions()
    note = mention.state(job["job_id"])["note"]
    assert note != "revision incomplete"
    expected = ("failure", "revision incomplete")
    for sha in (MOVED, pushed):
        assert [(s["state"], s["description"]) for s in _revise(mention, sha)] == [
            expected
        ]
    assert [(s["state"], s["description"]) for s in _revise(mention)] == [
        ("pending", "working…"),
        expected,
    ]


def test_a_cancelled_address_review_resolves_the_revise_pending(mention):
    job = _mention_job(mention)
    stopped = {"run": run(False, subtype="cancelled"), "sha": SHA, "cancelled": True}
    assert mention.report(job, stopped, "fail").json()["job_state"] == "cancelled"
    mention.run_actions()
    assert [(s["state"], s["description"]) for s in _revise(mention)] == [
        ("pending", "working…"),
        ("failure", "cancelled by operator"),
    ]
    assert mention.state(job["job_id"])["note"] == "cancelled by operator"


def test_two_fast_exits_escalate_as_atc_and_refund_the_attempt(mention, api):
    job = _mention_job(mention)
    outcome = {
        "run": run(False, subtype="agent_fast_exit"),
        "sha": SHA,
        "needs_human": True,
        "fast_exit_sessions": 2,
        "escalation": {
            "policy_id": "review-response-agent-fast-exit",
            "reason": "Autop started two sessions that exited early.",
        },
    }
    r = mention.report(job, outcome, "fail")
    assert r.json()["job_state"] == "needs_human"
    assert mention.counter("review-human:acme/app#12") == 0  # refunded
    comments = api.fake.comments[("acme/app", 12)]
    explanation = next(c for c in comments if "exited early" in c["body"])
    assert explanation["body"].startswith("<!-- autop -->\n")
    assert explanation["user"]["login"] == "autop-atc[bot]"
    labels = {x["name"] for x in api.fake.pulls[("acme/app", 12)]["labels"]}
    assert "needs-human" in labels
    with api.db.transaction() as conn:
        row = conn.execute("SELECT * FROM escalations").fetchone()
    assert row["reason"] == "review-response-agent-fast-exit"
    assert row["scope"] == "pr:acme/app#12" and row["status"] == "open"
    # A failed round with a trigger comment says so on the PR — but not when
    # it escalated (the explanation is the message).
    assert not any("attempt failed" in c["body"] for c in comments)


def test_a_bot_round_repeating_the_same_failure_is_handed_to_a_human(api):
    fake = api.fake
    fake.add_pull("acme/app", 12, sha=SHA, ref="feat/issue-3")
    world = World(api)
    review = {
        "id": 77,
        "body": "BLOCKING: fix the bug",
        "state": "CHANGES_REQUESTED",
        "user": {"login": "autop-reviewer[bot]"},
    }
    fake.reviews[("acme/app", 12)] = [review]
    failure = {
        "run": run(False, subtype="completion_missing", headline="no reply"),
        "sha": SHA,
        "failure_identity": "completion_missing",
    }
    first = world.job("address_review", pr=12, review_id=77)
    assert world.report(first, failure, "fail").json()["job_state"] == "failed"
    api.db.execute("UPDATE retry_state SET cooldown_until = NULL")
    second = world.job("address_review", pr=12, review_id=77)
    assert world.report(second, failure, "fail").json()["job_state"] == "needs_human"
    body = next(
        c["body"]
        for c in fake.comments[("acme/app", 12)]
        if "without observable progress" in c["body"]
    )
    assert "Last failure: no reply" in body


def _bot_world(api):
    fake = api.fake
    fake.add_pull("acme/app", 12, sha=SHA, ref="feat/issue-3")
    fake.reviews[("acme/app", 12)] = [
        {
            "id": 77,
            "body": "BLOCKING: fix the bug",
            "state": "CHANGES_REQUESTED",
            "user": {"login": "autop-reviewer[bot]"},
        }
    ]
    return World(api)


@pytest.mark.parametrize(
    "subtype", ["worktree_missing", "worktree_probe_failed", "review_worktree_foreign"]
)
def test_a_recoverable_review_worktree_preflight_is_a_charged_replayable_failure(
    api, subtype
):
    """Core 0272b4b (#397) / e36f1fc (#402): the runner already repaired and
    retried once. What is left is an ordinary charged attempt: no hand-off, no
    no-progress fingerprint (so a repeat is not terminal), no consumption."""
    world = _bot_world(api)
    failure = {
        "run": run(False, subtype=subtype, result="address_review deferred"),
        "sha": SHA,
        "failure_identity": subtype,
    }
    for attempt in (1, 2):
        job = world.job("address_review", pr=12, review_id=77)
        r = world.report(job, failure, "fail")
        assert r.json()["job_state"] == "failed"
        assert world.counter("review:acme/app#12") == attempt  # the charge stays
    with api.db.transaction() as conn:
        progress = conn.execute(
            "SELECT 1 FROM retry_state WHERE state_key LIKE 'review-progress:%'"
        ).fetchone()
        consumed = conn.execute(
            "SELECT 1 FROM retry_state WHERE state_key LIKE 'review-consumed:%'"
        ).fetchone()
        escalations = conn.execute("SELECT 1 FROM escalations").fetchone()
    assert progress is None and consumed is None and escalations is None
    labels = {x["name"] for x in api.fake.pulls[("acme/app", 12)]["labels"]}
    assert "needs-human" not in labels


def test_a_recoverable_preflight_posts_no_will_not_retry_notice(mention, api):
    job = _mention_job(mention)
    outcome = {"run": run(False, subtype="worktree_probe_failed"), "sha": SHA}
    assert mention.report(job, outcome, "fail").json()["job_state"] == "failed"
    comments = api.fake.comments.get(("acme/app", 12), [])
    assert not any("attempt failed" in c["body"] for c in comments)
    assert [r["content"] for r in api.fake.reactions] == ["confused"]


def test_verified_residue_hands_off_and_keeps_its_charge(api):
    """Only `worktree_dirty` hands off at once; unlike two fast exits, the
    review attempt was spent (the core never refunded it)."""
    world = _bot_world(api)
    job = world.job("address_review", pr=12, review_id=77)
    outcome = {
        "run": run(False, subtype="worktree_dirty"),
        "sha": SHA,
        "needs_human": True,
        "escalation": {
            "policy_id": "review-response-dirty-worktree",
            "reason": "Autop refused to reuse verified review worktree residue. "
            "worktree_dirty: git status --porcelain: ?? scratch.txt.",
        },
    }
    assert world.report(job, outcome, "fail").json()["job_state"] == "needs_human"
    assert world.counter("review:acme/app#12") == 1
    with api.db.transaction() as conn:
        row = conn.execute("SELECT * FROM escalations").fetchone()
    assert row["reason"] == "review-response-dirty-worktree"
    body = next(
        c["body"]
        for c in api.fake.comments[("acme/app", 12)]
        if "verified review worktree residue" in c["body"]
    )
    assert "git status --porcelain: ?? scratch.txt" in body


# ── implement ────────────────────────────────────────────────────────────────


@pytest.fixture
def impl(api):
    fake = api.fake
    fake.issues[("acme/app", 7)] = {
        "number": 7,
        "id": 7007,
        "body": "Do the thing",
        "state": "open",
        "labels": [{"name": "P1"}],
    }
    fake.add_card("acme", 1, "acme/app", 7, status="In Progress")
    return World(api)


def _implement(world):
    return world.job("implement", issue=7)


def test_valid_head_sha_plans_one_status(impl, api):
    api.fake.add_pull("acme/app", 21, sha=SHA, ref="feat/issue-7", draft=True)
    job = _implement(impl)
    outcome = {"run": run(True, pr="21"), "pr": 21, "head_sha": SHA}
    assert impl.report(job, outcome).json()["job_state"] == "succeeded"
    statuses = [a for a in impl.actions(job["job_id"]) if a["kind"] == "status"]
    assert len(statuses) == 1
    assert statuses[0]["payload"]["sha"] == SHA


@pytest.mark.parametrize(
    "value,accepted",
    [
        ("feature/head", False),
        ("..", False),
        ("%2e", False),
        ("a" * 40 + " ", False),
        ("a" * 12, False),
        ("b" * 64, True),
    ],
)
def test_invalid_status_sha_is_dropped_with_field_note(impl, api, value, accepted):
    api.fake.add_pull("acme/app", 21, sha=SHA, ref="feat/issue-7", draft=True)
    job = _implement(impl)
    outcome = {"run": run(True, pr="21"), "pr": 21, "head_sha": value}
    assert impl.report(job, outcome).json()["job_state"] == "succeeded"
    (status,) = [a for a in impl.actions(job["job_id"]) if a["kind"] == "status"]
    if accepted:
        assert status["payload"]["sha"] == value
        assert impl.state(job["job_id"])["note"] == "done"
    else:
        assert "sha" not in status["payload"]
        assert impl.state(job["job_id"])["note"] == (
            "done; status sha rejected: head_sha"
        )


def test_invalid_pushed_sha_is_dropped_with_its_field_note(mention):
    job = _mention_job(mention)
    invalid = "refs/heads/feature"
    outcome = {
        "run": run(True, pushed=True),
        "sha": SHA,
        "pushed": True,
        "pushed_sha": invalid,
    }
    assert mention.report(job, outcome).json()["job_state"] == "succeeded"
    assert all(
        action["payload"].get("sha") != invalid
        for action in mention.actions(job["job_id"])
        if action["kind"] == "status"
    )
    assert mention.state(job["job_id"])["note"].endswith(
        "status sha rejected: pushed_sha"
    )


def test_a_published_pr_is_ready_but_human_requests_wait_for_final_review(api):
    fake = api.fake
    fake.issues[("acme/app", 7)] = {"number": 7, "body": "x", "state": "open"}
    fake.add_card("acme", 1, "acme/app", 7, status="In Progress")
    fake.add_pull("acme/app", 21, sha=SHA, ref="feat/issue-7", draft=True, labels=())
    world = World(
        api,
        {
            "agents": {"flows": {"pr_review": {"runtime": "claude"}}},
            "obligatory_reviewers": {"acme/app": ["bob"]},
        },
    )
    job = _implement(world)
    outcome = {"run": run(True, pr="21"), "pr": 21, "head_sha": SHA, "branch": "x"}
    assert world.report(job, outcome).json()["job_state"] == "succeeded"
    pull = fake.pulls[("acme/app", 21)]
    assert pull["draft"] is False and {"name": "autop"} in pull["labels"]
    order = [w["what"] for w in world.writes() if w["number"] == 21]
    # Spec 007: the native issue link lands between the label and ready.
    assert order.index("labels") < order.index("link") < order.index("ready")
    assert fake.pulls[("acme/app", 21)]["closes"] == [7]
    assert world.writes("requested_reviewers") == []
    assert fake.card("acme", 1, "acme/app", 7)["status"] == "Ready for Review"
    status = world.statuses(SHA)[-1]
    assert (status["context"], status["description"]) == (
        "Autop / implement",
        "PR opened",
    )


@pytest.mark.parametrize("approval", [True, False])
def test_local_pre_review_requires_final_approval_and_does_not_queue_a_draft_review(
    api, approval
):
    from atc.protocol import PROTOCOL_MAX

    fake = api.fake
    fake.issues[("acme/app", 7)] = {"number": 7, "body": "x", "state": "open"}
    fake.add_card("acme", 1, "acme/app", 7, status="In Progress")
    fake.add_pull("acme/app", 21, sha=SHA, ref="feat/issue-7", draft=True)
    world = World(
        api,
        {
            "agents": {
                "flows": {
                    "pr_review": {"runtime": "claude"},
                    "pre_review": {"runtime": "codex", "model": "gpt-5.6-sol"},
                }
            }
        },
    )
    world.runner.register(
        protocol_max=PROTOCOL_MAX,
        repos_ready=["acme/app", "acme/control"],
        runtimes_ready=["claude", "codex"],
    )
    created = world.create("implement", issue=7)
    _legacy_local_review(api, created["id"])
    job = world.runner.claim(protocol_max=PROTOCOL_MAX).json()["job"]
    assert job["job_id"] == created["id"]
    detail = {"run": run(True, pr="21"), "pr": 21, "head_sha": SHA}
    if approval:
        detail["pre_review"] = {"verdict": "APPROVE", "head_sha": SHA}
    response = world.report(job, detail)
    assert response.json()["job_state"] == ("succeeded" if approval else "needs_human")
    assert fake.pulls[("acme/app", 21)]["draft"] is not approval
    with api.db.transaction() as conn:
        assert (
            conn.execute(
                "SELECT count(*) AS n FROM jobs WHERE kind = 'pre_review'"
            ).fetchone()["n"]
            == 0
        )
    assert fake.card("acme", 1, "acme/app", 7)["status"] == (
        "Ready for Review" if approval else "Blocked"
    )


def _legacy_local_review(api, job_id):
    """A packet queued by protocol-9 ATC must retain its original contract."""
    api.db.execute(
        "UPDATE jobs SET packet = packet || %s::jsonb WHERE id = %s",
        ('{"pre_review":{"route":{"full":{"provider":"claude"}}}}', job_id),
    )


def test_a_changed_head_cannot_run_the_deferred_ready_or_card_actions(api, monkeypatch):
    from atc import actions
    from atc.protocol import PROTOCOL_MAX

    fake = api.fake
    fake.issues[("acme/app", 7)] = {"number": 7, "body": "x", "state": "open"}
    fake.add_card("acme", 1, "acme/app", 7, status="In Progress")
    fake.add_pull("acme/app", 21, sha=SHA, ref="feat/issue-7", draft=True)
    world = World(
        api,
        {"agents": {"flows": {"pre_review": {"runtime": "claude", "model": "sonnet"}}}},
    )
    world.runner.register(
        protocol_max=PROTOCOL_MAX,
        repos_ready=["acme/app", "acme/control"],
        runtimes_ready=["claude"],
    )
    created = world.create("implement", issue=7)
    _legacy_local_review(api, created["id"])
    job = world.runner.claim(protocol_max=PROTOCOL_MAX).json()["job"]
    with monkeypatch.context() as patch:
        patch.setattr(actions, "run_due", lambda *a, **k: 0)
        world.report(
            job,
            {
                "run": run(True),
                "pr": 21,
                "head_sha": SHA,
                "pre_review": {"verdict": "APPROVE", "head_sha": SHA},
            },
        )
    fake.pulls[("acme/app", 21)]["head"]["sha"] = MOVED
    world.run_actions()
    assert fake.pulls[("acme/app", 21)]["draft"] is True
    assert fake.card("acme", 1, "acme/app", 7)["status"] == "In Progress"


def test_a_question_pause_blocks_the_card(impl, api):
    # Spec 005 US2, a deliberate correction of the core's `succeeded`.
    job = _implement(impl)
    outcome = {"run": run(True, subtype="paused-on-question", result="paused")}
    assert impl.report(job, outcome).json()["job_state"] == "needs_human"
    assert api.fake.card("acme", 1, "acme/app", 7)["status"] == "Blocked"


PRE_REVIEW_ON = {
    "agents": {
        "flows": {
            "pr_review": {"runtime": "claude"},
            "pre_review": {"runtime": "codex", "model": "gpt-5.6-sol"},
        }
    }
}


@pytest.mark.parametrize("ok", [True, False])
@pytest.mark.parametrize("config", [None, PRE_REVIEW_ON])
def test_unknown_or_late_hold_blocks_publication_and_ready(
    api, monkeypatch, ok, config
):
    """Scenarios 2-3: a pause report is a blocked hand-off whatever else it
    carries (a PR, a failed run), settled without a GitHub read; a hold that
    lands after a published settle is the outbox's (test_implement_holds)."""
    from atc.flows import implementation_hold
    from atc.protocol import PROTOCOL_MAX

    fake = api.fake
    fake.issues[("acme/app", 7)] = {"number": 7, "body": "x", "state": "open"}
    fake.add_card("acme", 1, "acme/app", 7, status="In Progress")
    fake.add_pull("acme/app", 21, sha=SHA, ref="feat/issue-7", draft=True, labels=())
    world = World(api, config)
    if config is PRE_REVIEW_ON:
        # A protocol-9 local pre-review packet (queued before C15): a held
        # report carries no approval, and is still not read as a failed
        # pre-review.
        world.runner.register(
            protocol_max=PROTOCOL_MAX,
            repos_ready=["acme/app", "acme/control"],
            runtimes_ready=["claude", "codex"],
        )
        _legacy_local_review(api, world.create("implement", issue=7)["id"])
        job = world.runner.claim(protocol_max=PROTOCOL_MAX).json()["job"]
        assert job["packet"]["pre_review"]
    else:
        job = _implement(world)
    monkeypatch.setattr(
        implementation_hold,
        "check",
        lambda *a, **k: pytest.fail("the settle read GitHub"),
    )
    detail = {
        "run": run(ok, subtype="paused-on-question", result="waiting on #9", pr="21"),
        "pr": 21,
        "head_sha": SHA,
        "branch": "feat/issue-7",
    }
    assert world.report(job, detail).json()["job_state"] == "needs_human"
    assert world.state(job["job_id"])["note"] == "waiting on #9"
    assert [a["kind"] for a in world.actions(job["job_id"])] == ["card"]
    assert ("acme/app", 7) not in fake.comments  # no escalation over the hold
    pull = fake.pulls[("acme/app", 21)]
    assert pull["draft"] is True and not pull["labels"]
    assert fake.card("acme", 1, "acme/app", 7)["status"] == "Blocked"
    with api.db.transaction() as conn:
        assert (
            conn.execute("SELECT 1 FROM jobs WHERE kind <> 'implement'").fetchone()
            is None
        )


def test_resolved_hold_continues_preserved_branch(impl, api):
    """Scenario 4: the pause files nothing and removes nothing, so once a
    person lifts the hold the next implement continues the same branch."""
    fake = api.fake
    fake.add_pull("acme/app", 21, sha=SHA, ref="feat/issue-7", draft=True)
    job = _implement(impl)
    worked = fake.issues[("acme/app", 7)]
    worked["labels"] += [{"name": "blocked-on-question"}, {"name": "another-hold"}]
    paused = {
        "run": run(True, subtype="paused-on-question", result="waiting on an answer"),
        "branch": "feat/issue-7",
    }
    assert impl.report(job, paused).json()["job_state"] == "needs_human"
    assert not impl.writes("unlabel") and not impl.writes("create_issue")
    assert not impl.writes("blocked_by") and not impl.writes("labels")
    worked["labels"] = [
        x for x in worked["labels"] if x["name"] != "blocked-on-question"
    ]
    fake.card("acme", 1, "acme/app", 7)["status"] = "In Progress"
    again = _implement(impl)
    assert again["packet"]["branch"] == job["packet"]["branch"] == "feat/issue-7"
    outcome = {"run": run(True, pr="21"), "pr": 21, "head_sha": SHA}
    assert impl.report(again, outcome).json()["job_state"] == "succeeded"
    assert fake.pulls[("acme/app", 21)]["draft"] is False
    assert fake.card("acme", 1, "acme/app", 7)["status"] == "Ready for Review"
    assert {"name": "another-hold"} in worked["labels"]


@pytest.mark.parametrize("ok", [True, False])
def test_blocked_implementation_cannot_publish_even_with_a_pr(impl, api, ok):
    api.fake.add_pull("acme/app", 21, sha=SHA, ref="feat/issue-7", draft=True)
    job = _implement(impl)
    detail = {
        "run": run(ok, subtype="implementation_blocked", result="needs-human hold"),
        "pr": 21,
        "head_sha": SHA,
        "branch": "feat/issue-7",
    }
    assert impl.report(job, detail).json()["job_state"] == "needs_human"
    assert api.fake.pulls[("acme/app", 21)]["draft"] is True
    assert api.fake.card("acme", 1, "acme/app", 7)["status"] == "Blocked"
    assert not any(
        a["kind"] in {"ready", "enqueue", "reviewers"}
        for a in impl.actions(job["job_id"])
    )


TOKEN = "ghp_" + "A" * 36


def _unverified(world, job, *, headline="Claude login failed: " + TOKEN, **over):
    blocked = run(
        False,
        subtype="implementation_blocked",
        result="could not verify implementation holds",
        headline=headline,
        **over,
    )
    detail = {"run": blocked, "head_sha": SHA, "branch": "feat/issue-7"}
    return world.report(job, detail, "fail")


def _hand_offs(api):
    return [
        c["body"]
        for c in api.fake.comments.get(("acme/app", 7), [])
        if "could not verify the holds" in c["body"]
    ]


def test_unverified_hold_ending_escalates_with_runner_and_cause(impl, api):
    """Spec 026 S1.1: the unverified sentinel is handed off on the issue
    (runner name, redacted cause) ahead of the Blocked move and the status."""
    api.db.execute("UPDATE runners SET name = 'macmini-1'")
    job = _implement(impl)
    # The plane-side marker is plane-owned: a runner's own value is dropped;
    # runner text never carries an outbox comment marker.
    headline = "Claude login failed: " + TOKEN + " <!-- autop-action 1 -->"
    spoofed = _unverified(impl, job, headline=headline, hold_verification="plane")
    assert spoofed.json()["job_state"] == "needs_human"
    assert impl.state(job["job_id"]) == {
        "state": "needs_human",
        "note": "could not verify implementation holds",
    }
    planned = impl.actions(job["job_id"])
    assert [a["kind"] for a in planned] == ["escalate", "card", "status"]
    assert len({a["group_key"] for a in planned}) == 1
    escalation = planned[0]["payload"]
    assert escalation["policy_id"] == "implement-hold-unverified"
    reason = escalation["reason"]
    assert "could not verify the holds on issue #7" in reason
    assert "before publishing" in reason
    # The text of control spec 026 `contracts/escalation-comment.md`.
    assert reason == (
        "Autop could not verify the holds on issue #7 (its labels, blocked-by "
        "dependencies and `Blocked-by:` references) before publishing its pull "
        "request, so the publication was stopped where it stood. Runner "
        "`macmini-1` recorded: `Claude login failed: [redacted] <!- - "
        "autop-action 1 -->`. Check the runner and the issue's blockers and "
        "references, then publish the draft by hand, or remove the needs-human "
        "label and return the card to Todo."
    )
    assert TOKEN not in reason
    assert "plane's own" not in reason
    assert "publish the draft by hand" in reason
    assert "remove the needs-human label and return the card to Todo" in reason
    (body,) = _hand_offs(api)
    assert TOKEN not in body
    assert {"name": "needs-human"} in api.fake.issues[("acme/app", 7)]["labels"]
    assert api.fake.card("acme", 1, "acme/app", 7)["status"] == "Blocked"
    assert impl.statuses()[-1]["state"] == "failure"


def test_unverified_hold_escalation_redacts_the_runner_name(impl, api):
    """Spec 026 FR-002: a runner name carrying a token or an authenticated
    URL is named redacted; neither secret reaches the issue."""
    url = "https://deploy:hunter2secret@git.example.com/x"
    api.db.execute("UPDATE runners SET name = %s", (f"mini {TOKEN} {url}",))
    job = _implement(impl)
    assert _unverified(impl, job).json()["job_state"] == "needs_human"
    (escalation,) = [a for a in impl.actions(job["job_id"]) if a["kind"] == "escalate"]
    reason = escalation["payload"]["reason"]
    assert "Runner `mini [redacted] https://[redacted]@git.example.com/x`" in reason
    impl.run_actions()
    (body,) = _hand_offs(api)
    for secret in (TOKEN, "hunter2secret"):
        assert secret not in reason
        assert secret not in body


@pytest.mark.parametrize("case", ["replayed", "pre-labelled"])
def test_unverified_hold_escalation_is_posted_once(impl, api, case):
    """Spec 026 S1.2: a redelivered terminal report plans nothing new, and an
    issue that already carries needs-human gets no comment."""
    job = _implement(impl)
    labels = api.fake.issues[("acme/app", 7)]["labels"]
    if case == "pre-labelled":
        labels.append({"name": "needs-human"})
    assert _unverified(impl, job).json()["job_state"] == "needs_human"
    if case == "replayed":
        assert _unverified(impl, job).json()["job_state"] == "needs_human"
    impl.run_actions()
    assert len(_hand_offs(api)) == (1 if case == "replayed" else 0)
    assert [a["kind"] for a in impl.actions(job["job_id"])].count("escalate") == 1
    assert labels.count({"name": "needs-human"}) == 1
    assert api.fake.card("acme", 1, "acme/app", 7)["status"] == "Blocked"


@pytest.mark.parametrize(
    "subtype, result",
    [
        ("implementation_blocked", "needs-human hold on issue #7"),
        ("implementation_blocked", "human-task hold on issue #7"),
        ("implementation_blocked", "blocked-on-question hold on issue #7"),
        ("implementation_blocked", "open native implementation dependency"),
        ("paused-on-question", "waiting on an answer"),
    ],
)
def test_confirmed_hold_endings_keep_their_settlement(impl, api, subtype, result):
    """Spec 026 S1.4: a confirmed hold is already a person's: Blocked, the
    reason as the note, and no new comment or label."""
    job = _implement(impl)
    detail = {"run": run(False, subtype=subtype, result=result), "head_sha": SHA}
    assert impl.report(job, detail, "fail").json()["job_state"] == "needs_human"
    assert impl.state(job["job_id"])["note"] == result
    kinds = [a["kind"] for a in impl.actions(job["job_id"])]
    assert "escalate" not in kinds
    assert kinds == (
        ["card", "status"] if subtype == "implementation_blocked" else ["card"]
    )
    assert ("acme/app", 7) not in api.fake.comments
    assert {"name": "needs-human"} not in api.fake.issues[("acme/app", 7)]["labels"]
    assert api.fake.card("acme", 1, "acme/app", 7)["status"] == "Blocked"


def test_plane_rewritten_unverified_hold_names_the_plane_check(impl, api, monkeypatch):
    """Spec 026 S1.5: the plane's own unreadable re-check escalates like a
    runner's, naming the plane-side verification; a removed runner is named
    by its id."""
    from types import SimpleNamespace

    from atc.flows import implementation_hold, outcomes_implement

    api.fake.add_pull("acme/app", 21, sha=SHA, ref="feat/issue-7", draft=True)
    job = _implement(impl)
    monkeypatch.setattr(
        implementation_hold, "check", lambda *a, **k: implementation_hold.UNKNOWN
    )
    detail = {"run": run(True, pr="21"), "pr": 21, "head_sha": SHA}
    assert impl.report(job, detail).json()["job_state"] == "needs_human"
    assert api.fake.pulls[("acme/app", 21)]["draft"] is True
    kinds = [a["kind"] for a in impl.actions(job["job_id"])]
    assert kinds.index("escalate") < kinds.index("card") < kinds.index("status")
    (escalation,) = [a for a in impl.actions(job["job_id"]) if a["kind"] == "escalate"]
    reason = escalation["payload"]["reason"]
    assert (
        "stood. The control plane's own re-check could not read the holds (no "
        "usable installation token or a rejected read); the runner `mini` "
        "recorded: `" in reason
    )
    assert len(_hand_offs(api)) == 1

    class Rollback(Exception):
        pass

    stub = SimpleNamespace(id=job["job_id"], workspace_id=impl.workspace_id, number=7)
    plane = {"hold_verification": "plane", "headline": ""}
    with pytest.raises(Rollback), api.db.transaction() as conn:
        runner_id = conn.execute(
            "SELECT runner_id FROM attempts WHERE job_id = %s", (job["job_id"],)
        ).fetchone()["runner_id"]
        conn.execute("DELETE FROM runners WHERE id::text = %s", (runner_id,))
        removed = outcomes_implement._unverified_reason(conn, stub, plane)
        # The runner's own gate sets the headline to the sentinel: no cause.
        echoes = [
            outcomes_implement._unverified_reason(conn, stub, {"headline": h})
            for h in (implementation_hold.UNKNOWN + ".\n", "  \n ", None)
        ]
        raise Rollback
    assert (
        "a rejected read); the runner "
        f"`{runner_id}` recorded no reason. Check the runner and" in removed
    )
    for echo in echoes:
        assert (
            f"Runner `{runner_id}` recorded: the runner recorded no reason. "
            "Check the runner and the issue's blockers" in echo
        )


def test_a_hold_added_after_settlement_prevents_the_delayed_ready_action(
    impl, api, monkeypatch
):
    from atc import actions

    api.fake.add_pull("acme/app", 21, sha=SHA, ref="feat/issue-7", draft=True)
    job = _implement(impl)
    with monkeypatch.context() as patch:
        patch.setattr(actions, "run_due", lambda *a, **k: 0)
        impl.report(job, {"run": run(True), "pr": 21, "head_sha": SHA})
    api.fake.issues[("acme/app", 7)]["labels"].append({"name": "needs-human"})
    impl.run_actions()
    assert api.fake.pulls[("acme/app", 21)]["draft"] is True
    assert api.fake.card("acme", 1, "acme/app", 7)["status"] == "Blocked"


@pytest.mark.parametrize("kind", ["label", "native", "body", "unknown"])
def test_plane_revalidates_a_legacy_success_report_and_replays_without_republishing(
    impl, api, kind, monkeypatch
):
    from atc.flows import implementation_hold

    api.fake.add_pull("acme/app", 21, sha=SHA, ref="feat/issue-7", draft=True)
    job = _implement(impl)
    worked = api.fake.issues[("acme/app", 7)]
    if kind == "label":
        worked["labels"].append({"name": "needs-human"})
    elif kind == "native":
        api.fake.dependencies[("acme/app", 7)] = [{"number": 8, "state": "open"}]
    elif kind == "body":
        worked["body"] += "\nBlocked-by: #8"
        api.fake.issues[("acme/app", 8)] = {"number": 8, "state": "open"}
    else:
        monkeypatch.setattr(
            implementation_hold, "check", lambda *a, **k: implementation_hold.UNKNOWN
        )
    detail = {"run": run(True), "pr": 21, "head_sha": SHA}
    assert impl.report(job, detail).json()["job_state"] == "needs_human"
    assert api.fake.pulls[("acme/app", 21)]["draft"] is True
    assert api.fake.card("acme", 1, "acme/app", 7)["status"] == "Blocked"
    monkeypatch.setattr(
        implementation_hold,
        "check",
        lambda *a, **k: pytest.fail("terminal replay re-read GitHub"),
    )
    assert impl.report(job, detail).json()["job_state"] == "needs_human"


def test_unpublished_work_is_escalated_blocked_and_needs_a_human(impl, api):
    job = _implement(impl)
    outcome = {
        "run": run(False, subtype="publication_failed", headline="no PR found"),
        "branch": "feat/issue-7",
        "preserved_branch": "feat/issue-7",
    }
    assert impl.report(job, outcome, "fail").json()["job_state"] == "needs_human"
    body = api.fake.comments[("acme/app", 7)][-1]["body"]
    assert "Implement recovery required for `feat/issue-7`" in body
    assert "Unverified work was pushed to recovery branch `feat/issue-7`." in body
    # Control C77: the hand-off links the job whose evidence explains it.
    assert f"Job: https://app.example.test/jobs/{job['job_id']}" in body
    assert {"name": "needs-human"} in api.fake.issues[("acme/app", 7)]["labels"]
    assert api.fake.card("acme", 1, "acme/app", 7)["status"] == "Blocked"


def test_an_unproven_publication_is_a_hand_off_without_a_recovery_push(impl, api):
    """Core 5e418e2 (#417) / b4c1b5d (#421): an unreadable remote (or a push
    without exact proof) is `publication_check_failed` — escalated and
    blocked like unpublished work, but the hand-off says no recovery push
    was attempted and the retained worktree is where the work is."""
    job = _implement(impl)
    headline = (
        "publication_check_failed: branch='feat/issue-7'; "
        "worktree='/w/app--feat-issue-7'; remote_branch=query_failed"
    )
    outcome = {
        "run": run(False, subtype="publication_check_failed", headline=headline),
        "branch": "feat/issue-7",
        "worktree_path": "/w/app--feat-issue-7",
    }
    assert impl.report(job, outcome, "fail").json()["job_state"] == "needs_human"
    body = api.fake.comments[("acme/app", 7)][-1]["body"]
    assert "Implement recovery required for `feat/issue-7`" in body
    assert f"Failure: {headline}" in body
    assert "No recovery push was attempted." in body
    assert "recovery branch" not in body
    assert {"name": "needs-human"} in api.fake.issues[("acme/app", 7)]["labels"]
    assert api.fake.card("acme", 1, "acme/app", 7)["status"] == "Blocked"


def test_a_stalled_shell_phase_is_a_hand_off_with_its_evidence(impl, api):
    """Core a7a5bd3 (#502): `phase_stall` joins the preserved subtypes: the
    runner saved the work, the hand-off names the stopped command and its last
    output, the card is blocked. It is not a wall-clock timeout, so no
    `implement-timeout-v1` artifact is left and the timeout cap is not charged."""
    job = _implement(impl)
    headline = (
        "Shell phase stalled after 300s — stopped `pnpm test`. Last output:\n"
        "still waiting"
    )
    outcome = {
        "run": run(
            False,
            subtype="phase_stall",
            headline=headline,
            phase_stall_seconds=300,
            phase_stall_command="pnpm test",
            phase_stall_output="still waiting",
        ),
        "branch": "feat/issue-7",
        "preserved_branch": "feat/issue-7",
    }
    assert impl.report(job, outcome, "fail").json()["job_state"] == "needs_human"
    comments = api.fake.comments[("acme/app", 7)]
    body = comments[-1]["body"]
    assert "Implement recovery required for `feat/issue-7`" in body
    assert "stopped `pnpm test`" in body and "still waiting" in body
    assert "Unverified work was pushed to recovery branch `feat/issue-7`." in body
    assert not any("implement-timeout" in c["body"] for c in comments)
    assert {"name": "needs-human"} in api.fake.issues[("acme/app", 7)]["labels"]
    assert api.fake.card("acme", 1, "acme/app", 7)["status"] == "Blocked"


def test_a_timeout_leaves_the_artifact_and_the_published_draft_hand_off(impl, api):
    api.fake.add_pull(
        "acme/app",
        30,
        sha=SHA,
        ref="feat/issue-7",
        draft=True,
        body="Closes #7\n\n<!-- autop:timeout-wip -->",
    )
    job = _implement(impl)
    outcome = {
        "run": run(
            False, subtype="timeout", elapsed_seconds=3600, pushed=True, pr="30"
        ),
        "pr": 30,
        "branch": "feat/issue-7",
        "timeout_publication": {
            "state": "published",
            "comment": "<!-- autop -->\nWall-clock timeout after 3600s.",
            "escalation": {
                "policy_id": "implement-timeout-published",
                "reason": "Wall-clock timeout publication opened PR #30.",
            },
        },
    }
    assert impl.report(job, outcome, "fail").json()["job_state"] == "needs_human"
    issue_comments = [c["body"] for c in api.fake.comments[("acme/app", 7)]]
    assert any("autop:implement-timeout-v1" in b for b in issue_comments)
    assert any("opened PR #30" in b for b in issue_comments)
    assert (
        "Wall-clock timeout after 3600s."
        in api.fake.comments[("acme/app", 30)][0]["body"]
    )
    assert api.fake.card("acme", 1, "acme/app", 7)["status"] == "Blocked"


def test_orphan_residue_files_one_human_task_per_project(impl, api):
    fake = api.fake
    fake.issues[("acme/app", 8)] = {"number": 8, "body": "y", "state": "open"}
    fake.add_card("acme", 1, "acme/app", 8, status="In Progress")
    first = _implement(impl)
    refusal = {
        "note": "feat/issue-7 holds closed pr residue",
        "orphan": "closed_pr",
        "needs_human": True,
        "branch": "feat/issue-7",
    }
    assert impl.report(first, refusal, "fail").json()["job_state"] == "needs_human"
    second = impl.job("implement", issue=8)
    impl.report(second, refusal | {"branch": "feat/issue-8"}, "fail")
    tasks = list(impl.writes("create_issue"))
    assert len(tasks) == 1  # one task per project, found again by its pointer
    task = tasks[0]
    assert task["body"]["labels"] == ["human-task"]
    assert "recover orphan implement branches for p" in task["body"]["title"]
    deps = fake.dependencies
    assert deps[("acme/app", 7)] and deps[("acme/app", 8)]
    assert any("depends on #" in c["body"] for c in fake.comments[("acme/app", 8)])
    assert fake.card("acme", 1, "acme/app", 7)["status"] == "Blocked"
    # No needs-human label on the worked issue: the task is the brake.
    assert {"name": "needs-human"} not in fake.issues[("acme/app", 7)].get("labels", [])


def test_a_diverged_kept_branch_is_handed_off_not_retried(impl, api):
    """C24: a proven local/remote split is a fact no retry changes; it takes
    the orphan hand-off instead of failing into a fresh job every sweep."""
    refusal = {
        "note": "local feat/issue-7 diverges from origin",
        "orphan": "diverged",
        "needs_human": True,
        "branch": "feat/issue-7",
    }
    job = _implement(impl)
    assert impl.report(job, refusal, "fail").json()["job_state"] == "needs_human"
    assert len(list(impl.writes("create_issue"))) == 1
    assert api.fake.card("acme", 1, "acme/app", 7)["status"] == "Blocked"


def test_an_unknown_orphan_state_is_bounded_by_the_unavailable_cap(impl, api):
    """C24: an unreadable branch state was plain `failed` with no bound."""
    from atc.flows.outcomes_implement import IMPLEMENT_UNAVAILABLE_MAX_SKIPS

    refusal = {"note": "orphan branch state unavailable", "orphan": "unknown"}
    states = [
        impl.report(_implement(impl), refusal, "fail").json()["job_state"]
        for _ in range(IMPLEMENT_UNAVAILABLE_MAX_SKIPS)
    ]
    assert "needs_human" not in states[:-1]
    assert states[-1] == "needs_human"
    assert impl.counter("impl:acme/app#7:reuse-unavailable") == 0
    body = api.fake.comments[("acme/app", 7)][-1]["body"]
    assert "unavailable" in body


@pytest.mark.parametrize(
    "cause",
    [
        "issue body unreadable",
        "epic integration base is missing or invalid",
        "declared input does not match its sha256: inputs/audit.md",
    ],
)
def test_a_spec_refusal_reports_the_cause_and_blocks_the_card(impl, api, cause):
    job = _implement(impl)
    outcome = {"run": run(False, subtype="spec_unresolvable", result=cause)}
    assert impl.report(job, outcome, "fail").json()["job_state"] == "needs_human"
    body = api.fake.comments[("acme/app", 7)][-1]["body"]
    assert cause in body
    assert "remove `needs-human`" in body and "return the card to Todo" in body
    assert {"name": "needs-human"} in api.fake.issues[("acme/app", 7)]["labels"]
    assert api.fake.card("acme", 1, "acme/app", 7)["status"] == "Blocked"
    assert cause in impl.state(job["job_id"])["note"]


def test_a_spec_refusal_keeps_its_cause_when_the_hold_recheck_fails(
    impl, api, monkeypatch
):
    """web#1353: a refusal before any agent is not re-verified as a hold. An
    unreadable plane re-check rewrote it as an unverified hold whose cause was
    the generic headline, hiding the spec reason."""
    from atc.flows import implementation_hold

    calls = []

    def unreadable(*args, **kwargs):
        calls.append(args)
        return implementation_hold.UNKNOWN

    monkeypatch.setattr(implementation_hold, "check", unreadable)
    job = _implement(impl)
    cause = "spec ref unresolvable: the Spec: line names a repository that is not"
    outcome = {
        "run": run(
            False,
            subtype="spec_unresolvable",
            result=cause,
            headline="The agent reported spec_unresolvable.",
        )
    }
    assert impl.report(job, outcome, "fail").json()["job_state"] == "needs_human"
    assert calls == []
    kinds = [a["kind"] for a in impl.actions(job["job_id"])]
    (escalation,) = [a for a in impl.actions(job["job_id"]) if a["kind"] == "escalate"]
    assert escalation["payload"]["policy_id"] == "spec-ref-unresolvable"
    assert kinds.count("escalate") == 1
    body = api.fake.comments[("acme/app", 7)][-1]["body"]
    assert cause in body
    assert "could not verify the holds" not in body
    assert api.fake.card("acme", 1, "acme/app", 7)["status"] == "Blocked"


def test_invalid_declared_input_reaches_the_spec_handoff(impl, api):
    """web#159: readable spec, invalid manifest; retain the plane's cause."""
    import json

    api.fake.issues[("acme/app", 7)]["body"] = (
        f"Spec: acme/control@{SHA}:specs/052-x/spec.md#user-story-1"
    )
    api.fake.files[("acme/control", SHA, "specs/052-x/spec.md")] = (
        "### User Story 1\nImplement the console.\n"
    )
    api.fake.files[("acme/control", SHA, "specs/052-x/inputs.json")] = json.dumps(
        {"version": 1, "files": [{"path": "research.md", "sha256": "a" * 64}]}
    )
    job = _implement(impl)
    cause = "declared input path is not under inputs/ or contracts/: research.md"
    outcome = {"run": run(False, subtype="spec_unresolvable", result="spec refused")}
    assert impl.report(job, outcome, "fail").json()["job_state"] == "needs_human"
    body = api.fake.comments[("acme/app", 7)][-1]["body"]
    assert cause in body and "update the issue's `Spec:` pin" in body
    assert "could not fetch" not in body
    assert api.fake.card("acme", 1, "acme/app", 7)["status"] == "Blocked"


# ── bounded setup failures and crashes (core 26704e1, #396) ─────────────────

WORKTREE_MISSING = {
    "note": "worktree for feat/issue-7 unavailable at /w/app--feat-issue-7: "
    "RuntimeError: fatal: invalid reference",
    "setup": "worktree_missing",
    "branch": "feat/issue-7",
}


def test_a_worktree_setup_failure_is_capped_into_one_hand_off(impl, api):
    states = []
    for attempt in (1, 2, 3):
        job = _implement(impl)
        states.append(impl.report(job, WORKTREE_MISSING, "fail").json()["job_state"])
        expected = 0 if attempt == 3 else attempt
        assert impl.counter("impl:acme/app#7:worktree-missing") == expected
    assert states == ["failed", "failed", "needs_human"]
    body = api.fake.comments[("acme/app", 7)][-1]["body"]
    assert "3 consecutive missing-worktree setup failures for `feat/issue-7`" in body
    assert "fatal: invalid reference" in body
    assert {"name": "needs-human"} in api.fake.issues[("acme/app", 7)]["labels"]
    assert len(api.fake.comments[("acme/app", 7)]) == 1  # one hand-off only


def test_a_clean_worktree_handout_resets_the_setup_failure_sequence(impl, api):
    impl.report(_implement(impl), WORKTREE_MISSING, "fail")
    assert impl.counter("impl:acme/app#7:worktree-missing") == 1
    # A run with an agent outcome means the worktree was handed out.
    impl.report(_implement(impl), {"run": run(False, result="red")}, "fail")
    assert impl.counter("impl:acme/app#7:worktree-missing") == 0
    impl.report(_implement(impl), WORKTREE_MISSING, "fail")
    # So does a reuse decline: it is decided on a handed-out worktree.
    decline = {"note": "declined", "decline": "behind base", "transient": True}
    impl.report(_implement(impl), decline, "fail")
    assert impl.counter("impl:acme/app#7:worktree-missing") == 0


def test_an_unreadable_issue_is_not_a_worktree_handout(impl, api):
    impl.report(_implement(impl), WORKTREE_MISSING, "fail")
    impl.report(_implement(impl), {"run": run(False, subtype="spec_unresolvable")})
    assert impl.counter("impl:acme/app#7:worktree-missing") == 1


def test_a_crashed_job_is_counted_and_handed_off_at_the_fix_cap(ci, api):
    crash = {"error": "KeyError"}
    first = ci.report(ci.job("ci_fix", pr=12), crash, "fail").json()["job_state"]
    assert first == "failed"
    assert ci.counter("ci_fix:acme/app#12:unhandled") == 1
    second = ci.report(ci.job("ci_fix", pr=12), crash, "fail").json()["job_state"]
    assert second == "needs_human"
    assert ci.counter("ci_fix:acme/app#12:unhandled") == 0
    body = api.fake.comments[("acme/app", 12)][-1]["body"]
    assert "2 consecutive unhandled job errors" in body and "KeyError" in body
    assert {"name": "needs-human"} in api.fake.pulls[("acme/app", 12)]["labels"]


def test_a_crashed_job_hands_off_at_the_configured_fix_cap(ci, api):
    config = {
        "agents": {"flows": {"pr_review": {"runtime": "claude"}}},
        "limits": {"fix_attempts": 1},
    }
    response = ci.who.patch(
        ci.who.ws(f"/projects/{ci.project}"), json={"config": config}
    )
    assert response.status_code == 200, response.text

    crash = {"error": "KeyError"}
    state = ci.report(ci.job("ci_fix", pr=12), crash, "fail").json()["job_state"]
    assert state == "needs_human"
    assert ci.counter("ci_fix:acme/app#12:unhandled") == 0
    body = api.fake.comments[("acme/app", 12)][-1]["body"]
    assert "1 consecutive unhandled job errors" in body


def test_only_the_workers_bare_crash_report_is_a_crash():
    from atc.flows.outcomes import _crashed

    assert _crashed("failed", {"error": "KeyError"})
    # A review kind's crash still carries the plane's own `posted` block.
    assert _crashed("failed", {"error": "KeyError", "posted": {"state": "none"}})
    assert not _crashed("succeeded", {"error": "KeyError"})
    assert not _crashed("failed", {"error": "x", "note": "handled refusal"})
    assert not _crashed("failed", {"run": run(False)})


def test_a_crash_sequence_is_cleared_by_any_handled_report(ci, api):
    ci.report(ci.job("ci_fix", pr=12), {"error": "KeyError"}, "fail")
    handled = {"run": run(False, result="still red"), "sha": SHA, "progress": False}
    ci.report(ci.job("ci_fix", pr=12), handled, "fail")
    assert ci.counter("ci_fix:acme/app#12:unhandled") == 0
    assert "needs-human" not in str(api.fake.pulls[("acme/app", 12)]["labels"])


# ── the outbox itself ────────────────────────────────────────────────────────


def test_an_interrupted_escalation_is_reconciled_not_reposted(mention, api):
    job = _mention_job(mention)
    api.fake.fail_writes = 1  # the explanation lands; its answer is lost
    outcome = {
        "run": run(False, subtype="agent_fast_exit"),
        "sha": SHA,
        "needs_human": True,
        "escalation": {"policy_id": "review-response-agent-fast-exit", "reason": "x!"},
    }
    mention.report(job, outcome, "fail")
    api.db.execute("UPDATE plane_actions SET not_before = CURRENT_TIMESTAMP")
    mention.run_actions()
    explanations = [
        c
        for c in api.fake.comments[("acme/app", 12)]
        if c["body"].endswith("x!") or "x!" in c["body"]
    ]
    assert len(explanations) == 1
    assert {"name": "needs-human"} in api.fake.pulls[("acme/app", 12)]["labels"]


def test_a_failed_step_skips_the_rest_of_its_group(api):
    fake = api.fake
    fake.issues[("acme/app", 7)] = {"number": 7, "body": "x", "state": "open"}
    world = World(api)
    job = _implement(world)
    # PR 99 does not exist: the label write 404s, so ready must not run.
    world.report(job, {"run": run(True, pr="99"), "pr": 99, "head_sha": SHA})
    kinds = {a["kind"]: a["state"] for a in world.actions(job["job_id"])}
    assert kinds["label"] == "failed" and kinds["ready"] == "skipped"


def test_no_action_runs_for_an_organisation_the_tenant_no_longer_owns(ci, api):
    job = ci.job("ci_fix", pr=12)
    api.fake.set_role("acme", "alice", "member")
    ci.who.post(ci.who.ws("/orgs/880/verify"))
    before = len(api.fake.statuses.get(("acme/app", SHA), []))
    ci.report(job, {"run": run(True), "sha": SHA, "progress": True})
    assert len(api.fake.statuses.get(("acme/app", SHA), [])) == before
    states = {a["state"] for a in ci.actions(job["job_id"]) if a["kind"] == "status"}
    assert "skipped" in states


def test_a_stale_report_plans_nothing(ci, api):
    job = ci.job("ci_fix", pr=12)
    stale = dict(job, epoch=job["epoch"] + 1)
    r = ci.report(stale, {"run": run(True)})
    assert r.status_code == 409
    assert all(a["kind"] == "status" for a in ci.actions(job["job_id"]))  # claim only


# ── retro (D41) ──────────────────────────────────────────────────────────────


def test_retro_proposals_are_filed_into_the_control_repo_once(api):
    world = World(api, runtimes=("claude",))
    world.create("retro")
    job = world.runner.claim().json()["job"]
    proposal = {
        "title": "Tighten the CI gate",
        "body": "Problem, evidence, change.",
        "repo": "acme/control",
        "fingerprint": "fp1",
    }
    stray = proposal | {"repo": "autop-dev/atc", "fingerprint": "fp2"}
    outcome = {"run": run(True), "proposals": [proposal, stray]}
    assert world.report(job, outcome).json()["job_state"] == "succeeded"
    created = world.writes("create_issue")
    assert len(created) == 1 and created[0]["repo"] == "acme/control"
    assert created[0]["body"]["labels"] == ["retro-proposal", "autop"]
    assert "<!-- retro-fp: fp1 -->" in created[0]["body"]["body"]
    assert set(api.fake.labels["acme/control"]) == {"autop", "retro-proposal"}
    assert created[0]["app"] == "atc"


# ── epic_finalize ────────────────────────────────────────────────────────────


def test_a_native_only_blocker_defers_the_finalize_builder(api):
    fake = api.fake
    fake.issues[("acme/app", 40)] = {
        "number": 40,
        "body": "Integration branch: `epic/x`",
        "state": "open",
        "labels": [],
    }
    fake.issues[("acme/app", 41)] = {
        "number": 41,
        "body": "bug",
        "state": "open",
        "labels": [],
    }
    fake.dependencies[("acme/app", 40)] = [
        {
            "number": 41,
            "repository_url": "https://api.github.com/repos/acme/app",
        }
    ]
    fake.branches.add(("acme/app", "epic/x"))
    world = World(api)

    response = world.who.post(
        world.who.ws(f"/projects/{world.project}/jobs"),
        json={"kind": "epic_finalize", "repo_id": APP["id"], "issue": 40},
    )
    assert response.status_code == 422
    assert "finalize deferred — open blockers: acme/app#41" in response.text


def test_a_native_blocker_without_repository_identity_defers(api):
    """A same-number closed local issue must not stand in for a cross-repo
    native blocker whose repository identity GitHub omitted."""
    fake = api.fake
    fake.issues[("acme/app", 40)] = {
        "number": 40,
        "body": "Integration branch: `epic/x`",
        "state": "open",
        "labels": [],
    }
    fake.issues[("acme/app", 41)] = {
        "number": 41,
        "body": "unrelated local issue",
        "state": "closed",
        "labels": [],
    }
    fake.dependencies[("acme/app", 40)] = [{"number": 41}]
    fake.branches.add(("acme/app", "epic/x"))
    world = World(api)

    response = world.who.post(
        world.who.ws(f"/projects/{world.project}/jobs"),
        json={"kind": "epic_finalize", "repo_id": APP["id"], "issue": 40},
    )
    assert response.status_code == 422
    assert "blockers unreadable — finalize deferred" in response.text


def test_an_unreadable_native_blocker_list_defers(api, monkeypatch):
    fake = api.fake
    fake.issues[("acme/app", 40)] = {
        "number": 40,
        "body": "Integration branch: `epic/x`",
        "state": "open",
        "labels": [],
    }
    fake.branches.add(("acme/app", "epic/x"))
    real = fake._dependencies

    def unreadable(bearer, path, method, request):
        if method == "GET":
            return httpx.Response(503, json={"message": "unavailable"})
        return real(bearer, path, method, request)

    monkeypatch.setattr(fake, "_dependencies", unreadable)
    world = World(api)
    response = world.who.post(
        world.who.ws(f"/projects/{world.project}/jobs"),
        json={"kind": "epic_finalize", "repo_id": APP["id"], "issue": 40},
    )
    assert response.status_code == 422
    assert "blockers unreadable — finalize deferred" in response.text


def test_a_finalized_epic_pr_is_published_and_the_card_moves(api):
    fake = api.fake
    fake.issues[("acme/app", 40)] = {
        "number": 40,
        "body": "Integration branch: `epic/x`",
        "state": "open",
        "labels": [],
    }
    fake.branches.add(("acme/app", "epic/x"))
    fake.add_card("acme", 1, "acme/app", 40, status="Todo")
    fake.add_pull("acme/app", 41, sha=SHA, ref="epic/x", draft=True, labels=())
    world = World(api)
    job = world.job("epic_finalize", issue=40)
    assert world.counter("epicfinal:acme/app#40") == 1
    world.report(job, {"run": run(True), "pr": 41, "issue": 40})
    assert fake.pulls[("acme/app", 41)]["draft"] is False
    assert fake.pulls[("acme/app", 41)]["closes"] == [40]  # spec 007
    assert fake.card("acme", 1, "acme/app", 40)["status"] == "Ready for Review"
    # `Closes #40` links it natively: no separate board item for the PR.
    assert "board_item" not in {a["kind"] for a in world.actions(job["job_id"])}
    assert world.counter("epicfinal:acme/app#40") == 0
    assert APP["id"]  # the project's repo


def test_the_finalize_cap_quotes_the_last_attempts_own_account(api):
    """admin#93: the cap said only "2 attempts without a green finalizing
    PR"; the 120-character job note had dropped the agent's reason."""
    fake = api.fake
    fake.issues[("acme/app", 40)] = {
        "number": 40,
        "body": "Integration branch: `epic/x`",
        "state": "open",
        "labels": [],
    }
    fake.branches.add(("acme/app", "epic/x"))
    world = World(api)
    reason = (
        "No PR could be found for the successful run in acme/app — the agent "
        "said: db-types-sync cannot read acme/web: Repository not found. "
    ) + "x" * 200
    for _ in range(2):
        job = world.job("epic_finalize", issue=40)
        failed = run(False, subtype="publication_failed")
        failed["result"] = reason
        world.report(job, {"run": failed, "issue": 40}, "fail")
    stopped = world.create("epic_finalize", issue=40)
    assert stopped["note"] == "max epic-finalize attempts"
    body = fake.comments[("acme/app", 40)][-1]["body"]
    assert "Epic-finalize retry cap: Autop reached 2 attempts" in body
    assert "The last attempt ended with:" in body
    assert "Repository not found" in body and "x" * 200 in body


def test_no_token_reaches_the_outbox_its_errors_or_the_console(mention, api, caplog):
    import json
    import logging

    from tests import harness

    caplog.set_level(logging.DEBUG)
    job = _mention_job(mention)
    api.fake.fail_writes = 1
    mention.report(
        job,
        {
            "run": run(False, subtype="agent_fast_exit"),
            "sha": SHA,
            "needs_human": True,
            "escalation": {
                "policy_id": "review-response-agent-fast-exit",
                "reason": "r",
            },
        },
        "fail",
    )
    api.db.execute("UPDATE plane_actions SET not_before = CURRENT_TIMESTAMP")
    mention.run_actions()
    with api.db.transaction() as conn:
        dump = json.dumps(
            [
                [dict(r) for r in conn.execute(f"SELECT * FROM {table}").fetchall()]
                for table in ("plane_actions", "escalations", "jobs", "retry_state")
            ],
            default=str,
        )
    detail = mention.who.get(mention.who.ws(f"/jobs/{job['job_id']}")).text
    haystack = dump + detail + "\n".join(r.getMessage() for r in caplog.records)
    secrets = [*api.fake.inst_tokens, *harness.CANARIES.values()]
    assert api.fake.inst_tokens
    assert [s for s in secrets if s in haystack] == []


def test_a_worktree_that_stays_busy_is_handed_to_a_human(ci, api):
    busy = {"reason": "worktree /w/app is in use by another job"}
    for _ in range(3):
        job = ci.job("ci_fix", pr=12)
        state = ci.report(job, busy, "abandon").json()["job_state"]
    assert state == "needs_human"
    body = api.fake.comments[("acme/app", 12)][-1]["body"]
    assert "transient worktree contention" in body


def test_a_malformed_action_fails_instead_of_looping(ci, api):
    from atc.store import actions as outbox

    with api.db.transaction() as conn:
        outbox.plan(
            conn,
            ci.workspace_id,
            ci.project,
            "broken",
            [
                outbox.Planned(
                    kind="label", dedup="broken-1", repo_id=8801, number=12, payload={}
                )
            ],
        )
    ci.run_actions()
    (row,) = [a for a in ci.actions() if a["dedup_key"] == "broken-1"]
    assert row["state"] == "failed" and "KeyError" in row["last_error"]


def test_a_stale_claim_never_overwrites_a_newer_outcome(ci, api):
    from atc.store import actions as outbox

    with api.db.transaction() as conn:
        outbox.plan(
            conn,
            ci.workspace_id,
            ci.project,
            "g",
            [
                outbox.Planned(
                    kind="label",
                    dedup="g-1",
                    repo_id=8801,
                    number=12,
                    payload={"labels": ["x"]},
                )
            ],
        )
    (first,) = outbox.claim_due(api.db)
    api.db.execute("UPDATE plane_actions SET not_before = CURRENT_TIMESTAMP")
    (second,) = outbox.claim_due(api.db)
    outbox.finish(api.db, second, "done")
    outbox.finish(api.db, first, "failed", error="late")
    (row,) = [a for a in ci.actions() if a["dedup_key"] == "g-1"]
    assert (row["state"], row["last_error"]) == ("done", None)


def test_a_paused_project_starts_no_merge(api):
    api.fake.add_pull("acme/app", 12, sha=SHA)
    world = World(
        api,
        {
            "agents": {"flows": {"pr_review": {"runtime": "claude"}}},
            "automerge": {"target": [{"base": "main"}]},
        },
    )
    world.who.patch(
        world.who.ws(f"/projects/{world.project}"), json={"status": "paused"}
    )
    from atc.store import actions as outbox

    with api.db.transaction() as conn:
        outbox.plan(
            conn,
            world.workspace_id,
            world.project,
            "m",
            [
                outbox.Planned(
                    kind="merge_consider", dedup="m-1", repo_id=8801, number=12
                )
            ],
        )
    world.run_actions()
    (row,) = [a for a in world.actions() if a["dedup_key"] == "m-1"]
    assert (row["state"], row["last_error"]) == ("skipped", "the project is paused")
    assert not [w for w in api.fake.writes if w["what"] == "merge"]


# ── spec 011: human review request explanations ──────────────────────────────

OBLIGED = {"obligatory_reviewers": {"acme/app": ["@bob"]}}
REVIEW_ON = {"agents": {"flows": {"pr_review": {"runtime": "claude"}}}}


def _verdict(pr: int = 21) -> dict:
    block = {"repo": "acme/app", "pr": pr, "head_sha": SHA, "verdict": "APPROVE"}
    return {"verdict": block | {"findings": "", "range_start": None, "oversized": []}}


def _explanations(api, number: int = 21) -> list[dict]:
    from atc.github import issues

    return [
        c
        for c in api.fake.comments.get(("acme/app", number), [])
        if c["user"]["login"] == "autop-atc[bot]" and issues.REQUEST_PREFIX in c["body"]
    ]


@pytest.mark.parametrize("final_review", [True, False])
def test_obligatory_review_request_explains_current_head_policy(api, final_review):
    fake = api.fake
    if final_review:
        fake.add_pull("acme/app", 21, sha=SHA)
        world = World(api, {**REVIEW_ON, **OBLIGED})
        job = world.job("pr_review", pr=21)
        assert world.report(job, _verdict()).json()["job_state"] == "succeeded"
    else:
        # No final automated review: the humans are requested at ready.
        fake.issues[("acme/app", 7)] = {"number": 7, "body": "x", "state": "open"}
        fake.add_card("acme", 1, "acme/app", 7, status="In Progress")
        fake.add_pull(
            "acme/app", 21, sha=SHA, ref="feat/issue-7", draft=True, labels=()
        )
        world = World(api, OBLIGED)
        job = world.job("implement", issue=7)
        outcome = {"run": run(True, pr="21"), "pr": 21, "head_sha": SHA, "branch": "x"}
        assert world.report(job, outcome).json()["job_state"] == "succeeded"
    (comment,) = _explanations(api)
    body = comment["body"]
    assert "requires approval of the current head" in body
    assert f"`{SHA[:12]}`" in body and "`@bob`" in body
    assert "approve or request changes" in body
    # Automated approval only when the action verified it; CI never claimed.
    assert ("Autop Reviewer approved head" in body) is final_review
    assert "CI" not in body and "passed" not in body
    order = [w["what"] for w in world.writes() if w["number"] == 21]
    assert order.index("comments") < order.index("requested_reviewers")
    (row,) = [a for a in world.actions(job["job_id"]) if a["kind"] == "reviewers"]
    assert row["result"]["requested"] == ["@bob"]


@pytest.mark.parametrize("draft", [False, True])
def test_escalation_reuses_explanation_for_human_review(api, draft):
    from atc.github import issues

    api.fake.add_pull("acme/app", 12, sha=SHA, ref="feat/issue-3", draft=draft)
    rule = {"base": "main", "human_reviewer": "@bob"}
    world = World(api, {**REVIEW_ON, "automerge": {"target": [rule]}})
    busy = {"reason": "worktree /w/app is in use by another job"}
    for _ in range(3):
        job = world.job("ci_fix", pr=12)
        state = world.report(job, busy, "abandon").json()["job_state"]
    assert state == "needs_human"
    mine = [
        c
        for c in api.fake.comments[("acme/app", 12)]
        if c["user"]["login"] == "autop-atc[bot]"
    ]
    (comment,) = [c for c in mine if "transient worktree contention" in c["body"]]
    body = comment["body"]
    assert body.startswith("<!-- autop -->\n")  # the escalation stays as it was
    assert {"name": "needs-human"} in api.fake.pulls[("acme/app", 12)]["labels"]
    (row,) = [a for a in world.actions() if a["kind"] == "escalate"]
    if draft:
        assert issues.REQUEST_PREFIX not in body
        assert world.writes("requested_reviewers") == []
        assert "deferred" in row["result"]["note"]
        # Once ready, merge policy's needs-human handoff names the open
        # escalation and joins its comment rather than adding another.
        from types import SimpleNamespace

        from atc.flows import targetmerge

        svc = api.app.state.services
        api.fake.pulls[("acme/app", 12)]["draft"] = False
        action = SimpleNamespace(
            workspace_id=world.workspace_id, project_id=world.project
        )
        targetmerge._request_designated_human(
            SimpleNamespace(
                svc=svc,
                token=svc.apps["atc"].installation_token(8810).token,
                action=action,
                bot="autop-atc[bot]",
            ),
            "acme/app",
            {"number": 12, "files": [], "labels": [{"name": "needs-human"}]},
            {"target": [rule]},
            rule,
        )
        body = comment["body"]  # edited in place
    # One explanation for the handoff: the escalation comment, enriched.
    assert _explanations(api, 12) == [comment]
    assert "<!-- autop-action" in body  # its reconciliation marker survives
    assert body.index("busy") < body.index(issues.REQUEST_PREFIX)
    assert "policy `transient-worktree-contention`" in body
    assert "the reason is stated above" in body and "`@bob`" in body
    order = [w["what"] for w in world.writes() if w["number"] == 12]
    assert (
        order.index("comments")
        < order.index("labels")
        < order.index("edit_comment")
        < order.index("requested_reviewers")
    )
    assert row["result"]["note"] == (
        "escalated; reviewer request deferred until PR is ready"
        if draft
        else "escalated"
    )


@pytest.mark.parametrize("gate", ["epic-base", "moved-head", "lost-approval"])
def test_review_explanation_preserves_obligatory_gates(api, monkeypatch, gate):
    from atc import actions

    fake = api.fake
    fake.add_pull("acme/app", 21, sha=SHA)
    world = World(api, {**REVIEW_ON, **OBLIGED})
    job = world.job("pr_review", pr=21)
    with monkeypatch.context() as patch:
        patch.setattr(actions, "run_due", lambda *a, **k: 0)
        assert world.report(job, _verdict()).json()["job_state"] == "succeeded"
    (review,) = fake.reviews[("acme/app", 21)]
    assert review["state"] == "APPROVED"  # the verdict itself is unchanged
    pull = fake.pulls[("acme/app", 21)]
    if gate == "epic-base":
        pull["base"]["ref"] = "epic/x"
    elif gate == "moved-head":
        pull["head"]["sha"] = MOVED
    else:
        fake.reviews[("acme/app", 21)].clear()
    world.run_actions()
    (row,) = [a for a in world.actions(job["job_id"]) if a["kind"] == "reviewers"]
    assert row["state"] == ("done" if gate == "epic-base" else "skipped")
    assert _explanations(api) == [] and world.writes("requested_reviewers") == []


@pytest.mark.parametrize("guard", ["ownership", "repository", "workspace"])
def test_review_explanation_respects_guarded_refusals(api, guard):
    from atc.store import actions as outbox

    api.fake.add_pull("acme/app", 21, sha=SHA)
    world = World(api, {**REVIEW_ON, **OBLIGED})
    workspace = world.workspace_id
    if guard == "ownership":
        api.fake.set_role("acme", "alice", "member")
        world.who.post(world.who.ws("/orgs/880/verify"))
    elif guard == "repository":
        api.db.execute("DELETE FROM project_repos WHERE repo_id = %s", (APP["id"],))
    else:
        api.fake.add_user("mallory", 66)
        workspace = api.sign_in("mallory").workspace_id
    escalation = {"entity": "pr", "policy_id": "p", "reason": "r", "reviewer": "bob"}
    handoff = [
        outbox.Planned(
            kind="reviewers",
            dedup="h-reviewers",
            repo_id=APP["id"],
            number=21,
            payload={"reviewers": ["bob"], "skip_epic_base": True},
        ),
        outbox.Planned(
            kind="escalate",
            dedup="h-escalate",
            repo_id=APP["id"],
            number=21,
            payload=escalation,
        ),
    ]
    if guard == "workspace":
        # Another tenant's workspace cannot even plan against this project.
        with (
            pytest.raises(psycopg.errors.ForeignKeyViolation),
            api.db.transaction() as conn,
        ):
            outbox.plan(conn, workspace, world.project, "handoff", handoff)
        world.run_actions()
        assert api.fake.comments.get(("acme/app", 21), []) == []
        assert world.writes("requested_reviewers") == []
        return
    with api.db.transaction() as conn:
        outbox.plan(conn, workspace, world.project, "handoff", handoff)
    world.run_actions()
    rows = [a for a in world.actions() if a["dedup_key"].startswith("h-")]
    assert len(rows) == 2 and {r["state"] for r in rows} == {"skipped"}
    assert api.fake.comments.get(("acme/app", 21), []) == []
    assert world.writes("requested_reviewers") == []
