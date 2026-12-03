"""Credential causes in a terminal report, and their incidents.

Ported from example-org/autopilot-core tests/test_credential_incidents.py (f597b8d
#469 on 0471f06 #432: retryable and uncharged, no per-issue hand-off, one
deduplicated incident cleared by the next success) and test_run_outcome.py /
test_dispatcher.py (fb0ed26 #439: `publication_check_auth_failed` blocks the
card without a per-issue needs-human, one incident per org). Autop
adaptation under test: incidents are `escalations` rows keyed by
(workspace, project, org), with an audit event, cleared when the plane
issues the project a token; the sweep does not dispatch an implement into a
repository the Coder App does not cover.
"""

from __future__ import annotations

import pytest

from atc.api import runner_v1
from atc.store import WorkspaceStore, incidents
from tests.conftest import requires_db
from tests.world import SHA, World, run

pytestmark = requires_db

REFUSED = {
    "note": "credential_invalid: Autop refused the job credential — the project "
    "is paused; no publishing tokens",
    "credential": {
        "state": "credential_invalid",
        "detail": "Autop refused the job credential — the project is paused",
    },
}


@pytest.fixture(autouse=True)
def fast_poll(monkeypatch):
    monkeypatch.setattr(runner_v1, "CLAIM_POLL_SECONDS", 0.05)


def _incidents(api, cause=None):
    with api.db.transaction() as conn:
        rows = conn.execute(
            "SELECT scope, reason, status, evidence, project_id FROM escalations "
            "WHERE reason = ANY(%s) ORDER BY created_at",
            ([cause] if cause else sorted(incidents.CAUSES),),
        ).fetchall()
    return [dict(r) for r in rows]


def _audits(api, action):
    with api.db.transaction() as conn:
        return conn.execute(
            "SELECT detail FROM audit_log WHERE action = %s", (action,)
        ).fetchall()


@pytest.fixture
def impl(api):
    fake = api.fake
    for n in (7, 8):
        fake.issues[("acme/app", n)] = {
            "number": n,
            "body": "Do the thing",
            "state": "open",
            "labels": [{"name": "P1"}, {"name": "autop"}],
        }
        fake.add_card("acme", 1, "acme/app", n, status="In Progress")
    return World(api)


# ── credential_invalid (0471f06, f597b8d) ────────────────────────────────────


def test_a_refused_credential_is_uncharged_with_no_hand_off_or_card_move(impl, api):
    job = impl.job("implement", issue=7)
    r = impl.report(job, REFUSED, "fail", effect_free=True)
    assert r.json()["job_state"] == "failed"
    note = impl.state(job["job_id"])["note"]
    assert note.startswith("credential_invalid — Autop refused the job credential")
    kinds = {a["kind"] for a in impl.actions(job["job_id"])}
    assert not kinds & {"escalate", "card", "comment", "label"}
    assert api.fake.card("acme", 1, "acme/app", 7)["status"] == "In Progress"
    assert "labels" not in api.fake.issues[("acme/app", 7)] or not any(
        x["name"] == "needs-human" for x in api.fake.issues[("acme/app", 7)]["labels"]
    )
    # Nothing charged: no worktree, unhandled or unchanged counter moved.
    with api.db.transaction() as conn:
        counters = conn.execute("SELECT state_key FROM retry_state").fetchall()
    assert counters == []
    (incident,) = _incidents(api)
    assert incident["reason"] == "credential-invalid"
    assert incident["scope"] == f"project:{impl.project}/org:acme"
    assert incident["status"] == "open" and incident["evidence"]["count"] == 1
    assert "the project is paused" in incident["evidence"]["reason"]
    assert str(incident["project_id"]) == impl.project


def test_one_incident_per_org_counts_repeats_and_the_next_token_clears_it(impl, api):
    first = impl.job("implement", issue=7)
    impl.report(first, REFUSED, "fail", effect_free=True)
    second = impl.job("implement", issue=8)
    impl.report(second, REFUSED, "fail", effect_free=True)
    (incident,) = _incidents(api)
    assert incident["evidence"]["count"] == 2
    assert len(_audits(api, "credential_incident_opened")) == 1
    # The console already lists it (the escalations view).
    listed = impl.who.get(impl.who.ws("/escalations")).json()
    assert [e["policy_id"] for e in listed] == ["credential-invalid"]
    assert "the project is paused" in listed[0]["reason"]
    # A token issued for the project is the credential working again.
    third = impl.job("implement", issue=7)
    assert impl.runner.lease(third, "token").status_code == 200
    (incident,) = _incidents(api)
    assert incident["status"] == "resolved"
    assert len(_audits(api, "credential_incident_cleared")) == 1
    # A later refusal re-opens it as a fresh incident.
    impl.report(third, REFUSED, "fail", effect_free=True)
    (incident,) = _incidents(api)
    assert incident["status"] == "open" and incident["evidence"]["count"] == 1
    assert len(_audits(api, "credential_incident_opened")) == 2


def test_a_refused_credential_refunds_the_claim_charge_of_a_fix(api):
    api.fake.add_pull("acme/app", 12, sha=SHA, ref="feat/issue-3")
    world = World(api)
    job = world.job("ci_fix", pr=12)
    assert world.counter("cifix:acme/app#12") == 1
    r = world.report(job, REFUSED, "fail", effect_free=True)
    assert r.json()["job_state"] == "failed"
    assert world.counter("cifix:acme/app#12") == 0
    final = world.statuses(SHA)[-1]
    assert (final["state"], final["description"]) == (
        "pending",
        "credential authentication failed; retrying",
    )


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


