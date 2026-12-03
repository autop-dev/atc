"""The fake GitHub's board provisioning endpoints (a mixin of `FakeGitHub`,
spec 033): the organisation node id, the Status/Priority fields read
(`boardadmin.FIELDS_QUERY`), `createProjectV2`, `createProjectV2Field` and
`updateProjectV2Field`.

As on github.com: a board is created only under the token's own
organisation; an option input needs `name`, `color` and `description`;
`updateProjectV2Field` replaces the option list, keeps the id of an option
sent with its `id` and refuses an id the field does not have. Every mutation
is recorded in `graphql_writes`; an op named in `fail_board_writes`
("create_board", "create_field", "update_field") answers a GraphQL error and
applies nothing; one in `hollow_board_writes` answers no error, no node and
applies nothing."""

from __future__ import annotations

from typing import Any

import httpx

WEB = "https://github.test"
DEFAULT_STATUS = ("Todo", "In Progress", "Done")  # a new board's Status


def _refused(kind: str = "NOT_FOUND") -> httpx.Response:
    return httpx.Response(
        200, json={"data": None, "errors": [{"type": kind, "message": kind}]}
    )


class BoardAdminEndpoints:
    # ── fixtures ─────────────────────────────────────────────────────────────

    def set_board_fields(
        self,
        org: str,
        number: int,
        status: list[str] | None = None,
        priority: list[str] | None = None,
    ) -> None:
        """Board `(org, number)`'s fields: None keeps the core's full option
        set, `[]` leaves the field absent."""
        node_id = self.boards[(org, number)]["id"]
        defaults = {
            "status": self.board_fields["status"],
            "priority": self.board_fields["priority"],
        }
        for key, names in (("status", status), ("priority", priority)):
            names = defaults[key] if names is None else names
            self.field_sets.setdefault((org, number), {})[key] = (
                {
                    "id": f"PVTSSF_{node_id}_{key}",
                    "options": [self._option(key, n, "GRAY", "") for n in names],
                }
                if names
                else None
            )

    def _option(self, key: str, name: str, color: str, description: str):
        return {
            "id": self._option_id(key, name),
            "name": name,
            "color": color,
            "description": description,
        }

    # ── routing ──────────────────────────────────────────────────────────────

    def _board_admin(self, bearer: str | None, body: dict[str, Any]):
        query = body.get("query", "")
        variables = body.get("variables") or {}
        inst = self._installation_for(bearer)
        if inst is None or inst.app != "atc":
            return _refused()
        org = inst.account["login"]
        if "query OrgNodeId" in query:
            if variables.get("org") != org:
                return _refused()
            return httpx.Response(
                200, json={"data": {"organization": {"id": f"O_{org}"}}}
            )
        if "query BoardFields" in query:
            return self._fields_read(org, variables, query)
        op = (
            "create_field"
            if "createProjectV2Field(" in query
            else "update_field"
            if "updateProjectV2Field(" in query
            else "create_board"
        )
        if op in self.fail_board_writes:
            return _refused("FORBIDDEN")
        if op in self.hollow_board_writes:
            return httpx.Response(200, json={"data": {}})
        if op == "create_board":
            return self._create_board(org, variables)
        if op == "create_field":
            return self._create_field(org, variables)
        return self._update_field(org, variables)

    # ── handlers ─────────────────────────────────────────────────────────────

    def _fields_read(
        self, org: str, variables: dict[str, Any], query: str
    ) -> httpx.Response:
        key = (variables.get("org"), variables.get("number"))
        board = self.boards.get(key)
        if key[0] != org or board is None:
            return httpx.Response(
                200,
                json={
                    "data": {"organization": {"projectV2": None}},
                    "errors": [{"type": "NOT_FOUND", "message": "not found"}],
                },
            )
        if key not in self.field_sets:
            self.set_board_fields(*key)
        fields = self.field_sets[key]
        # GitHub rejects named lookups of absent fields on a new board.
        if "field(name:" in query and any(f is None for f in fields.values()):
            return _refused("NOT_FOUND")
        node = {
            "id": board["id"],
            "title": board["title"],
            "url": board.get("url") or f"{WEB}/orgs/{org}/projects/{key[1]}",
            "closed": board["closed"],
            # A field of the name but another type answers an empty fragment.
            "fields": {
                "nodes": [
                    _wire(field) | {"name": name.title()}
                    for name, field in fields.items()
                    if field is not None
                ],
                "pageInfo": {"hasNextPage": False},
            },
        }
        return httpx.Response(200, json={"data": {"organization": {"projectV2": node}}})

    def _create_board(self, org: str, variables: dict[str, Any]) -> httpx.Response:
        if variables.get("ownerId") != f"O_{org}" or not variables.get("title"):
            return _refused()
        self.graphql_writes.append({"op": "createProjectV2", **variables})
        number = max((n for o, n in self.boards if o == org), default=0) + 1
        node_id = f"PVT_{org}_{number}"
        url = f"{WEB}/orgs/{org}/projects/{number}"
        self.boards[(org, number)] = {
            "id": node_id,
            "title": variables["title"],
            "closed": False,
            "url": url,
        }
        self.set_board_fields(org, number, status=list(DEFAULT_STATUS), priority=[])
        board = {
            "id": node_id,
            "number": number,
            "url": url,
            "title": variables["title"],
        }
        return httpx.Response(
            200, json={"data": {"createProjectV2": {"projectV2": board}}}
        )

    def _create_field(self, org: str, variables: dict[str, Any]) -> httpx.Response:
        key = next(
            (
                k
                for k, b in self.boards.items()
                if b["id"] == variables.get("projectId")
            ),
            None,
        )
        name = str(variables.get("name") or "")
        options = variables.get("options") or []
        if key is None or key[0] != org or name.lower() not in ("status", "priority"):
            return _refused()
        if self.field_sets.get(key, {}).get(name.lower()) is not None:
            return _refused("UNPROCESSABLE")  # the name is taken
        if not options or not all(_complete(o) and "id" not in o for o in options):
            return _refused("UNPROCESSABLE")
        self.graphql_writes.append({"op": "createProjectV2Field", **variables})
        field_key = name.lower()
        field = {
            "id": f"PVTSSF_{self.boards[key]['id']}_{field_key}",
            "options": [
                self._option(field_key, o["name"], o["color"], o["description"])
                for o in options
            ],
        }
        self.field_sets.setdefault(key, {})[field_key] = field
        return httpx.Response(
            200,
            json={
                "data": {
                    "createProjectV2Field": {"projectV2Field": {"id": field["id"]}}
                }
            },
        )

    def _update_field(self, org: str, variables: dict[str, Any]) -> httpx.Response:
        found = next(
            (
                (key, field_key, field)
                for key, fields in self.field_sets.items()
                for field_key, field in fields.items()
                if field and field["id"] == variables.get("fieldId")
            ),
            None,
        )
        options = variables.get("options") or []
        if found is None or found[0][0] != org:
            return _refused()
        _key, field_key, field = found
        known = {o["id"] for o in field["options"]}
        if not options or not all(_complete(o) for o in options):
            return _refused("UNPROCESSABLE")
        if any("id" in o and o["id"] not in known for o in options):
            return _refused("NOT_FOUND")  # an unknown option id
        self.graphql_writes.append({"op": "updateProjectV2Field", **variables})
        field["options"] = [
            {
                "id": o.get("id") or self._option_id(field_key, o["name"]),
                "name": o["name"],
                "color": o["color"],
                "description": o["description"],
            }
            for o in options
        ]
        return httpx.Response(
            200,
            json={
                "data": {
                    "updateProjectV2Field": {"projectV2Field": {"id": field["id"]}}
                }
            },
        )


def _complete(option: dict[str, Any]) -> bool:
    return all(isinstance(option.get(k), str) for k in ("name", "color", "description"))


def _wire(field: dict[str, Any] | None) -> dict[str, Any] | None:
    if field is None:
        return None
    return {"id": field["id"], "name": "", "options": field["options"]}
