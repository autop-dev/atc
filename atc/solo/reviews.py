"""Local review and review-adjacent reads."""

from __future__ import annotations

from typing import Any

from atc.github.client import GitHubError, GitHubUnavailable
from atc.redact import redact_text
from atc.solo import events, gitops, gitread
from atc.solo.issues import _actor, _repo
from atc.solo.ops import op
from atc.solo.pulls import _payload

_STATES = {
    "APPROVE": "APPROVED",
    "REQUEST_CHANGES": "CHANGES_REQUESTED",
    "COMMENT": "COMMENTED",
}


def _review(row: Any, repo: str, number: int) -> dict[str, Any]:
    return {
        "id": row["id"],
        "state": row["state"],
        "body": row["body"],
        "commit_id": row["commit_id"],
        "user": {"login": row["author"]},
        "submitted_at": row["submitted_at"].isoformat(),
        "html_url": f"https://solo.invalid/{repo}/pull/{number}#pullrequestreview-{row['id']}",
    }


def _one(conn: Any, repo_id: int, number: int, review_id: int) -> Any:
    row = conn.execute(
        "SELECT id, state, body, commit_id, author, submitted_at "
        "FROM forge_reviews WHERE repo_id = %s AND number = %s AND id = %s",
        (repo_id, number, review_id),
    ).fetchone()
    if row is None:
        raise GitHubError(404, "GET /repos/{repo}/pulls/{number}/reviews/{id}")
    return row


@op("pulls.post_review")
def post_review(forge, client, token, repo, number, *, commit_id, event, body):
    state = _STATES.get(str(event).upper())
    if state is None:
        raise GitHubError(422, "POST /repos/{repo}/pulls/{number}/reviews")
    with forge.db.transaction() as conn:
        repo_id = _repo(conn, repo)
        pull = _payload(conn, repo_id, repo, number, lock=True)
        actor = _actor(forge, token)
        row = conn.execute(
            "INSERT INTO forge_reviews "
            "(repo_id, number, state, body, commit_id, author) "
            "VALUES (%s, %s, %s, %s, %s, %s) "
            "RETURNING id, state, body, commit_id, author, submitted_at",
            (
                repo_id,
                number,
                state,
                redact_text(body, max_len=len(body) + 1),
                commit_id,
                actor,
            ),
        ).fetchone()
        posted = _review(row, repo, number)
        payload = events.review_payload(posted, pull, actor)
        events.record(conn, repo_id, "pull_request_review", "submitted", payload)
        return posted


@op("pulls.reviews")
def reviews(forge, client, token, repo, number):
    with forge.db.transaction() as conn:
        repo_id = _repo(conn, repo)
        _payload(conn, repo_id, repo, number)
        rows = conn.execute(
            "SELECT id, state, body, commit_id, author, submitted_at "
            "FROM forge_reviews WHERE repo_id = %s AND number = %s ORDER BY id",
            (repo_id, number),
        ).fetchall()
        return [_review(row, repo, number) for row in rows]


@op("pulls.review")
def review(forge, client, token, repo, number, review_id):
    with forge.db.transaction() as conn:
        repo_id = _repo(conn, repo)
        return _review(_one(conn, repo_id, number, review_id), repo, number)


@op("pulls.review_comments")
def review_comments(forge, client, token, repo, number, review_id):
    review(forge, client, token, repo, number, review_id)
    return []


@op("pulls.review_comment")
def review_comment(forge, client, token, repo, comment_id):
    raise GitHubError(404, "GET /repos/{repo}/pulls/comments/{id}")


@op("threads.review_thread_details")
def review_thread_details(forge, client, token, repo, number):
    with forge.db.transaction() as conn:
        _payload(conn, _repo(conn, repo), repo, number)
    return []


@op("reads.has_write_access")
def has_write_access(forge, client, token, repo, login, *, strict=False):
    del token, strict
    with forge.db.transaction() as conn:
        _repo(conn, repo)
    return login.strip().lower() == forge.solo_user.strip().lower()


@op("reads.checks_state")
def checks_state(forge, client, token, repo, pr, head_sha):
    del token, head_sha
    with forge.db.transaction() as conn:
        _payload(conn, _repo(conn, repo), repo, pr)
    return "empty"


@op("pulls.failing_checks")
def failing_checks(forge, client, token, repo, sha):
    del token, sha
    with forge.db.transaction() as conn:
        _repo(conn, repo)
    return ""


@op("reads.pushed_only_by")
def pushed_only_by(forge, client, token, repo, branch, *, since, head, actor):
    del token
    if actor.strip().lower() != "autop-coder[bot]":
        return False
    since, head = since.lower(), head.lower()
    try:
        directory = gitops._directory(forge, repo)
        if gitops._branch_sha(forge, repo, branch).lower() != head:
            return False
        merge_base = gitread.run(directory, "merge-base", since, head).decode().strip()
        if merge_base.lower() != since:
            return False
        pushed = (
            gitread.run(directory, "rev-list", "--reverse", f"{since}..{head}")
            .decode()
            .splitlines()
        )
    except GitHubUnavailable:
        raise
    except GitHubError:
        return False
    if not pushed:
        return False
    with forge.db.transaction() as conn:
        repo_id = _repo(conn, repo)
        rows = conn.execute(
            "SELECT lower(head_sha) AS head_sha FROM pushed_branch_heads "
            "WHERE repo_id = %s AND branch = %s AND lower(head_sha) = ANY(%s)",
            (repo_id, branch, pushed),
        ).fetchall()
    proven = {str(row["head_sha"]) for row in rows}
    return all(commit.lower() in proven for commit in pushed)
