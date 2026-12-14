"""Verdict revalidation and one-time posting (FR-025, 299 D5, D36).

The runner reports a verdict bound to (repo, PR, head SHA) in its terminal
report; the plane checks the live lease, re-reads the PR as Autop ATC, and
posts once as Autop Reviewer. Ported behaviour from the core's
test_pr_review_v2.py (I1-I3, restricted paths, oversized, holds) and
test_pre_review.py (marker comment, fail-open, never trap a draft), plus the
split's own guarantees: stale leases post nothing, a replayed report posts
nothing twice, an ambiguous GitHub outage reconciles by the job marker.
"""

from __future__ import annotations

import logging

import pytest

from atc import actions
from atc.api import runner_v1
from atc.flows import review_context as rc
from atc.flows import review_range, spec_defect
from tests.conftest import requires_db
from tests.harness import RunnerClient

pytestmark = requires_db

ACME = {"id": 860, "login": "acme", "type": "Organization"}
APP = {"id": 8601, "full_name": "acme/app", "private": True}
CONTROL = {"id": 8602, "full_name": "acme/control", "private": True}
SHA = "a" * 40
MOVED = "d" * 40
REVIEWER = "autop-reviewer[bot]"
REVIEW_ON = {"agents": {"flows": {"pr_review": {"runtime": "claude"}}}}
PRE_CONFIG = {
    "agents": {
        "flows": {
            "pr_review": {"runtime": "claude"},
            "pre_review": {"runtime": "claude", "model": "sonnet"},
        }
    }
}


@pytest.fixture(autouse=True)
def fast_poll(monkeypatch):
    monkeypatch.setattr(runner_v1, "CLAIM_POLL_SECONDS", 0.05)


class World:
    def __init__(self, api, config=None):
        self.api = api
        fake = api.fake
        fake.add_user("alice", 42)
        fake.set_role("acme", "alice", "admin")
        fake.add_board("acme", 1, "PVT_1")
        api.install_all(8610, ACME, [APP, CONTROL])
        self.who = api.sign_in("alice")
        body = {
            "name": "P",
            "slug": "p",
            "org_id": ACME["id"],
            "board_number": 1,
            "control_repo_id": CONTROL["id"],
            "repo_ids": [APP["id"]],
            "config": REVIEW_ON if config is None else config,
        }
        self.project = self.who.post(self.who.ws("/projects"), json=body).json()["id"]
        info = self.who.post(self.who.ws("/runners"), json={"name": "mini"}).json()
        self.runner = RunnerClient(api, info["enrollment_token"])
        # Both repos ready: no prepare_repo job is planned ahead of the work.
        ready = ["acme/app", "acme/control"]
        self.runner.register(repos_ready=ready, runtimes_ready=["claude"])

    def job(self, kind="pr_review", pr=12, **extra):
        r = self.who.post(
            self.who.ws(f"/projects/{self.project}/jobs"),
            json={"kind": kind, "repo_id": APP["id"], "pr": pr, **extra},
        )
        assert r.status_code == 201, r.text
        claimed = self.runner.claim().json()["job"]
        assert claimed["job_id"] == r.json()["id"]
        return claimed

    def complete(self, job, outcome, action="complete"):
        return self.runner.lease(job, action, outcome=outcome)

    def run_actions(self):
        return actions.run_due(self.api.app.state.services)

    def posts(self, job_id):
        with self.api.db.transaction() as conn:
            return conn.execute(
                "SELECT * FROM review_posts WHERE job_id = %s", (job_id,)
            ).fetchone()

    def attempt_outcome(self, job):
        with self.api.db.transaction() as conn:
            return conn.execute(
                "SELECT outcome FROM attempts WHERE id = %s", (job["attempt_id"],)
            ).fetchone()["outcome"]


def verdict(verdict="APPROVE", findings="", **over):
    return {
        "verdict": {
            "repo": "acme/app",
            "pr": 12,
            "head_sha": SHA,
            "verdict": verdict,
            "findings": findings,
            "range_start": None,
            "oversized": [],
            **over,
        }
    }


@pytest.fixture
def world(api):
    api.fake.add_pull("acme/app", 12, sha=SHA, files=["app.py"])
    return World(api)


def _reviews(api):
    return api.fake.reviews.get(("acme/app", 12), [])


SPEC_FINDING = "- [BLOCKING] app.py:1 — production hazard (spec: defect)"


def _reviewer_requests(api):
    return [w for w in api.fake.writes if w["what"] == "requested_reviewers"]


def test_spec_defect_verdict_posts_notice_and_requests_humans(api):
    api.fake.add_pull("acme/app", 12, sha=SHA, files=["app.py"])
    config = {**REVIEW_ON, "obligatory_reviewers": {"acme/app": ["@bob"]}}
    world = World(api, config)
    job = world.job()
    result = world.complete(job, verdict("REQUEST_CHANGES", SPEC_FINDING))
    assert result.json()["job_state"] == "succeeded"
    (review,) = _reviews(api)
    assert review["state"] == "CHANGES_REQUESTED"
    assert review["body"].startswith(f"{spec_defect.MARKER}\n{spec_defect.NOTICE}")
    (request,) = _reviewer_requests(api)
    assert request["body"] == {"reviewers": ["bob"], "team_reviewers": []}
    posted = world.attempt_outcome(job)["posted"]
    assert posted["spec_defect_hold"] is True
    assert world.posts(job["job_id"])["detail"]["spec_defect_hold"] is True


def test_ordinary_blocking_verdict_has_no_hold(world, api):
    job = world.job()
    world.complete(
        job,
        verdict("REQUEST_CHANGES", "- [BLOCKING] app.py:1 — bug (spec: FR-007)"),
    )
    (review,) = _reviews(api)
    assert spec_defect.MARKER not in review["body"]
    assert _reviewer_requests(api) == []
    assert world.attempt_outcome(job)["posted"]["spec_defect_hold"] is False


def test_mixed_findings_hold_whole_review(api):
    api.fake.add_pull("acme/app", 12, sha=SHA, files=["app.py"])
    config = {**REVIEW_ON, "obligatory_reviewers": {"acme/app": ["bob"]}}
    world = World(api, config)
    job = world.job()
    findings = SPEC_FINDING + "\n- [BLOCKING] b.py:2 — ordinary (spec: FR-007)"
    world.complete(job, verdict("REQUEST_CHANGES", findings))
    (review,) = _reviews(api)
    assert spec_defect.MARKER in review["body"]
    assert SPEC_FINDING in review["body"] and "b.py:2" in review["body"]
    assert len(_reviewer_requests(api)) == 1


def test_approve_with_citation_has_no_hold(world, api):
    job = world.job()
    world.complete(job, verdict("APPROVE", SPEC_FINDING))
    (review,) = _reviews(api)
    assert review["state"] == "APPROVED"
    assert spec_defect.MARKER not in review["body"]
    assert _reviewer_requests(api) == []


@pytest.mark.parametrize("reported", ["REQUEST_CHANGES", "APPROVE"])
def test_partial_review_holds_only_when_runner_requested_changes(api, reported):
    api.fake.add_pull("acme/app", 12, sha=SHA, files=["app.py"])
    config = {**REVIEW_ON, "obligatory_reviewers": {"acme/app": ["bob"]}}
    world = World(api, config)
    job = world.job()
    world.complete(
        job,
        verdict(reported, SPEC_FINDING, oversized=["app.py"]),
    )
    (review,) = _reviews(api)
    assert (spec_defect.MARKER in review["body"]) is (reported == "REQUEST_CHANGES")


