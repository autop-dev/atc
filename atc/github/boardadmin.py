"""Create an organisation board with Autop's fields, and plan its repair (033).

The spike (spec 033 US1, DECISIONS.md F033-1) proved that an Autop ATC
installation token with the organisation *Projects* permission can run
`createProjectV2` on its organisation, `createProjectV2Field` and
`updateProjectV2Field`, and that `updateProjectV2Field` keeps an option's id
(and the values items hold) when the option is resent with that `id`.

* No rename (F033-4): `updateProjectV2Field` replaces the whole option list,
  so an extend resends every existing option with its own `id`, `name`,
  `color` and `description`, in its order, then appends the missing names.
  Nothing is renamed, deleted or reordered, no field but Status and Priority
  is touched, and Priority is created only when absent. A near match
  (`todo`) counts as missing `Todo`; the person decides about the old one.
* No read-back: Projects reads are eventually consistent with writes (the
  board spike), so a repair is planned from one read before writing and no
  step re-reads its own field write to decide the next one. A new board is
  read once after its creation (the spike's sequence); a step that fails is
  reported and the other steps still run, so health and repair finish it.

Every call carries an ATC installation token of the board's organisation.
"""

from __future__ import annotations

from typing import Any

from atc.github.board import BoardError
from atc.github.client import GitHubClient, GitHubError

REQUIRED_FIELDS: dict[str, tuple[str, ...]] = {
    "Status": ("Todo", "In Progress", "Ready for Review", "Blocked", "Done"),
    "Priority": ("P0", "P1", "P2", "P3"),
}
# Cosmetic, for the options the plane creates (F033-7); descriptions are "".
COLORS = {
    "Todo": "GRAY",
    "In Progress": "BLUE",
    "Ready for Review": "YELLOW",
    "Blocked": "RED",
    "Done": "GREEN",
    "P0": "RED",
    "P1": "ORANGE",
    "P2": "YELLOW",
    "P3": "GRAY",
}

ORG_ID_QUERY = """
query OrgNodeId($org: String!) { organization(login: $org) { id } }
""".strip()

_OPTIONS = "... on ProjectV2SingleSelectField { id name options { id name color description } }"
FIELDS_QUERY = f"""
query BoardFields($org: String!, $number: Int!) {{
  organization(login: $org) {{
    projectV2(number: $number) {{
      id title url closed
      fields(first: 100) {{
        nodes {{ {_OPTIONS} }}
        pageInfo {{ hasNextPage }}
      }}
    }}
  }}
}}
""".strip()

CREATE_BOARD = """
mutation CreateBoard($ownerId: ID!, $title: String!) {
  createProjectV2(input: {ownerId: $ownerId, title: $title}) {
    projectV2 { id number url title }
  }
}
""".strip()

CREATE_FIELD = """
mutation CreateBoardField($projectId: ID!, $name: String!,
    $options: [ProjectV2SingleSelectFieldOptionInput!]!) {
  createProjectV2Field(input: {projectId: $projectId, dataType: SINGLE_SELECT,
      name: $name, singleSelectOptions: $options}) {
    projectV2Field { ... on ProjectV2SingleSelectField { id } }
  }
}
""".strip()

UPDATE_FIELD = """
mutation UpdateBoardField($fieldId: ID!,
    $options: [ProjectV2SingleSelectFieldOptionInput!]!) {
  updateProjectV2Field(input: {fieldId: $fieldId, singleSelectOptions: $options}) {
    projectV2Field { ... on ProjectV2SingleSelectField { id } }
  }
}
""".strip()


class RepairError(BoardError):
    """A field mutation failed; `added` notes what was written before it."""

    def __init__(self, message: str, added: list[str]) -> None:
        super().__init__(message)
        self.added = added


def org_node_id(client: GitHubClient, token: str, login: str) -> str:
    data = client.graphql(
        ORG_ID_QUERY, {"org": login}, bearer=token, what="organization.id"
    )
    node_id = (data.get("organization") or {}).get("id")
    if not node_id:
        raise BoardError(f"organisation {login} not visible to Autop ATC")
    return str(node_id)


def _field(node: Any) -> dict[str, Any] | None:
    """A single-select field, or None when absent (or of another type)."""
    if not isinstance(node, dict) or not node.get("id"):
        return None
    if not isinstance(node.get("options"), list):
        # Planned as empty, an extend would resend no ids and replace them.
        raise BoardError("board fields unparseable: options not read")
    options = []
    for o in node["options"]:
        # An extend resends every option as read: one it cannot resend
        # exactly would be deleted or changed, so the read is refused.
        if not isinstance(o, dict) or not all(
            o.get(k) for k in ("id", "name", "color")
        ):
            raise BoardError("board fields unparseable: malformed option")
        options.append({k: o[k] for k in ("id", "name", "color")})
        options[-1]["description"] = o.get("description") or ""
    return {"id": node["id"], "options": options}


