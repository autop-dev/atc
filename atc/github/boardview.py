"""A read-only view of a project's organisation board for the console.

The sweep's reads (`atc.github.board`) fetch only what the rules need and
refuse a partial board; the console wants the opposite trade-off: titles,
Status, Priority and links for display, bounded so one page view can never
spend more than `MAX_PAGES` GraphQL calls. A board larger than that is shown
truncated and says so.

Rooted at `organization(login:)` like every board read (D-B), with an ATC-App
installation token for the project's organisation. GitHub text (titles) is
returned as data; the console renders it as text. Links are only passed
through when they point at the configured GitHub web host, so a hostile value
can never become a `javascript:` or off-site link.
"""

from __future__ import annotations

from typing import Any

from atc.github.client import GitHubClient

MAX_PAGES = 5  # 500 cards

BOARD_VIEW_QUERY = """
query BoardView($owner: String!, $number: Int!, $cursor: String) {
  organization(login: $owner) {
    projectV2(number: $number) {
      title
      url
      closed
      items(first: 100, after: $cursor) {
        totalCount
        pageInfo { hasNextPage endCursor }
        nodes {
          id
          isArchived
          type
          status: fieldValueByName(name: "Status") {
            ... on ProjectV2ItemFieldSingleSelectValue { name }
          }
          priority: fieldValueByName(name: "Priority") {
            ... on ProjectV2ItemFieldSingleSelectValue { name }
          }
          content {
            ... on Issue { number title url state repository { nameWithOwner } }
            ... on PullRequest {
              number title url state repository { nameWithOwner }
            }
            ... on DraftIssue { title }
          }
        }
      }
    }
  }
}
""".strip()


class BoardViewError(RuntimeError):
    """The board is not visible to Autop ATC (message names no token)."""


def _link(value: Any, web: str) -> str | None:
    if isinstance(value, str) and value.startswith(web.rstrip("/") + "/"):
        return value
    return None


def _field(node: dict[str, Any], name: str) -> str:
    value = node.get(name)
    if isinstance(value, dict) and isinstance(value.get("name"), str):
        return value["name"]
    return ""


def _card(node: dict[str, Any], web: str) -> dict[str, Any] | None:
    if not isinstance(node, dict) or node.get("isArchived"):
        return None
    content = node.get("content") or {}
    kind = str(node.get("type") or "")
    repo = (content.get("repository") or {}).get("nameWithOwner")
    number = content.get("number")
    return {
        "id": str(node.get("id") or ""),
        "type": kind,
        "title": str(content.get("title") or "")[:300],
        "repo": repo if isinstance(repo, str) else None,
        "number": number if isinstance(number, int) else None,
        "state": str(content.get("state") or ""),
        "url": _link(content.get("url"), web),
        "status": _field(node, "status"),
        "priority": _field(node, "priority"),
    }


def read(
    client: GitHubClient, token: str, org: str, number: int, *, web: str
) -> dict[str, Any]:
    """Cards in board order (archived items skipped), at most `MAX_PAGES`."""
    cards: list[dict[str, Any]] = []
    cursor: str | None = None
    title, url, total, closed = "", None, 0, False
    truncated = False
    for page_no in range(MAX_PAGES):
        data = client.graphql(
            BOARD_VIEW_QUERY,
            {"owner": org, "number": int(number), "cursor": cursor},
            bearer=token,
            what="board view",
        )
        project = (data.get("organization") or {}).get("projectV2")
        if not isinstance(project, dict):
            raise BoardViewError(f"board {org}#{number} is not visible to Autop ATC")
        items = project.get("items") or {}
        if page_no == 0:
            title = str(project.get("title") or "")
            url = _link(project.get("url"), web)
            closed = bool(project.get("closed"))
            total = int(items.get("totalCount") or 0)
        for node in items.get("nodes") or []:
            card = _card(node, web)
            if card is not None:
                cards.append(card)
        page = items.get("pageInfo") or {}
        cursor = page.get("endCursor")
        if not page.get("hasNextPage") or not isinstance(cursor, str):
            break
    else:
        truncated = True
    return {
        "title": title,
        "url": url,
        "closed": closed,
        "total": total,
        "truncated": truncated,
        "cards": cards,
    }