def test_spec_defect_settled_twice_requests_once(api):
    api.fake.add_pull("acme/app", 12, sha=SHA, files=["app.py"])
    config = {**REVIEW_ON, "obligatory_reviewers": {"acme/app": ["bob"]}}
    world = World(api, config)
    job = world.job()
    first = world.complete(job, verdict("REQUEST_CHANGES", SPEC_FINDING))
    second = world.complete(job, verdict("REQUEST_CHANGES", SPEC_FINDING))
    assert first.json() == second.json()
    assert len(_reviewer_requests(api)) == 1
    assert len(_reviews(api)) == 1


@pytest.mark.parametrize("restricted", [False, True])
@pytest.mark.parametrize(
    "phase", ["explanation", "request", "before-request", "before-verdict"]
)
def test_spec_defect_interrupted_settlement_requests_once(
    api, monkeypatch, phase, restricted
):
    from atc.github.client import GitHubUnavailable

    files = ["db/migrations/0006.sql"] if restricted else ["app.py"]
    api.fake.add_pull("acme/app", 12, sha=SHA, files=files)
    config = {**REVIEW_ON, "obligatory_reviewers": {"acme/app": ["bob"]}}
    world = World(api, config)
    job = world.job()
    github = api.app.state.services.github
    real = github.request
    interrupted = False

    def interrupt(method, path, **kwargs):
        nonlocal interrupted
        suffix = {
            "explanation": "/comments",
            "before-verdict": "/reviews",
        }.get(phase, "/requested_reviewers")
        if method == "POST" and path.endswith(suffix) and not interrupted:
            interrupted = True
            if phase in {"before-request", "before-verdict"}:
                raise GitHubUnavailable(503, kwargs["what"])
            api.fake.fail_writes = 1  # GitHub applies the write, loses the response.
        return real(method, path, **kwargs)

    monkeypatch.setattr(github, "request", interrupt)
    first = world.complete(job, verdict("REQUEST_CHANGES", SPEC_FINDING))
    assert first.status_code == 502
    assert world.posts(job["job_id"])["state"] == "posting"
    assert _reviews(api) == []
    requested = phase in {"request", "before-verdict"}
    assert len(_reviewer_requests(api)) == int(requested)
    if requested:
        api.fake.timelines["acme/app", 12].append(
            {"event": "reviewed", "user": {"login": "bob"}, "commit_id": SHA}
        )

    second = world.complete(job, verdict("REQUEST_CHANGES", SPEC_FINDING))
    assert second.status_code == 200 and second.json()["job_state"] == "succeeded"
    assert len(_reviewer_requests(api)) == 1
    assert len(_reviews(api)) == 1
    assert world.posts(job["job_id"])["detail"]["spec_defect_hold"] is True

    if restricted:
        assert _reviews(api)[0]["body"].startswith(rc.POLICY_HOLD_MARKER)
        (explanation,) = _explanations(api)
        assert spec_defect.reason(1).text in explanation["body"]
        assert "even when automated review approves" in explanation["body"]


def test_spec_defect_hold_under_should_gate(api):
    api.fake.add_pull("acme/app", 12, sha=SHA, files=["app.py"])
    config = {
        **REVIEW_ON,
        "review": {"approval_gate": "should"},
        "obligatory_reviewers": {"acme/app": ["bob"]},
    }
    world = World(api, config)
    job = world.job()
    world.complete(job, verdict("REQUEST_CHANGES", SPEC_FINDING))
    assert spec_defect.MARKER in _reviews(api)[0]["body"]
    assert len(_reviewer_requests(api)) == 1


@pytest.mark.parametrize("refusal", ["no-humans", "false", "error"])
def test_spec_defect_without_humans_or_refused_request_still_posts(
    api, monkeypatch, refusal
):
    from atc.github import pulls
    from atc.github.client import GitHubError

    api.fake.add_pull("acme/app", 12, sha=SHA, files=["app.py"])
    config = REVIEW_ON
    if refusal != "no-humans":
        config = {**REVIEW_ON, "obligatory_reviewers": {"acme/app": ["bob"]}}
        if refusal == "false":
            monkeypatch.setattr(pulls, "request_reviewers", lambda *a, **kw: False)
        else:

            def rejected(*args, **kwargs):
                raise GitHubError(422, "reviewer request refused")

            monkeypatch.setattr(pulls, "request_reviewers", rejected)
    world = World(api, config)
    job = world.job()
    result = world.complete(job, verdict("REQUEST_CHANGES", SPEC_FINDING))
    assert result.json()["job_state"] == "succeeded"
    (review,) = _reviews(api)
    assert review["state"] == "CHANGES_REQUESTED"
    assert spec_defect.MARKER in review["body"]


def test_policy_marker_stays_first_with_spec_defect_notice(api):
    api.fake.add_pull("acme/app", 12, sha=SHA, files=["db/migrations/0006.sql"])
    config = {**REVIEW_ON, "obligatory_reviewers": {"acme/app": ["bob"]}}
    world = World(api, config)
    job = world.job()
    world.complete(job, verdict("REQUEST_CHANGES", SPEC_FINDING))
    (review,) = _reviews(api)
    assert review["body"].startswith(rc.POLICY_HOLD_MARKER)
    assert spec_defect.MARKER in review["body"]


def test_spec_defect_hold_on_epic_base_pr(api):
    api.fake.add_pull("acme/app", 12, sha=SHA, files=["app.py"], base="epic/x")
    config = {**REVIEW_ON, "obligatory_reviewers": {"acme/app": ["bob"]}}
    world = World(api, config)
    job = world.job()
    world.complete(job, verdict("REQUEST_CHANGES", SPEC_FINDING))
    assert spec_defect.MARKER in _reviews(api)[0]["body"]
    assert len(_reviewer_requests(api)) == 1


def test_an_approval_is_posted_once_as_the_reviewer_bound_to_the_head(world, api):
    job = world.job()
    r = world.complete(job, verdict())
    assert r.status_code == 200 and r.json()["job_state"] == "succeeded"
    (review,) = _reviews(api)
    assert review["user"]["login"] == REVIEWER and review["state"] == "APPROVED"
    assert review["commit_id"] == SHA
    assert review["body"].startswith("Reviewed scope: full PR diff.")
    assert rc.job_marker(job["job_id"]) in review["body"]
    row = world.posts(job["job_id"])
    assert row["state"] == "posted" and row["verdict"] == "APPROVE"
    assert world.attempt_outcome(job)["posted"]["state"] == "posted"
    # The reviewer token was narrowed to the one repository.
    # The reviewer token that posted was narrowed to the one repository.
    reviewer_mints = [m for m in api.fake.minted if m["installation_id"] == 8612]
    assert reviewer_mints[-1]["repository_ids"] == [APP["id"]]


def test_a_replayed_terminal_report_does_not_post_again(world, api):
    job = world.job()
    first = world.complete(job, verdict())
    again = world.complete(job, verdict())
    assert first.json() == again.json()
    assert len(_reviews(api)) == 1


