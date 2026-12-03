"""The organisation-owned Projects v2 board, read and written as Autop ATC.

Ported from boardsweep.py @48839d0: `_BOARD_META_QUERY` / `_board_meta`
(296, 616), `_BOARD_ITEMS_QUERY` / `_item_list` (326, 519) and the Status
write of `Fx.set_status` (`gh project item-edit` → the GraphQL mutation the
board spike proved, DECISIONS.md "Board spike — PASSED"). Differences:

* Queries are rooted at `organization(login:)`, never `repositoryOwner`: a
  project's board is organisation-owned by construction (D-B), so the `User`
  branch of the core's queries is dropped rather than left reachable.
* No `gh` subprocess and no PAT: every call carries an ATC-App installation
  token for the project's organisation (the *Projects* permission).

The completeness guard is the core's: the item listing counts every node
(archived, drafts, PRs included) against `totalCount` and refuses a partial
board — acting on a partial board is forbidden. Reads are eventually
consistent with writes (spike finding): callers never read back their own
write to decide the next step.
"""

from __future__ import annotations

from typing import Any

from atc.github.client import GitHubClient

BOARD_META_QUERY = """
query BoardMeta($owner: String!, $number: Int!) {
  organization(login: $owner) {
    projectV2(number: $number) {
      id
      status: field(name: "Status") {
        ... on ProjectV2SingleSelectField { id options { id name } }
      }
      priority: field(name: "Priority") {
        ... on ProjectV2SingleSelectField { id options { id name } }
      }
    }
  }
  rateLimit { cost remaining resetAt }
}
""".strip()

BOARD_ITEMS_QUERY = """
query BoardItems($owner: String!, $number: Int!, $cursor: String) {
  organization(login: $owner) {
    projectV2(number: $number) {
      items(first: 100, after: $cursor, archivedStates: [ARCHIVED, NOT_ARCHIVED]) {
        totalCount
        pageInfo { hasNextPage endCursor }
        nodes {
          id
          isArchived
          type
          fieldValueByName(name: "Status") {
            ... on ProjectV2ItemFieldSingleSelectValue { name }
          }
          content {
            ... on Issue { number repository { nameWithOwner } }
          }
        }
      }
    }
  }
  rateLimit { cost remaining resetAt }
}
""".strip()

SET_FIELD_MUTATION = """
mutation SetField($p: ID!, $i: ID!, $f: ID!, $o: String!) {
  updateProjectV2ItemFieldValue(input: {projectId: $p, itemId: $i, fieldId: $f,
    value: {singleSelectOptionId: $o}}) { projectV2Item { id } }
}
""".strip()

ADD_ITEM_MUTATION = """
mutation AddItem($p: ID!, $c: ID!) {
  addProjectV2ItemById(input: {projectId: $p, contentId: $c}) {
    item {
      id
      fieldValueByName(name: "Status") {
        ... on ProjectV2ItemFieldSingleSelectValue { name }
      }
    }
  }
}
""".strip()

DELETE_ITEM_MUTATION = """
mutation DeleteItem($p: ID!, $i: ID!) {
  deleteProjectV2Item(input: {projectId: $p, itemId: $i}) {
    deletedItemId
  }
}
""".strip()


ISSUE_PROJECT_ITEMS_QUERY = """
query IssueProjectItems(
  $owner: String!, $name: String!, $number: Int!, $cursor: String
) {
  repository(owner: $owner, name: $name) {
    issue(number: $number) {
      id
      projectItems(first: 50, after: $cursor) {
        pageInfo { hasNextPage endCursor }
        nodes {
          id
          project { id }
          fieldValueByName(name: "Status") {
            ... on ProjectV2ItemFieldSingleSelectValue { name }
          }
        }
      }
    }
  }
}
""".strip()


ITEM_STATUS_QUERY = """
query BoardItemStatus($i: ID!) {
  node(id: $i) {
    ... on ProjectV2Item {
      id
      project { id }
      fieldValueByName(name: "Status") {
        ... on ProjectV2ItemFieldSingleSelectValue { name }
      }
    }
  }
}
""".strip()


class BoardError(RuntimeError):
    """The board could not be read completely or has no Status field. The
    message names the board and the defect, never a token."""


def _rate(data: dict[str, Any]) -> tuple[int, int | None]:
    rate = data.get("rateLimit") or {}
    try:
        cost = int(rate.get("cost") or 0)
    except (TypeError, ValueError):
        cost = 0
    remaining = rate.get("remaining")
    return cost, int(remaining) if isinstance(remaining, int) else None