def test_a_post_run_refusal_leaves_the_review_replayable(mention, api):
    """0471f06 `address_review`: reaction removed, status pending, attempt
    refunded, and no "will not retry" comment or confused reaction."""
    job = mention.job("address_review", pr=12, comment_id=55)
    assert mention.counter("review-human:acme/app#12") == 1
    outcome = {
        "run": run(
            False,
            subtype="credential_invalid",
            result="credential_invalid: branch='feat/issue-3'",
            completion_detail="Autop refused the job credential — repo not covered",
        ),
        "sha": SHA,
        "reaction": "confused",
        "credential": {
            "state": "credential_invalid",
            "detail": "Autop refused the job credential — repo not covered",
        },
    }
    assert mention.report(job, outcome, "fail").json()["job_state"] == "failed"
    assert mention.counter("review-human:acme/app#12") == 0
    assert api.fake.reactions == []  # eyes removed, nothing added
    comments = api.fake.comments.get(("acme/app", 12), [])
    assert not any("attempt failed" in c["body"] for c in comments)
    revise = [s for s in mention.statuses() if s["context"] == "Autop / revise"]
    assert [s["state"] for s in revise] == ["pending", "pending"]
    assert revise[-1]["description"] == "credential authentication failed; retrying"
    assert _incidents(api)[0]["evidence"]["reason"].endswith("repo not covered")


def test_a_refused_pre_review_repair_posts_no_verdict_and_refunds(api):
    api.fake.add_pull("acme/app", 12, sha=SHA, draft=True, labels=())
    world = World(
        api,
        {
            "agents": {
                "flows": {
                    "pr_review": {"runtime": "claude"},
                    "pre_review": {"runtime": "claude", "model": "sonnet"},
                }
            }
        },
    )
    job = world.job("pre_review", pr=12)
    assert world.counter("pre_review:acme/app#12") == 1
    block = {
        "repo": "acme/app",
        "pr": 12,
        "head_sha": SHA,
        "reviewer": "claude/sonnet",
        "result": "credential_invalid",
        "fix": {"reason": "fix run reported credential_invalid"},
    }
    r = world.report(job, {"pre_review": block}, "fail")
    assert r.json()["job_state"] == "failed"
    assert api.fake.comments.get(("acme/app", 12), []) == []
    assert api.fake.pulls[("acme/app", 12)]["draft"] is True
    assert world.counter("pre_review:acme/app#12") == 0


# ── publication_check_auth_failed (fb0ed26) ─────────────────────────────────


AUTH_FAILED = {
    "run": run(
        False,
        subtype="publication_check_auth_failed",
        result="publication_check_auth_failed: branch='feat/issue-7'",
        headline="publication_check_auth_failed: branch='feat/issue-7'",
    ),
    "branch": "feat/issue-7",
    "worktree_path": "/w/app--feat-issue-7",
    "credential": {
        "state": "publication_check_auth_failed",
        "detail": "remote query rc=128: HTTP 403 forbidden",
    },
}


def test_an_auth_proof_failure_blocks_the_card_without_a_per_issue_hand_off(impl, api):
    job = impl.job("implement", issue=7)
    assert impl.report(job, AUTH_FAILED, "fail").json()["job_state"] == "failed"
    assert api.fake.card("acme", 1, "acme/app", 7)["status"] == "Blocked"
    kinds = [a["kind"] for a in impl.actions(job["job_id"])]
    assert "escalate" not in kinds
    assert not api.fake.comments.get(("acme/app", 7))
    second = impl.job("implement", issue=8)
    impl.report(second, AUTH_FAILED, "fail")
    (incident,) = _incidents(api)
    assert incident["reason"] == "publication-check-auth-failed"
    assert incident["evidence"]["count"] == 2
    assert "HTTP 403" in incident["evidence"]["reason"]


def test_a_proven_publication_clears_the_auth_proof_incident(impl, api):
    impl.report(impl.job("implement", issue=7), AUTH_FAILED, "fail")
    api.fake.add_pull("acme/app", 21, sha=SHA, ref="feat/issue-8", draft=True)
    job = impl.job("implement", issue=8)
    outcome = {"run": run(True, pushed=True, pr="21"), "pr": 21, "head_sha": SHA}
    impl.report(job, outcome)
    (incident,) = _incidents(api)
    assert incident["status"] == "resolved"


# ── sweep: no implement into an uncovered repository ─────────────────────────


def test_the_sweep_does_not_dispatch_into_a_repo_the_coder_app_misses(api):
    world = World(
        api,
        {
            "agents": {"flows": {"pr_review": {"runtime": "claude"}}},
            "scheduler": {"poll_minutes": 15, "max_agents": 1},
        },
    )
    fake = api.fake
    fake.issues[("acme/app", 1)] = {
        "number": 1,
        "state": "open",
        "body": "x",
        "labels": [{"name": "P1"}, {"name": "autop"}],
        "node_id": "I_1",
    }
    fake.add_card("acme", 1, "acme/app", 1, status="Todo")
    api.db.execute(
        "UPDATE app_installations SET status = 'suspended' WHERE app = 'coder'"
    )
    from atc.flows import sweep as sweeps

    project = WorkspaceStore(api.db, world.workspace_id).project(world.project)
    report = sweeps.run(api.app.state.services, project)
    with api.db.transaction() as conn:
        assert (
            conn.execute("SELECT 1 FROM jobs WHERE kind = 'implement'").fetchall() == []
        )
    assert fake.card("acme", 1, "acme/app", 1)["status"] == "Todo"
    trace = {t["ref"]: t for t in report["trace"]}
    assert trace["acme/app#1"]["decision"] == "skipped"
    assert trace["acme/app#1"]["reason"] == "coder_app_uncovered"