def test_a_stale_lease_posts_nothing(world, api):
    job = world.job()
    with api.db.transaction() as conn:
        conn.execute(
            "UPDATE leases SET expires_at = CURRENT_TIMESTAMP - INTERVAL '1 second' "
            "WHERE job_id = %s",
            (job["job_id"],),
        )
    r = world.complete(job, verdict())
    assert r.status_code == 409 and r.json()["reason"] == "expired"
    assert _reviews(api) == [] and world.posts(job["job_id"]) is None


def test_a_superseded_epoch_posts_nothing(world, api):
    job = world.job()
    r = world.runner.post(
        f"/jobs/{job['job_id']}/complete",
        {
            "attempt_id": job["attempt_id"],
            "epoch": job["epoch"] + 1,
            "outcome": verdict(),
        },
    )
    assert r.status_code == 409
    assert _reviews(api) == []


@pytest.mark.parametrize(
    "bad",
    [
        {"head_sha": MOVED},
        {"pr": 13},
        {"repo": "acme/other"},
        {"verdict": "MERGE_IT"},
    ],
)
def test_a_verdict_not_bound_to_this_job_is_refused(world, api, bad):
    job = world.job()
    r = world.complete(job, verdict(**bad))
    assert r.json()["job_state"] == "failed"
    assert _reviews(api) == []
    assert world.posts(job["job_id"])["state"] == "failed"


def test_an_approval_on_a_moved_head_is_withheld(world, api):
    job = world.job()
    api.fake.pulls[("acme/app", 12)]["head"]["sha"] = MOVED
    r = world.complete(job, verdict())
    # The core finished this job `skipped` (no verdict on a moved head).
    assert r.json()["job_state"] == "skipped"
    assert _reviews(api) == []
    row = world.posts(job["job_id"])
    assert row["state"] == "withheld"
    assert "force-push race" in row["detail"]["note"]


def test_request_changes_on_a_moved_head_still_posts_bound_to_the_reviewed_commit(
    world, api
):
    job = world.job()
    api.fake.pulls[("acme/app", 12)]["head"]["sha"] = MOVED
    world.complete(job, verdict("REQUEST_CHANGES", "- [BLOCKING] app.py:1 — bug"))
    (review,) = _reviews(api)
    assert review["state"] == "CHANGES_REQUESTED" and review["commit_id"] == SHA
    # It is still feedback, but not a review round (web#1484).
    assert rc.SUPERSEDED_REVIEW_MARKER in review["body"]
    assert MOVED[:12] in review["body"]


def test_request_changes_on_the_current_head_is_a_round(world, api):
    job = world.job()
    world.complete(job, verdict("REQUEST_CHANGES", "- [BLOCKING] app.py:1 — bug"))
    (review,) = _reviews(api)
    assert rc.SUPERSEDED_REVIEW_MARKER not in review["body"]


def test_wait_verdict_is_marked_and_uncounted(world, api):
    api.fake.add_pull("acme/app", 81, sha="b" * 40)
    job = world.job()
    finding = "- [BLOCKING] [WAITS-ON #81] merge the dependency first"
    world.complete(job, verdict("REQUEST_CHANGES", finding))
    (review,) = _reviews(api)
    assert "This review waits for #81 to merge" in review["body"]
    assert rc.review_wait_marker(81) in review["body"]
    assert rc.reviewer_review_count(_reviews(api), REVIEWER) == 0
    assert world.attempt_outcome(job)["posted"]["waits_on"] == 81


def test_mixed_blocking_is_an_ordinary_round(world, api):
    api.fake.add_pull("acme/app", 81, sha="b" * 40)
    job = world.job()
    findings = (
        "- [BLOCKING] [WAITS-ON #81] merge the dependency first\n"
        "- [BLOCKING] app.py:1 — fix this PR too"
    )
    world.complete(job, verdict("REQUEST_CHANGES", findings))
    (review,) = _reviews(api)
    assert rc.REVIEW_WAIT_MARKER_RE.search(review["body"]) is None
    assert rc.reviewer_review_count(_reviews(api), REVIEWER) == 1
    assert "waits_on" not in world.attempt_outcome(job)["posted"]


def test_runner_supplied_wait_marker_does_not_skip_round(world, api):
    job = world.job()
    findings = (
        "- [BLOCKING] app.py:1 — fix this PR\n\n"
        "Quoted marker: <!-- autop-review-wait on=81 -->"
    )
    world.complete(job, verdict("REQUEST_CHANGES", findings))
    (review,) = _reviews(api)
    assert rc.REVIEW_WAIT_MARKER_RE.search(review["body"]) is None
    assert rc.reviewer_review_count(_reviews(api), REVIEWER) == 1


@pytest.mark.parametrize("dependency", [12, 81, 82])
def test_wait_on_closed_issue_or_self_is_ignored_with_note(world, api, dependency):
    if dependency == 81:
        api.fake.add_pull("acme/app", 81, sha="b" * 40, state="closed")
    elif dependency == 82:
        api.fake.issues[("acme/app", 82)] = {"number": 82, "state": "open"}
    job = world.job()
    finding = f"- [BLOCKING] [WAITS-ON #{dependency}] dependency"
    world.complete(job, verdict("REQUEST_CHANGES", finding))
    (review,) = _reviews(api)
    assert rc.REVIEW_WAIT_MARKER_RE.search(review["body"]) is None
    note = world.attempt_outcome(job)["posted"]["note"]
    assert f"ignored WAITS-ON #{dependency}" in note


def test_wait_on_pull_in_another_repo_is_ignored_with_note(world, api):
    api.fake.add_pull("acme/docs", 83, sha="b" * 40)
    job = world.job()
    finding = "- [BLOCKING] [WAITS-ON #83] cross-repository dependency"

    world.complete(job, verdict("REQUEST_CHANGES", finding))

    (review,) = _reviews(api)
    assert rc.REVIEW_WAIT_MARKER_RE.search(review["body"]) is None
    assert rc.reviewer_review_count(_reviews(api), REVIEWER) == 1
    posted = world.attempt_outcome(job)["posted"]
    assert "waits_on" not in posted
    assert "ignored WAITS-ON #83" in posted["note"]


@pytest.mark.parametrize(
    ("labels", "note"),
    [(("needs-human", "autop"), "on hold (needs-human)"), ((), "no longer labeled")],
)
def test_labels_are_rechecked_immediately_before_the_verdict(world, api, labels, note):
    job = world.job()
    api.fake.pulls[("acme/app", 12)]["labels"] = [{"name": n} for n in labels]
    world.complete(job, verdict())
    assert _reviews(api) == []
    assert note in world.posts(job["job_id"])["detail"]["note"]


def test_missing_human_config_is_reported_without_inventing_code_changes(api):
    api.fake.add_pull("acme/app", 12, sha=SHA, files=[".github/workflows/ci.yml"])
    world = World(api)
    job = world.job()
    result = world.complete(job, verdict())
    assert result.json()["job_state"] == "failed"
    assert _reviews(api) == []
    posted = world.posts(job["job_id"])
    assert posted["state"] == "withheld"
    assert "configure an obligatory reviewer" in posted["detail"]["note"]
    assert posted["policy_hold"] is False


