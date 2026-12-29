"""Review threads and the PR conversation, for a coder mention's context.

Ported from dispatcher.py @48839d0 `review_thread_details` (4951, with its two
GraphQL queries) and `pr_conversation` (5184), read as Autop ATC through the
client instead of `gh`. The contract is the core's: complete, strictly
validated data or `None` — a partial or malformed page must not make a coder
act confidently on incomplete context; callers render `None` as
"(unavailable — read with gh)".
"""

from __future__ import annotations

import logging
from typing import Any

from atc.github import pulls
from atc.github.client import GitHubClient, GitHubError
from atc.github.dispatch import local

log = logging.getLogger("atc.github.threads")

_DETAILS = """
query ReviewThreadDetails(
  $owner: String!, $name: String!, $number: Int!, $after: String
) {
  repository(owner: $owner, name: $name) {
    pullRequest(number: $number) {
      reviewThreads(first: 100, after: $after) {
        nodes {
          id isResolved path line startLine originalLine originalStartLine diffSide
          comments(first: 100) {
            nodes { author { login } body diffHunk createdAt }
            pageInfo { hasNextPage endCursor }
          }
        }
        pageInfo { hasNextPage endCursor }
      }
    }
  }
}
""".strip()

_COMMENTS = """
query ReviewThreadComments($thread: ID!, $after: String) {
  node(id: $thread) {
    ... on PullRequestReviewThread {
      comments(first: 100, after: $after) {
        nodes { author { login } body diffHunk createdAt }
        pageInfo { hasNextPage endCursor }
      }
    }
  }
}
""".strip()


def _int_or_none(value: Any) -> bool:
    return value is None or (isinstance(value, int) and not isinstance(value, bool))


def _comment_page(page: Any):
    if not isinstance(page, dict):
        return None
    nodes, info = page.get("nodes"), page.get("pageInfo")
    if not isinstance(nodes, list) or not isinstance(info, dict):
        return None
    parsed = []
    for c in nodes:
        if not isinstance(c, dict):
            return None
        author = c.get("author")
        login = author.get("login") if isinstance(author, dict) else None
        body, created, hunk = c.get("body"), c.get("createdAt"), c.get("diffHunk")
        if not (
            isinstance(login, str)
            and login
            and isinstance(body, str)
            and isinstance(created, str)
            and isinstance(hunk, str)
        ):
            return None
        parsed.append(
            {"author": login, "body": body, "created_at": created, "hunk": hunk}
        )
    return parsed, info


@local
def review_thread_details(
    client: GitHubClient, token: str, repo: str, number: int
) -> list[dict[str, Any]] | None:
    owner, _, name = repo.partition("/")
    after = None
    details: list[dict[str, Any]] = []
    try:
        for _page in range(100):
            data = client.graphql(
                _DETAILS,
                {"owner": owner, "name": name, "number": int(number), "after": after},
                bearer=token,
                what="reviewThreads",
            )
            page = (((data.get("repository") or {}).get("pullRequest")) or {}).get(
                "reviewThreads"
            )
            if not isinstance(page, dict):
                return None
            nodes, info = page.get("nodes"), page.get("pageInfo")
            if not isinstance(nodes, list) or not isinstance(info, dict):
                return None
            for t in nodes:
                if not isinstance(t, dict):
                    return None
                tid, path, side = t.get("id"), t.get("path"), t.get("diffSide")
                if (
                    not isinstance(tid, str)
                    or not tid
                    or len(tid) > 200
                    or not isinstance(t.get("isResolved"), bool)
                    or not isinstance(path, str)
                    or not path
                    or not all(
                        _int_or_none(t.get(k))
                        for k in (
                            "line",
                            "startLine",
                            "originalLine",
                            "originalStartLine",
                        )
                    )
                    or (side is not None and not isinstance(side, str))
                ):
                    return None
                parsed = _comment_page(t.get("comments"))
                if parsed is None:
                    return None
                comments, cinfo = parsed
                for _cpage in range(99):
                    if cinfo.get("hasNextPage") is not True:
                        break
                    cursor = cinfo.get("endCursor")
                    if not isinstance(cursor, str) or not cursor:
                        return None
                    more = client.graphql(
                        _COMMENTS,
                        {"thread": tid, "after": cursor},
                        bearer=token,
                        what="reviewThread.comments",
                    )
                    parsed = _comment_page((more.get("node") or {}).get("comments"))
                    if parsed is None:
                        return None
                    page_comments, cinfo = parsed
                    comments.extend(page_comments)
                else:
                    if cinfo.get("hasNextPage") is True:
                        return None
                line = (
                    t.get("line")
                    if t.get("line") is not None
                    else t.get("originalLine")
                )
                start = (
                    t.get("startLine")
                    if t.get("startLine") is not None
                    else t.get("originalStartLine")
                )
                details.append(
                    {
                        "id": tid,
                        "resolved": t["isResolved"],
                        "path": path,
                        "line": line,
                        "start_line": start,
                        "side": side,
                        "hunk": next((c["hunk"] for c in comments if c["hunk"]), ""),
                        "comments": [
                            {k: c[k] for k in ("author", "body", "created_at")}
                            for c in comments
                        ],
                    }
                )
            if info.get("hasNextPage") is not True:
                return details
            after = info.get("endCursor")
            if not isinstance(after, str) or not after:
                return None
    except GitHubError as exc:
        log.warning(
            "mention context %s#%s: thread lookup failed: %s", repo, number, exc
        )
        return None
    return None  # more than 100 pages


def pr_conversation(
    client: GitHubClient, token: str, repo: str, number: int
) -> dict[str, Any] | None:
    """PR title, body and conversation, or None on any failure."""
    try:
        pull = pulls.pull(client, token, repo, number)
        raw = pulls.issue_comments(client, token, repo, number)
    except GitHubError as exc:
        log.warning(
            "mention context %s#%s: conversation lookup failed: %s", repo, number, exc
        )
        return None
    return _conversation(pull.get("title"), pull.get("body") or "", raw)


def issue_conversation(
    client: GitHubClient,
    token: str,
    repo: str,
    number: int,
    issue: dict[str, Any],
) -> dict[str, Any] | None:
    """A plain issue's title, body and conversation (core f10f526
    `issue_conversation`), or None on any failure. The caller already read
    the issue itself (`issue`); only its comments are read here."""
    try:
        raw = pulls.issue_comments(client, token, repo, number)
    except GitHubError as exc:
        log.warning("mention context %s#%s: issue lookup failed: %s", repo, number, exc)
        return None
    return _conversation(issue.get("title"), issue.get("body") or "", raw)


def _conversation(title: Any, body: Any, raw: Any) -> dict[str, Any] | None:
    """The mention context's normalised shape; any malformed item makes the
    whole read unusable (the core's fail-closed parse)."""
    if not isinstance(title, str) or not isinstance(body, str):
        return None
    if not isinstance(raw, list):
        return None
    comments = []
    for c in raw:
        login = (c.get("user") or {}).get("login") if isinstance(c, dict) else None
        if not (
            isinstance(c, dict)
            and c.get("id") is not None
            and isinstance(login, str)
            and login
            and isinstance(c.get("body"), str)
            and isinstance(c.get("created_at"), str)
        ):
            return None
        comments.append(
            {
                "id": str(c["id"]),
                "author": login,
                "body": c["body"],
                "created_at": c["created_at"],
            }
        )
    return {"title": title, "body": body, "comments": comments}
