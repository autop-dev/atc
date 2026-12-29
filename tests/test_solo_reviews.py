from __future__ import annotations

import os

import pytest

from atc.flows import pr_jobs
from atc.flows import review_context as rc
from atc.github import pulls, reads, threads
from atc.github.client import GitHubError
from atc.solo import gitops
from tests.test_solo_pulls import REPO, _create, _git

pytest_plugins = ("tests.test_solo_pulls",)


def _post(solo, event, body, *, token=None):
    services, _project, _repo_id, atc_token, _base, head = solo
    return pulls.post_review(
        services.github,
        token or atc_token,
        REPO,
        1,
        commit_id=head,
        event=event,
        body=body,
    )


def _record_pushes(db, project, repo_id, branch, *heads):
    with db.transaction() as conn:
        for head in heads:
            conn.execute(
                "INSERT INTO pushed_branch_heads "
                "(workspace_id, project_id, repo_id, branch, head_sha) "
                "VALUES (%s, %s, %s, %s, %s)",
                (project.workspace_id, project.id, repo_id, branch, head),
            )


def test_post_then_read_review_fields(solo):
    services, _project, _repo_id, token, _base, head = solo
    _create(solo)

    posted = _post(solo, "REQUEST_CHANGES", "Please fix this")

    assert posted["id"] > 0
    assert posted == {
        "id": posted["id"],
        "state": "CHANGES_REQUESTED",
        "body": "Please fix this",
        "commit_id": head,
        "user": {"login": "autop-atc[bot]"},
        "submitted_at": posted["submitted_at"],
        "html_url": f"https://solo.invalid/{REPO}/pull/1#pullrequestreview-{posted['id']}",
    }
    assert posted["submitted_at"]
    assert pulls.review(services.github, token, REPO, 1, posted["id"]) == posted
    assert pulls.review_comments(services.github, token, REPO, 1, posted["id"]) == []


def test_round_count_and_latest_verdict_from_local_reviews(solo):
    services, _project, _repo_id, token, _base, _head = solo
    _create(solo)
    reviewer_token = services.apps["reviewer"].installation_token(-3).token
    first = _post(solo, "COMMENT", "Review context", token=reviewer_token)
    latest = _post(solo, "REQUEST_CHANGES", "Second finding", token=reviewer_token)

    found = pulls.reviews(services.github, token, REPO, 1)

    assert found == [first, latest]
    assert rc.reviewer_review_count(found, "autop-reviewer[bot]") == 2
    verdict = rc.latest_reviewer_verdict(found, "autop-reviewer[bot]", None)
    assert verdict is not None
    assert verdict.findings == "Second finding"
    assert reads.latest_reviewer_feedback(found, "autop-reviewer[bot]") == latest


def test_conversation_comment_by_id(solo):
    services, _project, _repo_id, token, _base, _head = solo
    _create(solo)
    posted = pulls.post_comment(services.github, token, REPO, 1, "A local note")

    found = pulls.issue_comment(services.github, token, REPO, posted["id"])

    assert found["body"] == "A local note"
    assert found["user"] == {"login": "autop-atc[bot]"}


def test_threads_are_an_empty_valid_set(solo):
    services, _project, _repo_id, token, _base, _head = solo
    _create(solo)

    assert threads.review_thread_details(services.github, token, REPO, 1) == []
    assert threads.pr_conversation(services.github, token, REPO, 1) == {
        "title": "Change",
        "body": "Body",
        "comments": [],
    }
    with pytest.raises(GitHubError) as missing:
        pulls.review_comment(services.github, token, REPO, 99)
    assert missing.value.status == 404


def test_write_access_only_for_the_operator(solo):
    services, _project, _repo_id, token, _base, _head = solo

    assert reads.has_write_access(services.github, token, REPO, "Operator")
    assert not reads.has_write_access(services.github, token, REPO, "someone-else")


def test_checks_do_not_hold_a_review(solo):
    services, _project, _repo_id, token, _base, head = solo
    _create(solo)

    assert reads.checks_state(services.github, token, REPO, 1, head) == "empty"
    assert pulls.failing_checks(services.github, token, REPO, head) == ""


def test_pushed_only_by_requires_every_forward_commit_to_be_coder_proven(solo, db):
    services, project, repo_id, token, base, head = solo
    _record_pushes(db, project, repo_id, "work", head)

    assert reads.pushed_only_by(
        services.github,
        token,
        REPO,
        "work",
        since=base,
        head=head,
        actor="autop-coder[bot]",
    )


def test_pushed_only_by_refuses_an_unproven_foreign_commit(solo, db):
    services, project, repo_id, token, base, _head = solo
    worktree = os.path.dirname(gitops._directory(services.github, REPO))
    _git(worktree, "commit", "--allow-empty", "-q", "-m", "coder change")
    coder_head = _git(worktree, "rev-parse", "HEAD")
    _record_pushes(db, project, repo_id, "work", coder_head)

    assert not reads.pushed_only_by(
        services.github,
        token,
        REPO,
        "work",
        since=base,
        head=coder_head,
        actor="autop-coder[bot]",
    )


def test_pushed_only_by_refuses_a_rewound_branch(solo, db):
    services, project, repo_id, token, base, old_head = solo
    worktree = os.path.dirname(gitops._directory(services.github, REPO))
    _git(worktree, "reset", "--hard", "-q", base)
    _record_pushes(db, project, repo_id, "work", base)

    assert not reads.pushed_only_by(
        services.github,
        token,
        REPO,
        "work",
        since=old_head,
        head=base,
        actor="autop-coder[bot]",
    )


def test_address_review_builder_reads_local_findings(solo):
    services, project, repo_id, _token, _base, _head = solo
    _create(solo)
    reviewer_token = services.apps["reviewer"].installation_token(-3).token
    posted = _post(
        solo,
        "REQUEST_CHANGES",
        "The local review body must be forwarded unchanged.",
        token=reviewer_token,
    )

    job = pr_jobs.build_address_review_job(
        services, project, repo_id, 1, review_id=posted["id"]
    )

    assert (
        job.packet["feedback"] == "The local review body must be forwarded unchanged."
    )
    assert job.packet["review_id"] == posted["id"]