def meta(client: GitHubClient, token: str, org: str, number: int) -> dict[str, Any]:
    """Project id and the Status/Priority fields with option ids."""
    data = client.graphql(
        BOARD_META_QUERY,
        {"owner": org, "number": int(number)},
        bearer=token,
        what="board meta",
    )
    project = (data.get("organization") or {}).get("projectV2")
    if not project:
        raise BoardError(f"board meta fetch failed: board {org}#{number} not found")
    status = project.get("status") or {}
    if not isinstance(status, dict) or not status.get("id"):
        raise BoardError(
            f"board {org}#{number} has no Status field — saw no matching field"
        )
    options = status.get("options") or []
    if not isinstance(options, list):
        raise BoardError("board meta unparseable: malformed Status options")
    priority = project.get("priority") or {}
    priority_field = priority.get("id") if isinstance(priority, dict) else None
    priority_options = (
        priority.get("options") or [] if isinstance(priority, dict) else []
    )
    cost, remaining = _rate(data)
    if not project.get("id"):
        raise BoardError("board meta unparseable: missing project id")
    return {
        "project_id": project["id"],
        "status_field": status["id"],
        "status_options": {
            o["name"]: o["id"]
            for o in options
            if isinstance(o, dict) and isinstance(o.get("name"), str) and o.get("id")
        },
        "priority_field": priority_field if isinstance(priority_field, str) else None,
        "priority_options": {
            o["name"]: o["id"]
            for o in priority_options
            if isinstance(o, dict)
            and isinstance(o.get("name"), str)
            and isinstance(o.get("id"), str)
        },
        "graphql_cost": cost,
        "graphql_remaining": remaining,
    }