def test_an_empty_restricted_list_approves_a_workflow_change_without_a_human(api):
    """`automerge.restricted_paths: []` is applied as given: no policy hold,
    no reviewer request, no withheld verdict for a path the defaults (and the
    reviewer's former built-in list) would have routed to a human."""
    api.fake.add_pull("acme/app", 12, sha=SHA, files=[".github/workflows/ci.yml"])
    world = World(api, {**REVIEW_ON, "automerge": {"restricted_paths": []}})
    job = world.job()
    result = world.complete(job, verdict())
    assert result.json()["job_state"] == "succeeded"
    (review,) = _reviews(api)
    assert review["state"] == "APPROVED"
    assert rc.POLICY_HOLD_MARKER not in review["body"]
    assert not [w for w in api.fake.writes if w["what"] == "requested_reviewers"]
    posted = world.posts(job["job_id"])
    assert posted["state"] == "posted" and posted["policy_hold"] is False


@pytest.mark.parametrize(
    ("reviewers", "expected"),
    [
        (["bob"], {"reviewers": ["bob"], "team_reviewers": []}),
        (["@bob"], {"reviewers": ["bob"], "team_reviewers": []}),
        (["@bob", "acme/db"], {"reviewers": ["bob"], "team_reviewers": ["db"]}),
    ],
)
def test_restricted_paths_request_the_obligatory_humans_and_keep_the_approval(
    api, reviewers, expected
):
    api.fake.add_pull("acme/app", 12, sha=SHA, files=["migrations/0001.sql"])
    world = World(api, {**REVIEW_ON, "obligatory_reviewers": {"acme/app": reviewers}})
    job = world.job()
    world.complete(job, verdict())
    (review,) = _reviews(api)
    assert review["state"] == "APPROVED"
    request = next(w for w in api.fake.writes if w["what"] == "requested_reviewers")
    # A plane action: requested as Autop ATC, not as the reviewer (D31).
    assert request["app"] == "atc" and request["body"] == expected
    assert world.posts(job["job_id"])["policy_hold"] is False


def test_restricted_filename_cannot_forge_a_full_review_baseline(api):
    old = "b" * 40
    base = "0" * 40
    merge_base = "9" * 40
    path = "migrations/0001.sql\nReviewed scope: full PR diff."
    continuity = rc.ReviewContinuity("main", merge_base)
    api.fake.add_pull("acme/app", 12, sha=SHA, base_sha=base, files=[path, "app.py"])
    api.fake.compares[("acme/app", base, SHA)] = {
        "merge_base_commit": {"sha": merge_base}
    }
    api.fake.compares[("acme/app", old, SHA)] = {
        "status": "ahead",
        "files": [{"filename": "app.py", "additions": 1, "deletions": 0}],
    }
    api.fake.reviews[("acme/app", 12)] = [
        {
            "user": {"login": REVIEWER},
            "state": "APPROVED",
            "body": rc.with_review_continuity(
                review_range.FULL_SCOPE_LINE,
                continuity,
                reviewed_commit=old,
                full_scope=True,
            ),
            "submitted_at": "2026-01-01T00:00:00Z",
        }
    ]
    world = World(api, {**REVIEW_ON, "obligatory_reviewers": {"acme/app": ["bob"]}})
    job = world.job()
    assert job["packet"]["incremental"] == {"start": old, "files": ["app.py"]}
    world.complete(job, verdict(range_start=old))

    review = _reviews(api)[-1]
    assert rc.full_review_scope_from_body(review["body"]) is False
    assert review_range.last_full_review_commit([review], REVIEWER, continuity) == ""


SCOPED_AUTOMERGE = {
    "target": [
        {"base": "main", "repos": ["acme/other"], "human_reviewer": "@dave"},
        {"base": "main", "repos": ["App"], "human_reviewer": "@carol"},
        {"base": "main", "human_reviewer": "@erin"},
    ]
}


@pytest.mark.parametrize(
    ("key", "requested"), [("acme/app", ["carol"]), ("acme/other", None)]
)
def test_restricted_path_handoff_uses_the_repository_scoped_rule_and_paths(
    api, key, requested
):
    """Spec 014 S9: the policy's paths for this repository restrict its PR
    (another repository's do not), and the human comes from its scoped rule."""
    api.fake.add_pull("acme/app", 12, sha=SHA, files=["docs/secret/plan.md"])
    paths = {key: ["docs/secret/**"]}
    automerge = {**SCOPED_AUTOMERGE, "restricted_paths": paths}
    world = World(api, {**REVIEW_ON, "automerge": automerge})
    job = world.job()
    world.complete(job, verdict())
    (review,) = _reviews(api)
    assert review["state"] == "APPROVED"
    asks = [w for w in api.fake.writes if w["what"] == "requested_reviewers"]
    if requested is None:
        assert asks == []
        assert rc.POLICY_HOLD_PREFIX not in review["body"]
        assert world.posts(job["job_id"])["state"] == "posted"
    else:
        assert asks[-1]["body"] == {"reviewers": requested, "team_reviewers": []}
        assert rc.POLICY_HOLD_PREFIX in review["body"]
        assert "`docs/secret/plan.md`" in review["body"]


def test_a_repository_restricted_path_requests_the_obligatory_humans_once(api):
    """The settle sees the same per-repository restricted set as the poster,
    so it does not queue the routine request on top of the policy one."""
    api.fake.add_pull("acme/app", 12, sha=SHA, files=["docs/secret/plan.md"])
    automerge = {"restricted_paths": {"app": ["docs/secret/**"]}}
    config = {
        **REVIEW_ON,
        "automerge": automerge,
        "obligatory_reviewers": {"acme/app": ["bob"]},
    }
    world = World(api, config)
    job = world.job()
    world.complete(job, verdict())
    asks = [w for w in api.fake.writes if w["what"] == "requested_reviewers"]
    assert [a["body"]["reviewers"] for a in asks] == [["bob"]]
    with api.db.transaction() as conn:
        queued = conn.execute(
            "SELECT count(*) AS n FROM plane_actions WHERE kind = 'reviewers'"
        ).fetchone()["n"]
    assert queued == 0


@pytest.mark.parametrize(
    ("paths", "path"),
    [
        ({"*": ["docs/secret/**"]}, "docs/secret/plan.md"),
        # No `*`: the built-in defaults apply to every repository.
        ({"acme/other": ["x/**"]}, "deploy/run.sh"),
    ],
)
def test_object_form_shared_paths_hand_off_and_settle_once(api, paths, path):
    """Spec 014 FR-004/FR-009: an object form's `*` list (or the defaults
    without one) restricts every repository's PR at the verdict hand-off and
    in the settle, not only at merge."""
    api.fake.add_pull("acme/app", 12, sha=SHA, files=[path])
    config = {
        **REVIEW_ON,
        "automerge": {"restricted_paths": paths},
        "obligatory_reviewers": {"acme/app": ["bob"]},
    }
    world = World(api, config)
    job = world.job()
    world.complete(job, verdict())
    (review,) = _reviews(api)
    assert review["state"] == "APPROVED"
    assert rc.POLICY_HOLD_PREFIX in review["body"]
    assert f"`{path}`" in review["body"]
    asks = [w for w in api.fake.writes if w["what"] == "requested_reviewers"]
    assert [a["body"]["reviewers"] for a in asks] == [["bob"]]
    with api.db.transaction() as conn:
        queued = conn.execute(
            "SELECT count(*) AS n FROM plane_actions WHERE kind = 'reviewers'"
        ).fetchone()["n"]
    assert queued == 0