def fields(client: GitHubClient, token: str, org: str, number: int) -> dict[str, Any]:
    """The board's id, title, url, closed flag and its two Autop fields."""
    data = client.graphql(
        FIELDS_QUERY,
        {"org": org, "number": int(number)},
        bearer=token,
        what="organization.projectV2 fields",
    )
    board = (data.get("organization") or {}).get("projectV2")
    if not isinstance(board, dict) or not board.get("id"):
        raise BoardError(f"board {org}#{number} not found")
    # Looking up an absent field by name returns GraphQL NOT_FOUND for an
    # accessible board. Never create fields from an incomplete enumeration.
    connection = board.get("fields") or {}
    nodes = connection.get("nodes")
    if (
        not isinstance(nodes, list)
        or (connection.get("pageInfo") or {}).get("hasNextPage") is not False
        or any(not isinstance(node, dict) for node in nodes)
    ):
        raise BoardError("board fields unparseable: complete field list not read")
    named = {node.get("name"): node for node in nodes}
    return {
        "project_id": board["id"],
        "title": board.get("title") or "",
        "url": board.get("url") or "",
        "closed": bool(board.get("closed")),
        "status": _field(named.get("Status")),
        "priority": _field(named.get("Priority")),
    }


def health(f: dict[str, Any]) -> dict[str, Any]:
    """Per required field: present, and the required names it lacks."""
    report = {}
    for name, required in REQUIRED_FIELDS.items():
        field = f[name.lower()]
        have = {o["name"] for o in field["options"]} if field else set()
        report[name] = {
            "present": field is not None,
            "missing": [n for n in required if n not in have],
        }
    ready = not f["closed"] and not any(r["missing"] for r in report.values())
    return {"ready": ready, "closed": f["closed"], "fields": report}


def _new_option(name: str) -> dict[str, str]:
    return {"name": name, "color": COLORS.get(name, "GRAY"), "description": ""}


def plan_repair(f: dict[str, Any]) -> list[tuple]:
    """`("create", name, [names])` for an absent field; `("extend", name,
    field_id, existing options with ids + new options)` for one lacking
    names. Empty when nothing is missing."""
    plan: list[tuple] = []
    for name, report in health(f)["fields"].items():
        if not report["present"]:
            plan.append(("create", name, list(report["missing"])))
        elif report["missing"]:
            field = f[name.lower()]
            existing = [dict(o) for o in field["options"]]
            new = [_new_option(n) for n in report["missing"]]
            plan.append(("extend", name, field["id"], existing + new))
    return plan


def plan_options(plan: list[tuple]) -> dict[str, list[str]]:
    """Per field the plan writes, the option names it adds."""
    return {
        step[1]: list(step[2])
        if step[0] == "create"
        else [o["name"] for o in step[3] if "id" not in o]
        for step in plan
    }


def _written(data: dict[str, Any], mutation: str, expected: str | None) -> None:
    """Refuse an answer that does not confirm the field write."""
    field = (data.get(mutation) or {}).get("projectV2Field") or {}
    if not field.get("id") or (expected and field["id"] != expected):
        raise BoardError(f"{mutation} answered without the field")


def apply_repair(
    client: GitHubClient, token: str, project_id: str, plan: list[tuple]
) -> list[str]:
    """Run the plan's mutations in order; one note per step written. A
    failed step does not stop the next; `RepairError` names each failure."""
    notes: list[str] = []
    failed: list[str] = []
    for step in plan:
        try:
            if step[0] == "create":
                _, name, names = step
                data = client.graphql(
                    CREATE_FIELD,
                    {
                        "projectId": project_id,
                        "name": name,
                        "options": [_new_option(n) for n in names],
                    },
                    bearer=token,
                    what=f"createProjectV2Field {name}",
                )
                _written(data, "createProjectV2Field", None)
                notes.append(f"{name}: created {', '.join(names)}")
            else:
                _, name, field_id, options = step
                data = client.graphql(
                    UPDATE_FIELD,
                    {"fieldId": field_id, "options": options},
                    bearer=token,
                    what=f"updateProjectV2Field {name}",
                )
                _written(data, "updateProjectV2Field", field_id)
                added = [o["name"] for o in options if "id" not in o]
                notes.append(f"{name}: " + ", ".join(f"+{n}" for n in added))
        except (GitHubError, BoardError) as exc:
            failed.append(f"{step[1]} field write failed: {exc}")
    if failed:
        raise RepairError("; ".join(failed), notes)
    return notes


def create_board(
    client: GitHubClient, token: str, owner_id: str, title: str
) -> dict[str, Any]:
    """A new board owned by the organisation `owner_id`."""
    data = client.graphql(
        CREATE_BOARD,
        {"ownerId": owner_id, "title": title},
        bearer=token,
        what="createProjectV2",
    )
    board = (data.get("createProjectV2") or {}).get("projectV2") or {}
    lacking = [k for k in ("id", "number", "url", "title") if not board.get(k)]
    if lacking:
        # Name a board that exists, so the person does not create another.
        made = f" (board #{board['number']})" if board.get("number") else ""
        raise BoardError(
            f"createProjectV2 answered without the board's {', '.join(lacking)}{made}"
        )
    return {
        "id": board["id"],
        "number": int(board["number"]),
        "url": board["url"],
        "title": board["title"],
    }


def ensure_fields(client: GitHubClient, token: str, org: str, number: int) -> list[str]:
    """Read the board's fields once and add what Autop needs."""
    f = fields(client, token, org, number)
    return apply_repair(client, token, f["project_id"], plan_repair(f))