def items(
    client: GitHubClient, token: str, org: str, number: int
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """All Issue cards (not archived) in board order, and read telemetry.

    Refuses a partial board: `totalCount` must match every node fetched and
    must not change between pages; ids and cursors must not repeat."""
    out: list[dict[str, Any]] = []
    cursor: str | None = None
    total: int | None = None
    seen_ids: set[str] = set()
    seen_cursors: set[str] = set()
    fetched = order = cost_sum = 0
    remaining: int | None = None
    while True:
        data = client.graphql(
            BOARD_ITEMS_QUERY,
            {"owner": org, "number": int(number), "cursor": cursor},
            bearer=token,
            what="board items",
        )
        project = (data.get("organization") or {}).get("projectV2")
        page_items = (project or {}).get("items") if isinstance(project, dict) else None
        if not isinstance(page_items, dict):
            raise BoardError(f"item-list failed: board {org}#{number} not found")
        try:
            page_total = int(page_items["totalCount"])
            nodes = page_items["nodes"]
            page = page_items["pageInfo"]
        except (KeyError, TypeError, ValueError) as exc:
            raise BoardError(f"item-list unparseable: {exc}") from exc
        if not isinstance(nodes, list) or not isinstance(page, dict):
            raise BoardError("item-list unparseable: malformed items page")
        if total is None:
            total = page_total
        elif total != page_total:
            raise BoardError(f"item-list totalCount changed: {total} → {page_total}")
        cost, remaining = _rate(data)
        cost_sum += cost
        fetched += len(nodes)
        for node in nodes:
            current = order
            order += 1
            if not isinstance(node, dict):
                continue
            card_id = node.get("id")
            if not isinstance(card_id, str) or not card_id:
                raise BoardError("item-list unparseable: item missing id")
            if card_id in seen_ids:
                raise BoardError(f"item-list failed: duplicate item id {card_id}")
            seen_ids.add(card_id)
            if node.get("isArchived") or node.get("type") != "ISSUE":
                continue
            content = node.get("content") or {}
            repository = (content.get("repository") or {}).get("nameWithOwner")
            issue = content.get("number")
            if not repository or not isinstance(issue, int):
                continue
            out.append(
                {
                    "card_id": card_id,
                    "status": (node.get("fieldValueByName") or {}).get("name") or "",
                    "repo": repository,
                    "number": issue,
                    "board_order": current,
                }
            )
        if not page.get("hasNextPage"):
            break
        cursor = page.get("endCursor")
        if not isinstance(cursor, str) or not cursor:
            raise BoardError("item-list unparseable: next page has no endCursor")
        if cursor in seen_cursors:
            raise BoardError("item-list unparseable: repeated endCursor")
        seen_cursors.add(cursor)
    if total is None or fetched != total:
        raise BoardError(
            f"item-list truncated: totalCount={total} items={fetched} — acting on "
            "a partial board is forbidden"
        )
    return out, {"graphql_cost": cost_sum, "graphql_remaining": remaining}


def set_single_select(
    client: GitHubClient,
    token: str,
    project_id: str,
    item_id: str,
    field_id: str,
    option_id: str,
) -> None:
    client.graphql(
        SET_FIELD_MUTATION,
        {"p": project_id, "i": item_id, "f": field_id, "o": option_id},
        bearer=token,
        what="updateProjectV2ItemFieldValue",
    )


def set_status(
    client: GitHubClient, token: str, board_meta: dict, item_id: str, status: str
) -> None:
    option = board_meta["status_options"].get(status)
    if not option:
        raise BoardError(f"board has no Status option {status!r}")
    set_single_select(
        client,
        token,
        board_meta["project_id"],
        item_id,
        board_meta["status_field"],
        option,
    )


def add_issue(
    client: GitHubClient, token: str, project_id: str, content_node_id: str
) -> str:
    """Add an issue's or a pull request's content node; returns the item id.
    Content already on the board answers its existing item (no duplicate).
    `items` lists Issue cards only, so a PR item never reaches a sweep."""
    return add_item(client, token, project_id, content_node_id)[0]


def add_item(
    client: GitHubClient, token: str, project_id: str, content_node_id: str
) -> tuple[str, str | None]:
    """`add_issue` with the Status the mutation answers for the item: a new
    item has none, so a Status there is an item already on the board."""
    data = client.graphql(
        ADD_ITEM_MUTATION,
        {"p": project_id, "c": content_node_id},
        bearer=token,
        what="addProjectV2ItemById",
    )
    item = (data.get("addProjectV2ItemById") or {}).get("item") or {}
    return str(item.get("id")), (item.get("fieldValueByName") or {}).get("name")


def delete_item(
    client: GitHubClient, token: str, project_id: str, item_id: str
) -> None:
    """Remove one suspect item before recreating its board membership."""
    data = client.graphql(
        DELETE_ITEM_MUTATION,
        {"p": project_id, "i": item_id},
        bearer=token,
        what="deleteProjectV2Item",
    )
    deleted = (data.get("deleteProjectV2Item") or {}).get("deletedItemId")
    if str(deleted or "") != item_id:
        raise BoardError("deleteProjectV2Item returned no deleted item")


def issue_board_item(
    client: GitHubClient, token: str, repo: str, number: int, project_node_id: str
) -> tuple[str, dict[str, Any] | None]:
    """The issue's node id and its card on the board `project_node_id` (None
    when it is not there) as `{"card_id", "status"}`, the status empty when
    the item has none: a read of the issue's own project items, never a
    board listing, paged until the board is found or every item was read.
    A missing issue or an unreadable page raises `BoardError`: membership is
    never concluded absent from a partial read."""
    owner, _, name = repo.partition("/")
    cursor: str | None = None
    seen_cursors: set[str] = set()
    while True:
        data = client.graphql(
            ISSUE_PROJECT_ITEMS_QUERY,
            {"owner": owner, "name": name, "number": int(number), "cursor": cursor},
            bearer=token,
            what="issue project items",
        )
        issue = (data.get("repository") or {}).get("issue")
        if not isinstance(issue, dict) or not issue.get("id"):
            raise BoardError(f"issue {repo}#{number} not found")
        items = issue.get("projectItems")
        nodes = items.get("nodes") if isinstance(items, dict) else None
        page = items.get("pageInfo") if isinstance(items, dict) else None
        if not isinstance(nodes, list) or not isinstance(page, dict):
            raise BoardError("issue project items unparseable: malformed page")
        more = page.get("hasNextPage")
        if not isinstance(more, bool):  # never read as the last page
            raise BoardError("issue project items unparseable: no hasNextPage")
        card = next(
            (
                {
                    "card_id": str(n["id"]),
                    "status": (n.get("fieldValueByName") or {}).get("name") or "",
                }
                for n in nodes
                if isinstance(n, dict)
                and n.get("id")
                and (n.get("project") or {}).get("id") == project_node_id
            ),
            None,
        )
        if card is not None or not more:
            return str(issue["id"]), card
        cursor = page.get("endCursor")
        if not isinstance(cursor, str) or not cursor or cursor in seen_cursors:
            raise BoardError("issue project items: bad page cursor")
        seen_cursors.add(cursor)


def item_status(
    client: GitHubClient, token: str, item_id: str, project_node_id: str
) -> str | None:
    """The current Status of the item `item_id` on the board
    `project_node_id`, read from the item node itself (empty when it has
    none); None when no such item is on that board."""
    data = client.graphql(
        ITEM_STATUS_QUERY, {"i": item_id}, bearer=token, what="board item status"
    )
    node = data.get("node")
    if not isinstance(node, dict) or not node.get("id"):
        return None
    if (node.get("project") or {}).get("id") != project_node_id:
        return None
    return (node.get("fieldValueByName") or {}).get("name") or ""


def card_for(
    cards: list[dict[str, Any]], repo: str, number: int
) -> dict[str, Any] | None:
    return next(
        (
            c
            for c in cards
            if c.get("repo") == repo and str(c.get("number")) == str(number)
        ),
        None,
    )


def place(
    client: GitHubClient,
    token: str,
    board_meta: dict,
    content_node_id: str,
    status: str,
) -> str:
    """Put an issue on the board (its existing item when already there) and
    set its Status on the item the mutation returned; returns the item id."""
    item = add_issue(client, token, board_meta["project_id"], content_node_id)
    if not item or item == "None":
        raise BoardError("addProjectV2ItemById returned no item")
    set_status(client, token, board_meta, item, status)
    return item