def test_restricted_paths_into_an_epic_branch_request_no_human(api):
    """C28: the epic's release PR carries the restricted-path human gate."""
    api.fake.add_pull(
        "acme/app", 12, sha=SHA, files=["migrations/0001.sql"], base="epic/x"
    )
    world = World(api, {**REVIEW_ON, "obligatory_reviewers": {"acme/app": ["bob"]}})
    job = world.job()
    world.complete(job, verdict())
    (review,) = _reviews(api)
    assert review["state"] == "APPROVED"
    assert "reviewed by a human on the epic's release PR" in review["body"]
    assert not any(w["what"] == "requested_reviewers" for w in api.fake.writes)
    assert world.posts(job["job_id"])["state"] == "posted"


def test_a_real_migration_blocker_still_requests_changes_and_the_human(api):
    api.fake.add_pull("acme/app", 12, sha=SHA, files=["db/migrations/0006.sql"])
    world = World(api, {**REVIEW_ON, "obligatory_reviewers": {"acme/app": ["bob"]}})
    job = world.job()
    world.complete(
        job,
        verdict("REQUEST_CHANGES", "- [BLOCKING] db/migrations/0006.sql:1 — data loss"),
    )
    (review,) = _reviews(api)
    assert review["state"] == "CHANGES_REQUESTED"
    assert any(w["what"] == "requested_reviewers" for w in api.fake.writes)
    assert world.posts(job["job_id"])["policy_hold"] is False


def test_reviewer_request_rejection_is_a_dispatch_fault_not_a_code_verdict(
    api, monkeypatch
):
    from atc.github import pulls
    from atc.github.client import GitHubError

    api.fake.add_pull("acme/app", 12, sha=SHA, files=["db/migrations/0006.sql"])
    world = World(api, {**REVIEW_ON, "obligatory_reviewers": {"acme/app": ["bob"]}})
    job = world.job()

    def refused(*args, **kwargs):
        raise GitHubError(422, "POST /repos/{repo}/pulls/{number}/requested_reviewers")

    monkeypatch.setattr(pulls, "request_reviewers", refused)
    result = world.complete(job, verdict())
    assert result.json()["job_state"] == "failed"
    assert _reviews(api) == []
    assert (
        "reviewer request failed (422)" in world.posts(job["job_id"])["detail"]["note"]
    )


def test_a_reviewer_request_outage_retries_before_posting_the_approval(api):
    api.fake.add_pull("acme/app", 12, sha=SHA, files=["db/migrations/0006.sql"])
    world = World(api, {**REVIEW_ON, "obligatory_reviewers": {"acme/app": ["@bob"]}})
    job = world.job()
    api.fake.fail_writes = 1  # the explanation lands; its response is lost
    result = world.complete(job, verdict())
    assert result.status_code == 502
    assert _reviews(api) == []
    assert world.posts(job["job_id"])["state"] == "posting"
    result = world.complete(job, verdict())
    assert result.json()["job_state"] == "succeeded"
    (review,) = _reviews(api)
    assert review["state"] == "APPROVED"
    assert world.posts(job["job_id"])["policy_hold"] is False


def test_migration_review_uses_the_configured_target_human_without_inventing_blockers(
    api,
):
    api.fake.add_pull("acme/app", 12, sha=SHA, files=["db/migrations/0006.sql"])
    world = World(
        api,
        {
            **REVIEW_ON,
            "automerge": {"target": [{"base": "main", "human_reviewer": "@bob"}]},
        },
    )
    job = world.job()
    world.complete(
        job, verdict("APPROVE", "- [SHOULD] db/migrations/0006.sql:1 — additive")
    )
    (review,) = _reviews(api)
    assert review["state"] == "APPROVED"
    assert "always need a human decision" in review["body"]
    assert "db/migrations/0006.sql" in review["body"]
    request = next(w for w in api.fake.writes if w["what"] == "requested_reviewers")
    assert request["app"] == "atc"
    assert request["body"] == {"reviewers": ["bob"], "team_reviewers": []}
    assert world.posts(job["job_id"])["policy_hold"] is False


def test_an_oversized_partial_review_never_approves_and_names_the_globs(api):
    api.fake.add_pull("acme/app", 12, sha=SHA, files=["app.py", "gen/openapi.json"])
    world = World(api)
    job = world.job()
    world.complete(job, verdict("APPROVE", "", oversized=["gen/openapi.json"]))
    (review,) = _reviews(api)
    assert review["state"] == "CHANGES_REQUESTED"
    assert "## Incomplete review coverage" in review["body"]
    assert '"gen/openapi.json"' in review["body"]
    assert "partial review" in world.posts(job["job_id"])["detail"]["note"]


@pytest.mark.parametrize(
    "coverage",
    [
        {"oversized": ["gen/openapi.json"]},
        {
            "review_coverage": {
                "required_invocations": 9,
                "unreviewed_paths": ["gen/openapi.json"],
            }
        },
    ],
)
def test_partial_review_followed_by_small_fix_still_reviews_full_diff(api, coverage):
    base = "0" * 40
    merge_base = "9" * 40
    continuity = rc.ReviewContinuity("main", merge_base)
    api.fake.add_pull(
        "acme/app", 12, sha=SHA, base_sha=base, files=["app.py", "gen/openapi.json"]
    )
    for head in (SHA, MOVED):
        api.fake.compares[("acme/app", base, head)] = {
            "merge_base_commit": {"sha": merge_base}
        }
    world = World(api)
    job = world.job()
    assert job["packet"]["incremental"] is None
    finding = "- [BLOCKING] app.py:1 — still broken (spec: none)"
    result = world.complete(job, verdict("REQUEST_CHANGES", finding, **coverage))
    assert result.status_code == 200 and result.json()["job_state"] == "succeeded"
    (review,) = _reviews(api)
    assert "Incomplete review coverage" in review["body"]
    assert rc.reviewed_commit_from_body(review["body"]) == SHA
    assert not rc.full_review_scope_from_body(review["body"])
    assert review_range.last_full_review_commit([review], REVIEWER, continuity) == ""

    api.fake.pulls[("acme/app", 12)]["head"]["sha"] = MOVED
    api.fake.compares[("acme/app", SHA, MOVED)] = {
        "status": "ahead",
        "files": [{"filename": "app.py", "additions": 1, "deletions": 0}],
    }
    packet = world.job()["packet"]
    assert packet["incremental"] is None
    assert packet["files"] == ["app.py", "gen/openapi.json"]
    assert any(finding in anchor for anchor in packet["anchors"])


def _coverage_job(api, files):
    api.fake.add_pull("acme/app", 12, sha=SHA, files=files)
    world = World(api)
    return world, world.job()


def test_a_budget_partial_review_never_approves_and_keeps_its_coverage(api):
    """Core 307aa9d: the runner reviewed a ranked subset; the plane posts a
    non-approving review naming the shortfall and keeps a bounded record."""
    world, job = _coverage_job(api, ["a.py", "b.py", "c.py"])
    coverage = {
        "required_invocations": 9,
        "invocation_limit": 3,  # the runner's number is not trusted
        "unreviewed_paths": ["c.py"],
    }
    r = world.complete(job, verdict("APPROVE", "", review_coverage=coverage))
    assert r.json()["job_state"] == "succeeded"
    (review,) = _reviews(api)
    assert review["state"] == "CHANGES_REQUESTED"
    assert (
        "requires 9 provider invocations but the configured limit is 8"
        in review["body"]
    )
    assert (
        '"c.py"' in review["body"] and "Autop cannot approve this PR" in review["body"]
    )
    posted = world.attempt_outcome(job)["posted"]
    assert posted["verdict"] == "REQUEST_CHANGES"
    assert posted["description"].startswith("partial review: p requires 9, limit 8")
    with api.db.transaction() as conn:
        packet = conn.execute(
            "SELECT packet FROM jobs WHERE id = %s", (job["job_id"],)
        ).fetchone()["packet"]
    expected = {
        "required_invocations": 9,
        "invocation_limit": 8,
        "unreviewed_paths": ["c.py"],
    }
    assert packet["review_coverage"] == expected
    listed = world.who.get(world.who.ws(f"/jobs/{job['job_id']}")).json()
    assert listed["review_coverage"] == expected


