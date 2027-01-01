"""Create Solo tasks and read their state and linked changes."""

from typing import Any

from atc.db import NotFound, Rejected
from atc.solo import issues

MAX_TITLE_LENGTH = 256
MAX_BODY_BYTES = 65_536


def create(
    conn: Any, repo_id: int, actor: str, title: str, body: str
) -> dict[str, Any]:
    if len(title) > MAX_TITLE_LENGTH:
        raise Rejected("invalid task request")
    try:
        title.encode("utf-8")
        if len(body.encode("utf-8")) > MAX_BODY_BYTES:
            raise Rejected("task body exceeds 65,536 bytes")
    except UnicodeEncodeError:
        raise Rejected("invalid UTF-8 task text") from None
    if "\0" in title or "\0" in body:
        raise Rejected("task text contains a null character")
    return issues.create_issue_in(conn, repo_id, actor, title, body, ["autop", "P0"])


def approved_sha(conn: Any, repo_id: int, pull: dict[str, Any]) -> str | None:
    review = conn.execute(
        "SELECT state, commit_id FROM forge_reviews "
        "WHERE repo_id = %s AND number = %s AND author = 'autop-reviewer[bot]' "
        "ORDER BY id DESC LIMIT 1",
        (repo_id, pull["number"]),
    ).fetchone()
    head = pull["head_sha"]
    if review and review["state"] == "APPROVED" and review["commit_id"] == head:
        return head
    return None


def state(conn: Any, repo_id: int, number: int) -> dict[str, Any]:
    task = conn.execute(
        """
        SELECT number, title, body, state,
               ARRAY(SELECT name FROM forge_labels
                     WHERE repo_id = i.repo_id AND number = i.number
                     ORDER BY name) AS labels
        FROM forge_items i WHERE repo_id = %s AND number = %s AND kind = 'issue'
        """,
        (repo_id, number),
    ).fetchone()
    if task is None:
        raise NotFound("task does not exist")

    # Keep the selected head stable across the review reads. Review writers
    # and head observation both take a conflicting lock on the change.
    change = conn.execute(
        """
        SELECT p.number, p.head_ref AS branch, p.base_ref AS base,
               p.head_sha, p.draft, p.state
        FROM forge_links l
        JOIN forge_items p ON p.repo_id = l.repo_id AND p.number = l.pull
        WHERE l.repo_id = %s AND l.issue = %s AND p.kind = 'pull'
        ORDER BY (p.state = 'open') DESC, p.number DESC LIMIT 1 FOR SHARE OF p
        """,
        (repo_id, number),
    ).fetchone()
    reviews, approved = [], None
    if change is not None:
        reviews = conn.execute(
            "SELECT id, author, state, commit_id, submitted_at FROM forge_reviews "
            "WHERE repo_id = %s AND number = %s ORDER BY id",
            (repo_id, change["number"]),
        ).fetchall()
        for review in reviews:
            review["submitted_at"] = review["submitted_at"].isoformat()
        approved = approved_sha(conn, repo_id, change)
    return {
        "task": task,
        "change": change,
        "reviews": reviews,
        "approved_sha": approved,
    }