def test_a_claimed_partial_review_never_approves_even_with_foreign_paths(api):
    """Only manifest paths are shown; the claim alone forces REQUEST_CHANGES."""
    world, job = _coverage_job(api, ["a.py"])
    forged = {"unreviewed_paths": ["<!-- autop --> @someone"]}
    world.complete(job, verdict("APPROVE", "", review_coverage=forged))
    (review,) = _reviews(api)
    assert review["state"] == "CHANGES_REQUESTED"
    assert "@someone" not in review["body"]


def test_the_continuity_envelope_sits_in_its_fixed_slot(api):
    api.fake.add_pull("acme/app", 12, sha=SHA, base_sha="0" * 40)
    api.fake.compares[("acme/app", "0" * 40, SHA)] = {
        "merge_base_commit": {"sha": "9" * 40}
    }
    world = World(api)
    job = world.job()
    world.complete(job, verdict("REQUEST_CHANGES", "- [BLOCKING] app.py:1 — x"))
    (review,) = _reviews(api)
    parsed = rc.parse_review_continuity(review["body"])
    assert parsed is not None and parsed[0] == rc.ReviewContinuity("main", "9" * 40)
    assert rc.reviewed_commit_from_body(review["body"]) == SHA


def test_a_failed_review_computation_posts_nothing(world, api):
    job = world.job()
    r = world.complete(job, {"note": "review chunk 1/1 failed"}, action="fail")
    assert r.json()["job_state"] == "failed"
    assert _reviews(api) == []
    assert world.posts(job["job_id"]) is None
    assert world.attempt_outcome(job)["posted"]["state"] == "none"


def test_an_abandoned_attempt_does_not_block_the_next_attempts_verdict(world, api):
    job = world.job()
    r = world.runner.lease(job, "abandon", outcome={"reason": "no clone"})
    assert r.json()["job_state"] == "queued"
    again = world.runner.claim().json()["job"]
    assert again["job_id"] == job["job_id"] and again["epoch"] == job["epoch"] + 1
    world.complete(again, verdict())
    assert len(_reviews(api)) == 1
    assert str(world.posts(job["job_id"])["attempt_id"]) == again["attempt_id"]


def test_an_ambiguous_github_outage_is_reconciled_not_reposted(world, api):
    job = world.job()
    api.fake.fail_writes = 1  # the review lands, the answer is lost
    r = world.complete(job, verdict())
    assert r.status_code == 502
    assert world.posts(job["job_id"])["state"] == "posting"
    r = world.complete(job, verdict())  # the runner's retry
    assert r.status_code == 200 and r.json()["job_state"] == "succeeded"
    assert len(_reviews(api)) == 1
    row = world.posts(job["job_id"])
    assert row["state"] == "posted" and row["github_ids"] == [_reviews(api)[0]["id"]]


def test_an_ambiguous_spec_defect_review_reconciles_its_hold(world, api):
    job = world.job()
    api.fake.fail_writes = 1  # the held review lands, the answer is lost
    result = world.complete(job, verdict("REQUEST_CHANGES", SPEC_FINDING))
    assert result.status_code == 502

    result = world.complete(job, verdict("REQUEST_CHANGES", SPEC_FINDING))
    assert result.status_code == 200 and result.json()["job_state"] == "succeeded"
    assert len(_reviews(api)) == 1
    assert world.posts(job["job_id"])["detail"]["spec_defect_hold"] is True


def test_a_paused_project_gets_no_verdict_but_the_report_lands(world, api):
    job = world.job()
    with api.db.transaction() as conn:
        conn.execute("UPDATE projects SET status = 'paused'")
    r = world.complete(job, verdict())
    assert r.status_code == 200
    assert _reviews(api) == []
    assert world.attempt_outcome(job)["posted"]["state"] == "refused"


def test_no_token_reaches_a_response_or_log(world, api, caplog):
    caplog.set_level(logging.DEBUG)
    job = world.job()
    api.fake.fail_writes = 1
    seen = [world.complete(job, verdict()).text, world.complete(job, verdict()).text]
    seen.append(world.who.get(world.who.ws(f"/jobs/{job['job_id']}")).text)
    haystack = "\n".join(seen) + "\n".join(r.getMessage() for r in caplog.records)
    assert api.fake.inst_tokens
    assert [t for t in api.fake.inst_tokens if t in haystack] == []


# ── pre_review ───────────────────────────────────────────────────────────────


@pytest.fixture
def pre(api):
    api.fake.add_pull("acme/app", 12, sha=SHA, draft=True, labels=())
    return World(api, PRE_CONFIG)


def pre_block(result="verdict", **over):
    block = {
        "repo": "acme/app",
        "pr": 12,
        "head_sha": SHA,
        "reviewer": "claude/sonnet",
        "result": result,
    }
    if result == "verdict":
        block |= {"verdict": "APPROVE", "body": "- [NIT] x — y", "note": "no blockers"}
    block.update(over)
    return {"pre_review": block}


def test_a_hold_added_during_pre_review_withholds_publication_and_its_marker(pre, api):
    api.fake.issues[("acme/app", 7)] = {
        "number": 7,
        "state": "open",
        "body": "work",
        "labels": [],
    }
    job = pre.job(kind="pre_review", issue=7)
    api.fake.issues[("acme/app", 7)]["labels"].append({"name": "needs-human"})
    r = pre.complete(job, pre_block())
    assert r.json()["job_state"] == "failed"
    assert api.fake.pulls[("acme/app", 12)]["draft"] is True
    assert not api.fake.comments.get(("acme/app", 12))


def _comments(api):
    return api.fake.comments.get(("acme/app", 12), [])


def _attempt_state(api, job):
    with api.db.transaction() as conn:
        return conn.execute(
            "SELECT state FROM attempts WHERE id = %s", (job["attempt_id"],)
        ).fetchone()["state"]


@pytest.mark.parametrize(
    "coverage",
    [
        pytest.param({}, id="missing"),
        pytest.param({"unreviewed_oversized": []}, id="empty"),
    ],
)
def test_legacy_pre_review_approval_publishes_without_a_comment(pre, api, coverage):
    job = pre.job("pre_review")
    r = pre.complete(job, pre_block(**coverage))
    assert r.json()["job_state"] == "succeeded"
    assert _attempt_state(api, job) == "succeeded"
    assert pre.attempt_outcome(job)["posted"]["state"] == "posted"
    assert _comments(api) == []
    pull = api.fake.pulls[("acme/app", 12)]
    assert pull["draft"] is False and {"name": "autop"} in pull["labels"]
    by_what = {w["what"]: w["app"] for w in api.fake.writes}
    assert by_what == {"labels": "atc", "ready": "atc"}


def test_legacy_reviewer_failure_keeps_the_draft_without_a_comment(pre, api):
    job = pre.job("pre_review")
    r = pre.complete(
        job, pre_block("fail_open", reason="reviewer returned no verdict line"), "fail"
    )
    assert r.json()["job_state"] == "failed"
    assert _comments(api) == []
    assert api.fake.pulls[("acme/app", 12)]["draft"] is True


def test_legacy_failed_repair_keeps_the_draft_without_a_comment(pre, api):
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


def test_a_repaired_head_requires_its_own_approval(pre, api):
    job = pre.job("pre_review")
    api.fake.pulls[("acme/app", 12)]["head"]["sha"] = MOVED
    pre.complete(job, pre_block(fix={"ok": True, "pushed_sha": MOVED}))
    assert _comments(api) == []
    assert api.fake.pulls[("acme/app", 12)]["draft"] is True


def test_an_unknown_head_cannot_publish(pre, api):
    job = pre.job("pre_review")
    api.fake.pulls[("acme/app", 12)]["head"]["sha"] = MOVED
    r = pre.complete(job, pre_block())
    assert r.json()["job_state"] == "failed"
    assert _comments(api) == []
    assert api.fake.pulls[("acme/app", 12)]["draft"] is True
    assert "head moved" in pre.posts(job["job_id"])["detail"]["note"]


def test_a_cancelled_pre_review_publishes_nothing(pre, api):
    job = pre.job("pre_review")
    pre.complete(job, pre_block("cancelled"), "fail")
    assert _comments(api) == [] and api.fake.writes == []
    assert pre.posts(job["job_id"]) is None


def test_restricted_path_review_on_a_draft_does_not_request_humans(api):
    api.fake.add_pull(
        "acme/app", 12, sha=SHA, draft=True, files=["db/migrations/0006.sql"]
    )
    world = World(api, {**REVIEW_ON, "obligatory_reviewers": {"acme/app": ["bob"]}})
    job = world.job()
    world.complete(job, verdict())
    assert not any(w["what"] == "requested_reviewers" for w in api.fake.writes)
    assert _reviews(api) == []
    assert world.posts(job["job_id"])["state"] == "withheld"


# ── spec 011: the restricted-path request explains itself ───────────────────

OBLIGED = {**REVIEW_ON, "obligatory_reviewers": {"acme/app": ["@bob"]}}


def _explanations(api):
    from atc.github import issues

    return [
        c
        for c in api.fake.comments.get(("acme/app", 12), [])
        if issues.REQUEST_PREFIX in c["body"]
    ]


def _requests(api):
    return [w for w in api.fake.writes if w["what"] == "requested_reviewers"]


def test_restricted_verdict_explains_the_request_first(api):
    api.fake.add_pull("acme/app", 12, sha=SHA, files=["migrations/0001.sql", "a.py"])
    world = World(api, OBLIGED)
    job = world.job()
    assert world.complete(job, verdict()).json()["job_state"] == "succeeded"
    (comment,) = _explanations(api)
    body = comment["body"]
    assert comment["user"]["login"] == "autop-atc[bot]"
    assert '- `"migrations/0001.sql"`' in body and "a.py" not in body
    assert "even when automated review approves" in body and "`@bob`" in body
    order = [w["what"] for w in api.fake.writes]
    assert order.index("comments") < order.index("requested_reviewers")
    assert order.index("requested_reviewers") < order.index("reviews")
    (review,) = _reviews(api)
    assert review["state"] == "APPROVED"  # the substantive verdict stays


@pytest.mark.parametrize("fault", ["rejected", "outage"])
def test_explanation_failure_does_not_request_review(api, monkeypatch, fault):
    from atc.github import issues
    from atc.github.client import GitHubError

    api.fake.add_pull("acme/app", 12, sha=SHA, files=["migrations/0001.sql"])
    world = World(api, OBLIGED)
    job = world.job()
    if fault == "rejected":

        def refused(*args, **kwargs):
            raise GitHubError(403, "POST /repos/{repo}/issues/{number}/comments")

        monkeypatch.setattr(issues, "comment", refused)
        result = world.complete(job, verdict())
        assert result.json()["job_state"] == "failed"
        assert "request failed (403)" in world.posts(job["job_id"])["detail"]["note"]
    else:
        api.fake.fail_writes = 1  # the explanation lands; its answer is lost
        assert world.complete(job, verdict()).status_code == 502
        assert world.posts(job["job_id"])["state"] == "posting"
    assert _requests(api) == [] and _reviews(api) == []


def test_explanation_landed_before_outage_is_reused(api):
    api.fake.add_pull("acme/app", 12, sha=SHA, files=["migrations/0001.sql"])
    world = World(api, OBLIGED)
    job = world.job()
    api.fake.fail_writes = 1
    assert world.complete(job, verdict()).status_code == 502
    assert world.complete(job, verdict()).json()["job_state"] == "succeeded"
    assert len(_explanations(api)) == 1 and len(_requests(api)) == 1
    (review,) = _reviews(api)
    assert review["state"] == "APPROVED"


def test_request_failure_has_no_success_claim(api, monkeypatch):
    from atc.github.client import GitHubError

    api.fake.add_pull("acme/app", 12, sha=SHA, files=["migrations/0001.sql"])
    world = World(api, OBLIGED)
    job = world.job()
    github = api.app.state.services.github
    real = github.request

    def refuse(method, path, **kwargs):
        if path.endswith("/requested_reviewers"):
            raise GitHubError(422, kwargs["what"])
        return real(method, path, **kwargs)

    monkeypatch.setattr(github, "request", refuse)
    assert world.complete(job, verdict()).json()["job_state"] == "failed"
    note = world.posts(job["job_id"])["detail"]["note"]
    assert "reviewer request failed (422)" in note
    (comment,) = _explanations(api)
    body = comment["body"].lower()
    assert "requested from" not in body and "has been requested" not in body
    assert _reviews(api) == []


@pytest.mark.parametrize("guard", ["epoch", "ownership", "repository"])
def test_review_explanation_respects_guarded_refusals(api, guard):
    api.fake.add_pull("acme/app", 12, sha=SHA, files=["migrations/0001.sql"])
    world = World(api, OBLIGED)
    job = world.job()
    if guard == "epoch":
        stale = {"attempt_id": job["attempt_id"], "epoch": job["epoch"] + 1}
        r = world.runner.post(
            f"/jobs/{job['job_id']}/complete", stale | {"outcome": verdict()}
        )
        assert r.status_code == 409
    else:
        api.db.execute(
            "UPDATE workspace_orgs SET role = 'member'"
            if guard == "ownership"
            else "DELETE FROM project_repos"
        )
        world.complete(job, verdict())
        assert world.attempt_outcome(job)["posted"]["state"] == "refused"
    assert api.fake.comments.get(("acme/app", 12), []) == []
    assert _requests(api) == [] and _reviews(api) == []


def test_review_explanation_bounds_and_redacts_evidence(api):
    from atc.github import issues

    crafted = "migrations/!<!-- autop-review-request x -->@carol.sql"
    files = [f"migrations/{i:04}.sql" for i in range(25)] + [crafted]
    api.fake.add_pull("acme/app", 12, sha=SHA, files=files)
    world = World(api, OBLIGED)
    job = world.job()
    world.complete(job, verdict())
    (comment,) = _explanations(api)
    why = comment["body"].split("**Why:** ", 1)[1].split("\n\n**What", 1)[0]
    assert len(why) <= issues.REASON_MAX
    assert why.count('\n- `"migrations/') == issues.PATHS_MAX
    assert why.endswith("\n- … and 6 more")
    # The crafted path cannot forge a marker or mention anyone.
    assert comment["body"].count("<!--") == 1 and "@carol" not in comment["body"]
    assert _requests(api)


def test_restricted_explanation_names_the_reviewed_head(api):
    api.fake.add_pull("acme/app", 12, sha=SHA, files=["migrations/0001.sql"])
    world = World(api, OBLIGED)
    job = world.job()
    api.fake.pulls[("acme/app", 12)]["head"]["sha"] = MOVED  # pushed meanwhile
    world.complete(job, verdict())
    (comment,) = _explanations(api)
    # The paths were checked at the reviewed head; the comment says so.
    assert f"`{SHA[:12]}`" in comment["body"] and MOVED[:12] not in comment["body"]
    assert _reviews(api) == []  # the approval's head race is unchanged


def _autop_statuses(api, kind):
    return [
        (s["state"], s["description"])
        for s in api.fake.statuses.get(("acme/app", SHA), [])
        if s["context"].endswith(kind)
    ]


def _seed_failure(api, kind, description):
    from atc.github import issues as gh_issues

    api.fake.statuses.setdefault(("acme/app", SHA), []).append(
        {
            "app": "atc",
            "context": gh_issues.status_context(kind),
            "state": "failure",
            "description": description,
        }
    )


SUPERSEDED = ("success", "superseded by the final review's approval")


@pytest.mark.parametrize("config", [PRE_CONFIG, REVIEW_ON])
def test_a_final_approval_supersedes_stale_autop_failures(api, config):
    """web#33 / runner#15: a final review approved a head that still carried
    an Autop `pre_review` or `implement` failure; the stale failure kept the
    rollup red and held automerge. The approval re-posts each one that is
    failing as success, whatever the project's pre-review setting."""
    api.fake.add_pull("acme/app", 12, sha=SHA, files=["app.py"])
    world = World(api, config)
    api.db.execute(
        "UPDATE app_installations SET permissions = "
        "'{\"statuses\": \"write\"}'::jsonb WHERE app = 'atc'"
    )
    _seed_failure(api, "pre_review", "pre-review requires approval after repairs")
    _seed_failure(api, "implement", "implementation blocked")
    r = world.complete(world.job(), verdict())
    assert r.json()["job_state"] == "succeeded"
    assert _autop_statuses(api, "pre_review")[-1] == SUPERSEDED
    assert _autop_statuses(api, "implement")[-1] == SUPERSEDED


def test_an_approval_invents_no_status_that_was_not_failing(api):
    """A person's PR has no implement status, and a passing context needs no
    re-post: only a context failing now is superseded."""
    api.fake.add_pull("acme/app", 12, sha=SHA, files=["app.py"])
    world = World(api, PRE_CONFIG)
    api.db.execute(
        "UPDATE app_installations SET permissions = "
        "'{\"statuses\": \"write\"}'::jsonb WHERE app = 'atc'"
    )
    world.complete(world.job(), verdict())
    assert _autop_statuses(api, "pre_review") == []
    assert _autop_statuses(api, "implement") == []


def test_a_change_request_keeps_the_pre_review_status(api):
    api.fake.add_pull("acme/app", 12, sha=SHA, files=["app.py"])
    world = World(api, PRE_CONFIG)
    api.db.execute(
        "UPDATE app_installations SET permissions = "
        "'{\"statuses\": \"write\"}'::jsonb WHERE app = 'atc'"
    )
    world.complete(
        world.job(), verdict("REQUEST_CHANGES", findings="- [BLOCKING] a — b")
    )
    assert _autop_statuses(api, "pre_review") == []


# ── review.approval_gate (control spec 018) ──────────────────────────────────


def _gated(api, gate, **config):
    api.fake.add_pull("acme/app", 12, sha=SHA, files=["app.py"])
    return World(api, {**REVIEW_ON, **config, "review": {"approval_gate": gate}})


@pytest.mark.parametrize(
    ("gate", "findings"),
    [
        ("should", "- [SHOULD] app.py:3 — split this function (spec: none)"),
        ({"*": "blocking", "app": "nit"}, "- [NIT] app.py:4 — naming (spec: none)"),
    ],
)
def test_should_gate_posts_request_changes_for_an_approve_with_should_findings(
    api, gate, findings
):
    world = _gated(api, gate)
    job = world.job()
    assert world.complete(job, verdict("APPROVE", findings)).status_code == 200
    (review,) = _reviews(api)
    assert review["state"] == "CHANGES_REQUESTED"
    assert findings in review["body"]
    row = world.posts(job["job_id"])
    assert row["verdict"] == "REQUEST_CHANGES"
    name = "should" if gate == "should" else "nit"
    assert row["detail"]["note"] == f"changes requested (approval gate: {name})"


@pytest.mark.parametrize("gate", [None, "blocking"])
def test_blocking_gate_posts_an_approve_with_should_findings_as_today(api, gate):
    findings = "- [SHOULD] app.py:3 — split this function (spec: none)"
    if gate is None:
        api.fake.add_pull("acme/app", 12, sha=SHA, files=["app.py"])
        world = World(api)
    else:
        world = _gated(api, gate)
    job = world.job()
    world.complete(job, verdict("APPROVE", findings))
    (review,) = _reviews(api)
    assert review["state"] == "APPROVED" and findings in review["body"]
    row = world.posts(job["job_id"])
    assert row["verdict"] == "APPROVE" and row["detail"]["note"] == "approved"


def test_default_gate_posts_an_approve_with_a_reported_blocker_as_today(world, api):
    """FR-012: without a gate the runner's APPROVE is posted as before, even
    beside a round-2 `[BLOCKING] … FIXED` line."""
    job = world.job()
    fixed = "- [BLOCKING] app.py:1 — bug — FIXED (spec: none)"
    world.complete(job, verdict("APPROVE", fixed))
    (review,) = _reviews(api)
    assert review["state"] == "APPROVED"
    assert world.posts(job["job_id"])["detail"]["note"] == "approved"


@pytest.mark.parametrize("gate", ["blocking", "nit"])
def test_gate_never_raises_a_request_changes_report(api, gate):
    world = _gated(api, gate)
    job = world.job()
    nits = "- [NIT] app.py:4 — naming (spec: none)"
    world.complete(job, verdict("REQUEST_CHANGES", nits))
    (review,) = _reviews(api)
    assert review["state"] == "CHANGES_REQUESTED"
    row = world.posts(job["job_id"])
    assert row["verdict"] == "REQUEST_CHANGES"
    assert row["detail"]["note"] == "changes requested"


def test_pre_review_publication_ignores_the_gate(api):
    api.fake.add_pull("acme/app", 12, sha=SHA, draft=True, labels=())
    pre = World(api, {**PRE_CONFIG, "review": {"approval_gate": "should"}})
    job = pre.job("pre_review")
    body = "- [SHOULD] app.py:3 — split this function (spec: none)"
    r = pre.complete(job, pre_block(body=body))
    assert r.json()["job_state"] == "succeeded"
    pull = api.fake.pulls[("acme/app", 12)]
    assert pull["draft"] is False and {"name": "autop"} in pull["labels"]
