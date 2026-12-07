"""The fake GitHub's plane-action and board endpoints (a mixin of
`FakeGitHub`, kept apart to hold both files to one responsibility each):
label removal, issue create/patch/list, repo labels, native dependencies,
commit statuses, reactions, and the organisation Projects v2 board (native
issue ↔ PR links are `fake_links`)."""

from __future__ import annotations

import json
import re
import urllib.parse
from typing import Any

import httpx

API = "https://api.github.test"


class PlaneEndpoints:
    # ── plane actions (labels, issues, statuses, reactions) ──────────────────

    def _label_delete(self, bearer: str | None, path: str) -> httpx.Response:
        parts = path.split("/")
        repo = f"{parts[2]}/{parts[3]}"
        inst = self._authorised(bearer, repo)
        if inst is None:
            return httpx.Response(404)
        number, name = int(parts[5]), urllib.parse.unquote(parts[7])
        found = False
        for target in (self.pulls.get((repo, number)), self.issues.get((repo, number))):
            if target is None:
                continue
            before = len(target.get("labels") or [])
            target["labels"] = [
                label for label in target.get("labels") or [] if label["name"] != name
            ]
            found = found or len(target["labels"]) != before
        self.writes.append(
            {
                "app": inst.app,
                "repo": repo,
                "number": number,
                "what": "unlabel",
                "body": {"label": name},
            }
        )
        return httpx.Response(200, json=[]) if found else httpx.Response(404)

    def _issue_patch(self, bearer: str | None, path: str, body: dict[str, Any]):
        parts = path.split("/")
        repo = f"{parts[2]}/{parts[3]}"
        inst = self._authorised(bearer, repo)
        if (
            inst is not None
            and len(parts) == 7
            and parts[4:6] == ["issues", "comments"]
        ):
            for (r, number), comments in self.comments.items():
                for comment in comments:
                    if r == repo and comment["id"] == int(parts[6]):
                        comment["body"] = body.get("body", "")
                        self.writes.append(
                            {
                                "app": inst.app,
                                "repo": repo,
                                "number": number,
                                "what": "edit_comment",
                                "body": body,
                            }
                        )
                        return httpx.Response(200, json=comment)
            return httpx.Response(404)
        if inst is None or len(parts) != 6 or parts[4] not in {"issues", "pulls"}:
            return httpx.Response(404)
        number = int(parts[5])
        target = self.issues.get((repo, number)) or self.pulls.get((repo, number))
        if target is None:
            return httpx.Response(404)
        if "body" in body and (repo, number) in self.issues:
            self.edit_issue_body(repo, number, body["body"], self._bot(inst))
        target.update(
            {k: v for k, v in body.items() if k in {"state", "state_reason", "body"}}
        )
        self.writes.append(
            {
                "app": inst.app,
                "repo": repo,
                "number": number,
                "what": "patch",
                "body": body,
            }
        )
        return httpx.Response(200, json=target)

    def edit_issue_body(
        self, repo: str, number: int, text: str, editor: str = "a-person"
    ) -> None:
        """`text` as the issue's body, kept in its edit history as GitHub
        does (`userContentEdits`: the first edit keeps the original too)."""
        issue = self.issues[(repo, number)]
        edits = self.body_edits.setdefault((repo, number), [])

        def at() -> str:  # every issue's edits in one order
            seq = sum(len(e) for e in self.body_edits.values()) + 1
            return f"2026-01-01T00:00:00.{seq:06d}Z"

        if not edits:
            edits.append({"editedAt": at(), "diff": issue.get("body")})
        edits.append({"editedAt": at(), "diff": text, "editor": {"login": editor}})
        issue["body"] = text

    def _body_edits(self, bearer: str | None, body: dict[str, Any]):
        variables = body.get("variables") or {}
        repo = f"{variables.get('owner')}/{variables.get('name')}"
        number = int(variables.get("number") or 0)
        if self._authorised(bearer, repo) is None or (repo, number) not in self.issues:
            return httpx.Response(
                200,
                json={
                    "data": {"repository": {"issue": None}},
                    "errors": [{"type": "NOT_FOUND", "message": "not found"}],
                },
            )
        edits = self.body_edits.get((repo, number), [])[::-1]  # newest first
        m = re.search(r"userContentEdits\((first|last): (\d+)\)", body.get("query", ""))
        assert m is not None, "userContentEdits without first/last"
        n = int(m.group(2))
        nodes = edits[:n] if m.group(1) == "first" else edits[-n:]
        issue = {"userContentEdits": {"totalCount": len(edits), "nodes": nodes}}
        return httpx.Response(200, json={"data": {"repository": {"issue": issue}}})

    def _status_write(self, bearer: str | None, path: str, body: dict[str, Any]):
        parts = path.split("/")
        repo = f"{parts[2]}/{parts[3]}"
        inst = self._authorised(bearer, repo)
        if inst is None:
            return httpx.Response(404)
        if self.status_denied:
            return httpx.Response(403, json={"message": "Resource not accessible"})
        self.statuses.setdefault((repo, parts[5]), []).append({"app": inst.app, **body})
        return httpx.Response(201, json=body)

    def _status_read(self, bearer: str | None, path: str):
        """GET /repos/{o}/{r}/commits/{sha}/status: the latest per context."""
        parts = path.split("/")
        repo = f"{parts[2]}/{parts[3]}"
        if self._authorised(bearer, repo) is None:
            return httpx.Response(404)
        latest: dict[str, dict[str, Any]] = {}
        for status in self.statuses.get((repo, parts[5]), []):
            latest[status["context"]] = status
        return httpx.Response(200, json={"statuses": list(latest.values())})

    def _reaction_write(self, bearer: str | None, path: str, body: dict[str, Any]):
        parts = path.split("/")
        repo = f"{parts[2]}/{parts[3]}"
        inst = self._authorised(bearer, repo)
        if inst is None:
            return httpx.Response(404)
        rid = next(self._n)
        self.reactions.append(
            {
                "id": rid,
                "app": inst.app,
                "repo": repo,
                "path": path,
                "content": body.get("content"),
            }
        )
        return httpx.Response(201, json={"id": rid})

    def _issue_create(self, bearer: str | None, path: str, body: dict[str, Any]):
        parts = path.split("/")
        repo = f"{parts[2]}/{parts[3]}"
        inst = self._authorised(bearer, repo)
        if inst is None:
            return httpx.Response(404)
        refused = self.issue_create_errors.get(str(body.get("title")))
        if refused is not None:
            return httpx.Response(refused, json={"message": "refused"})
        number = 1000 + next(self._n)
        issue = {
            "id": 900_000 + number,
            "number": number,
            "node_id": f"I_{number}",
            "title": body.get("title"),
            "body": body.get("body"),
            "state": "open",
            "labels": [{"name": n} for n in body.get("labels") or []],
            "user": {"login": self._bot(inst)},
        }
        self.issues[(repo, number)] = issue
        self.writes.append(
            {
                "app": inst.app,
                "repo": repo,
                "number": number,
                "what": "create_issue",
                "body": body,
            }
        )
        return httpx.Response(201, json=issue)

    # ── org boards (Projects v2) ─────────────────────────────────────────────

    def add_card(
        self,
        org: str,
        number: int,
        repo: str,
        issue: int,
        status: str = "Todo",
        **extra: Any,
    ) -> dict[str, Any]:
        card = {
            "id": f"PVTI_{next(self._n)}",
            "repo": repo,
            "number": issue,
            "status": status,
            "type": "ISSUE",
            "archived": False,
            **extra,
        }
        self.board_cards.setdefault((org, number), []).append(card)
        return card

    def card(self, org: str, number: int, repo: str, issue: int) -> dict[str, Any]:
        return next(
            c
            for c in self.board_cards.get((org, number), [])
            if c["repo"] == repo and c["number"] == issue
        )

    def _board_of(self, bearer: str | None, org: str | None, number: Any):
        inst = self._installation_for(bearer)
        board = self.boards.get((org, number))
        if inst is None or inst.app != "atc" or inst.account["login"] != org:
            return None, None
        return inst, board

    def _option_id(self, field: str, name: str) -> str:
        return f"OPT_{field}_{name.replace(' ', '_')}"

    def _board_read(self, bearer: str | None, body: dict[str, Any]) -> httpx.Response:
        variables = body.get("variables") or {}
        org, number = variables.get("owner"), variables.get("number")
        _inst, board = self._board_of(bearer, org, number)
        rate = {"cost": 1, "remaining": 4999, "resetAt": "2026-09-26T00:00:00Z"}
        if board is None:
            return httpx.Response(
                200,
                json={
                    "data": {"organization": {"projectV2": None}, "rateLimit": rate},
                    "errors": [{"type": "NOT_FOUND", "message": "not found"}],
                },
            )
        if "BoardMeta" in body["query"]:
            fields = {
                key: {
                    "id": f"FIELD_{key}",
                    "options": [
                        {"id": self._option_id(key, name), "name": name}
                        for name in names
                    ],
                }
                for key, names in self.board_fields.items()
            }
            project = {"id": board["id"], **fields}
            return httpx.Response(
                200,
                json={
                    "data": {"organization": {"projectV2": project}, "rateLimit": rate}
                },
            )
        lag = self.read_lag["listing"]
        cards = [
            c
            for c in self.board_cards.get((org, number), [])
            if (c["repo"], c["number"]) not in lag
        ]
        start = int(variables.get("cursor") or 0)
        page = cards[start : start + 100]
        nodes = [
            {
                "id": c["id"],
                "isArchived": c.get("archived", False),
                "type": c.get("type", "ISSUE"),
                "fieldValueByName": {"name": c["status"]} if c.get("status") else None,
                "content": {
                    "number": c["number"],
                    "repository": {"nameWithOwner": c["repo"]},
                },
            }
            for c in page
        ]
        more = start + 100 < len(cards)
        items = {
            "totalCount": len(cards),
            "pageInfo": {
                "hasNextPage": more,
                "endCursor": str(start + 100) if more else None,
            },
            "nodes": nodes,
        }
        return httpx.Response(
            200,
            json={
                "data": {
                    "organization": {"projectV2": {"items": items}},
                    "rateLimit": rate,
                }
            },
        )

    def _item_status(self, bearer: str | None, body: dict[str, Any]) -> httpx.Response:
        """A board item read by its node id: current, whatever the listing
        and the issue's items lag (`read_lag`)."""
        inst = self._installation_for(bearer)
        item = (body.get("variables") or {}).get("i")
        found = next(
            (
                (key, c)
                for key, cards in self.board_cards.items()
                if key in self.boards
                and inst is not None
                and inst.app == "atc"
                and key[0] == inst.account["login"]
                for c in cards
                if c["id"] == item
            ),
            None,
        )
        if found is None:
            return httpx.Response(
                200,
                json={
                    "data": {"node": None},
                    "errors": [{"type": "NOT_FOUND", "message": "not found"}],
                },
            )
        key, card = found
        node = {
            "id": card["id"],
            "project": {"id": self.boards[key]["id"]},
            "fieldValueByName": {"name": card["status"]}
            if card.get("status")
            else None,
        }
        return httpx.Response(200, json={"data": {"node": node}})

    def _board_view(self, bearer: str | None, body: dict[str, Any]) -> httpx.Response:
        """The console's read-only `BoardView` query (titles, Status, Priority,
        links); cards may carry `title`, `priority`, `state` and `url`."""
        variables = body.get("variables") or {}
        org, number = variables.get("owner"), variables.get("number")
        _inst, board = self._board_of(bearer, org, number)
        if board is None:
            return httpx.Response(
                200,
                json={
                    "data": {"organization": {"projectV2": None}},
                    "errors": [{"type": "NOT_FOUND", "message": "not found"}],
                },
            )
        cards = self.board_cards.get((org, number), [])
        start = int(variables.get("cursor") or 0)
        page = cards[start : start + 100]
        web = "https://github.test"
        nodes = [
            {
                "id": c["id"],
                "isArchived": c.get("archived", False),
                "type": c.get("type", "ISSUE"),
                "status": {"name": c["status"]} if c.get("status") else None,
                "priority": {"name": c["priority"]} if c.get("priority") else None,
                "content": {
                    "number": c["number"],
                    "title": c.get("title", f"Issue {c['number']}"),
                    "state": c.get("state", "OPEN"),
                    "url": c.get("url", f"{web}/{c['repo']}/issues/{c['number']}"),
                    "repository": {"nameWithOwner": c["repo"]},
                },
            }
            for c in page
        ]
        more = start + 100 < len(cards)
        project = {
            "title": board["title"],
            "url": f"{web}/orgs/{org}/projects/{number}",
            "closed": board["closed"],
            "items": {
                "totalCount": len(cards),
                "pageInfo": {
                    "hasNextPage": more,
                    "endCursor": str(start + 100) if more else None,
                },
                "nodes": nodes,
            },
        }
        self.board_view_reads = getattr(self, "board_view_reads", 0) + 1
        return httpx.Response(
            200, json={"data": {"organization": {"projectV2": project}}}
        )

    def _board_write(self, bearer: str | None, body: dict[str, Any]) -> httpx.Response:
        inst = self._installation_for(bearer)
        variables = body.get("variables") or {}
        board = next(
            (
                (key, b)
                for key, b in self.boards.items()
                if b["id"] == variables.get("p")
            ),
            None,
        )
        if (
            inst is None
            or inst.app != "atc"
            or board is None
            or board[0][0] != inst.account["login"]
        ):
            return httpx.Response(
                200, json={"data": None, "errors": [{"type": "NOT_FOUND"}]}
            )
        cards = self.board_cards.setdefault(board[0], [])
        op = (
            "add"
            if "addProjectV2ItemById" in body["query"]
            else "delete"
            if "deleteProjectV2Item" in body["query"]
            else str(variables.get("f", "")).removeprefix("FIELD_")
        )
        if op in self.fail_board_writes:
            return httpx.Response(
                200, json={"data": None, "errors": [{"type": "FORBIDDEN"}]}
            )
        if op == "delete":
            item = next(
                (card for card in cards if card["id"] == variables.get("i")), None
            )
            if item is None:
                return httpx.Response(200, json={"data": {"deleteProjectV2Item": None}})
            cards.remove(item)
            self.graphql_writes.append({"op": "delete", **variables})
            return httpx.Response(
                200,
                json={
                    "data": {"deleteProjectV2Item": {"deletedItemId": variables["i"]}}
                },
            )
        if op == "add":
            content = variables.get("c")
            found = next(
                (
                    (r, n)
                    for (r, n), i in self.issues.items()
                    if i.get("node_id") == content
                ),
                None,
            )
            kind = "ISSUE"
            if found is None:
                found = next(
                    (
                        (r, n)
                        for (r, n), p in self.pulls.items()
                        if p.get("node_id") == content
                        and r.split("/")[0] == inst.account["login"]
                    ),
                    None,
                )
                kind = "PULL_REQUEST"
            existing = next(
                (
                    c
                    for c in cards
                    if found is not None
                    and (c["repo"], c["number"], c.get("type", "ISSUE"))
                    == (found[0], found[1], kind)
                ),
                None,
            )
            # GitHub answers content already on the board with its item.
            item = {
                "id": existing["id"] if existing else f"PVTI_{next(self._n)}",
                "content": content,
            }
            if found is not None and existing is None:
                cards.append(
                    {
                        "id": item["id"],
                        "repo": found[0],
                        "number": found[1],
                        "status": "",
                        "type": kind,
                        "archived": False,
                    }
                )
            self.graphql_writes.append({"op": "add", **variables})
            status = (existing or {}).get("status")
            item = {
                "id": item["id"],
                "fieldValueByName": {"name": status} if status else None,
            }
            return httpx.Response(
                200, json={"data": {"addProjectV2ItemById": {"item": item}}}
            )
        card = next((c for c in cards if c["id"] == variables.get("i")), None)
        if card is None:
            return httpx.Response(
                200, json={"data": None, "errors": [{"type": "NOT_FOUND"}]}
            )
        field = str(variables.get("f", "")).removeprefix("FIELD_")
        name = next(
            (
                n
                for n in self.board_fields.get(field, [])
                if self._option_id(field, n) == variables.get("o")
            ),
            None,
        )
        if name is None:
            return httpx.Response(
                200, json={"data": None, "errors": [{"type": "INVALID"}]}
            )
        card[field] = name
        self.graphql_writes.append(
            {"op": "set", "field": field, "value": name, "card": card["id"]}
        )
        return httpx.Response(
            200,
            json={
                "data": {
                    "updateProjectV2ItemFieldValue": {
                        "projectV2Item": {"id": card["id"]}
                    }
                }
            },
        )

    def _repo_label(self, bearer: str | None, path: str, method: str, request):
        parts = path.split("/")
        repo = f"{parts[2]}/{parts[3]}"
        inst = self._authorised(bearer, repo)
        if inst is None:
            return httpx.Response(404)
        labels = self.labels.setdefault(repo, {})
        body = json.loads(request.content or b"{}")
        if method == "POST":
            if body["name"] in labels:
                return httpx.Response(422, json={"message": "already_exists"})
            labels[body["name"]] = body
            self.label_writes.append(
                {"app": inst.app, "repo": repo, "method": method, "name": body["name"]}
            )
            return httpx.Response(201, json=body)
        name = urllib.parse.unquote(parts[5])
        labels.setdefault(name, {"name": name}).update(body)
        self.label_writes.append(
            {"app": inst.app, "repo": repo, "method": method, "name": name}
        )
        return httpx.Response(200, json=labels[name])

    def _label_presence(self, bearer: str | None, body: dict[str, Any]):
        """`repository { l<i>: label(name: $l<i>) }`: each asked label by
        name, however many the repository holds."""
        variables = body.get("variables") or {}
        repo = f"{variables.get('owner')}/{variables.get('name')}"
        if repo in self.label_errors:
            return self.label_errors[repo]
        if self._authorised(bearer, repo) is None:
            return httpx.Response(
                200,
                json={
                    "data": {"repository": None},
                    "errors": [{"type": "NOT_FOUND", "message": "not found"}],
                },
            )
        labels = self.labels.get(repo, {})
        found = {
            alias: {"name": name} if name in labels else None
            for alias, name in variables.items()
            if alias not in ("owner", "name")
        }
        return httpx.Response(200, json={"data": {"repository": found}})

    def _dependency(self, dep: dict[str, Any]) -> dict[str, Any]:
        """GitHub answers `GET …/dependencies/blocked_by` with the blocking
        issues themselves; a link written as `{"id": …}` is served with the
        number, state and repository of the fake issue carrying that id, so
        a reader that needs the ref (the finalize builder, spec 060) sees it."""
        if "number" in dep:
            return dep
        for (repo, number), issue in self.issues.items():
            if issue.get("id") == dep.get("id"):
                return {
                    **dep,
                    "number": number,
                    "state": issue.get("state", "open"),
                    "repository_url": f"https://api.github.com/repos/{repo}",
                }
        return dep

    def _dependencies(self, bearer: str | None, path: str, method: str, request):
        parts = path.split("/")
        repo = f"{parts[2]}/{parts[3]}"
        inst = self._authorised(bearer, repo)
        if inst is None:
            return httpx.Response(404)
        deps = self.dependencies.setdefault((repo, int(parts[5])), [])
        if method == "GET":
            return httpx.Response(200, json=[self._dependency(d) for d in deps])
        body = json.loads(request.content or b"{}")
        if not self._issue_accessible(bearer, body["issue_id"]):
            return httpx.Response(404)
        deps.append({"id": body["issue_id"]})
        self.writes.append(
            {
                "app": inst.app,
                "repo": repo,
                "number": int(parts[5]),
                "what": "blocked_by",
                "body": body,
            }
        )
        return httpx.Response(201, json={"id": body["issue_id"]})

    def _reactions_read(self, bearer: str | None, path: str, method: str):
        parts = path.split("/")
        repo = f"{parts[2]}/{parts[3]}"
        inst = self._authorised(bearer, repo)
        if inst is None:
            return httpx.Response(404)
        if method == "DELETE":
            rid = int(parts[-1])
            self.reactions = [r for r in self.reactions if r.get("id") != rid]
            return httpx.Response(204)
        base = path
        return httpx.Response(
            200,
            json=[
                {
                    "id": r.get("id"),
                    "content": r["content"],
                    "user": {"login": f"autop-{r['app']}[bot]"},
                }
                for r in self.reactions
                if r["path"] == base
            ],
        )

    def _issue_list(self, bearer: str | None, path: str, url: httpx.URL):
        parts = path.split("/")
        repo = f"{parts[2]}/{parts[3]}"
        if self._authorised(bearer, repo) is None:
            return httpx.Response(404)
        state = url.params.get("state", "open")
        wanted = {x for x in url.params.get("labels", "").split(",") if x}
        creator = url.params.get("creator")
        items = [
            i
            for (r, _n), i in sorted(self.issues.items())
            if r == repo
            and (state == "all" or i.get("state", "open") == state)
            and wanted <= {label["name"] for label in i.get("labels") or []}
            and (creator is None or (i.get("user") or {}).get("login") == creator)
        ]
        return self._page(items, url)

    # ── PR detail, rollups, merges, timeline, permissions, sub-issues ────────

    def _plane_route(self, method: str, path: str, url, bearer, request):
        if not path.startswith("/repos/"):
            return None
        parts = path.split("/")
        repo = f"{parts[2]}/{parts[3]}" if len(parts) > 3 else ""
        if (
            len(parts) == 8
            and parts[4:6] == ["actions", "workflows"]
            and parts[7] == "runs"
            and method == "GET"
        ):
            if self._authorised(bearer, repo) is None:
                return httpx.Response(404)
            runs = [
                run
                for (r, _), run in self.workflow_runs.items()
                if r == repo
                and run.get("workflow_id") == int(parts[6])
                and run.get("head_branch") == url.params.get("branch")
                and run.get("event") == url.params.get("event")
            ]
            runs.sort(key=lambda run: run["id"], reverse=True)
            return httpx.Response(200, json={"workflow_runs": runs[:1]})
        if len(parts) == 7 and parts[4:6] == ["actions", "runs"] and method == "GET":
            if self._authorised(bearer, repo) is None:
                return httpx.Response(404)
            run = self.workflow_runs.get((repo, int(parts[6])))
            return httpx.Response(200, json=run) if run else httpx.Response(404)
        if (
            len(parts) == 7
            and parts[4] == "issues"
            and parts[6]
            in {
                "timeline",
                "parent",
                "sub_issues",
            }
        ):
            if self._authorised(bearer, repo) is None:
                return httpx.Response(404)
            number = int(parts[5])
            if parts[6] == "timeline":
                return self._page(self.timelines.get((repo, number), []), url)
            if parts[6] == "parent":
                parent = self.parents.get((repo, number))
                if not parent:
                    return httpx.Response(404)
                # As on GitHub: an issue always carries its (possibly empty)
                # labels and its repository (here the child's, unless given).
                url = f"https://api.github.test/repos/{repo}"
                parent_match = re.fullmatch(
                    r"https://[^/]+/repos/([\w.-]+/[\w.-]+)",
                    str(parent.get("repository_url") or url),
                )
                parent_repo = parent_match[1] if parent_match else ""
                if (
                    self.enforce_repository_scope
                    and self._authorised(bearer, parent_repo) is None
                ):
                    return httpx.Response(404)
                return httpx.Response(
                    200, json={"labels": [], "repository_url": url, **parent}
                )
            return self._page(self.subs.get((repo, number), []), url)
        if len(parts) == 7 and parts[4] == "collaborators" and parts[6] == "permission":
            if self._authorised(bearer, repo) is None:
                return httpx.Response(404)
            role = self.permissions.get((repo, parts[5]), "none")
            return httpx.Response(200, json={"permission": role, "role_name": role})
        if (
            len(parts) == 7
            and parts[4] == "pulls"
            and parts[6] == "merge"
            and method == "PUT"
        ):
            inst = self._authorised(bearer, repo)
            if inst is None:
                return httpx.Response(404)
            pull = self.pulls.get((repo, int(parts[5])))
            body = json.loads(request.content or b"{}")
            if pull is None:
                return httpx.Response(404)
            if body.get("sha") != pull["head"]["sha"]:
                return httpx.Response(409, json={"message": "Head branch was modified"})
            pull.update(state="closed", merged=True)
            self.writes.append(
                {
                    "app": inst.app,
                    "repo": repo,
                    "number": pull["number"],
                    "what": "merge",
                    "body": body,
                }
            )
            return httpx.Response(200, json={"merged": True})
        if (
            len(parts) == 7
            and parts[4] == "pulls"
            and parts[6] == "update-branch"
            and method == "PUT"
        ):
            inst = self._authorised(bearer, repo)
            pull = self.pulls.get((repo, int(parts[5])))
            if inst is None or pull is None:
                return httpx.Response(404)
            body = json.loads(request.content or b"{}")
            if body.get("expected_head_sha") != pull["head"]["sha"]:
                return httpx.Response(422, json={"message": "expected head sha"})
            self.writes.append(
                {
                    "app": inst.app,
                    "repo": repo,
                    "number": pull["number"],
                    "what": "update_branch",
                    "body": body,
                }
            )
            return httpx.Response(
                202, json={"message": "Updating pull request branch."}
            )
        return None

    def _rollup(self, repo: str, number: int) -> list[dict[str, Any]]:
        return self.rollups.get(
            (repo, number),
            [
                {
                    "__typename": "CheckRun",
                    "name": "ci",
                    "status": "COMPLETED",
                    "conclusion": self.default_conclusion,
                }
            ],
        )

    def _pull_graphql(self, bearer, body: dict[str, Any]) -> httpx.Response:
        variables = body.get("variables") or {}
        repo = f"{variables.get('owner')}/{variables.get('name')}"
        number = int(variables.get("number") or 0)
        pull = self.pulls.get((repo, number))
        if self._authorised(bearer, repo) is None or pull is None:
            return httpx.Response(
                200, json={"data": None, "errors": [{"type": "NOT_FOUND"}]}
            )
        rollup = {
            "contexts": {
                "nodes": self._rollup(repo, number),
                "pageInfo": {"hasNextPage": False},
            }
        }
        commits = {"nodes": [{"commit": {"statusCheckRollup": rollup}}]}
        if "query Rollup" in body["query"]:
            node = {"headRefOid": pull["head"]["sha"], "commits": commits}
        else:
            node = {
                "id": pull["node_id"],
                "number": number,
                "title": pull["title"],
                "state": "MERGED" if pull.get("merged") else pull["state"].upper(),
                "baseRefName": pull["base"]["ref"],
                "headRefName": pull["head"]["ref"],
                "headRefOid": pull["head"]["sha"],
                "isDraft": pull["draft"],
                "mergeable": pull.get("mergeable", "MERGEABLE"),
                "mergeStateStatus": pull.get("merge_state", "CLEAN"),
                "body": pull.get("body") or "",
                "autoMergeRequest": pull.get("autoMergeRequest"),
                "labels": {"nodes": pull["labels"]},
                "reviews": {
                    "nodes": [
                        {
                            "state": r["state"],
                            "author": {"login": r["user"]["login"]},
                            "commit": {"oid": r.get("commit_id") or ""},
                        }
                        for r in self.reviews.get((repo, number), [])
                    ]
                },
                "reviewRequests": {"nodes": []},
                "commits": commits,
            }
        return httpx.Response(
            200,
            json={
                "data": {
                    "repository": {
                        "defaultBranchRef": {
                            "name": self.repo_default_branch.get(repo, "main")
                        },
                        "pullRequest": node,
                    }
                }
            },
        )

    def _arm(self, bearer, body: dict[str, Any]) -> httpx.Response:
        inst = self._installation_for(bearer)
        node = (body.get("variables") or {}).get("id")
        for (repo, _n), pull in self.pulls.items():
            if (
                pull["node_id"] == node
                and inst
                and inst.account["login"] == repo.split("/")[0]
            ):
                pull["autoMergeRequest"] = {"enabledAt": "now"}
                self.writes.append(
                    {
                        "app": inst.app,
                        "repo": repo,
                        "number": pull["number"],
                        "what": "auto_merge",
                        "body": {},
                    }
                )
                return httpx.Response(
                    200,
                    json={
                        "data": {
                            "enablePullRequestAutoMerge": {
                                "pullRequest": {"number": pull["number"]}
                            }
                        }
                    },
                )
        return httpx.Response(
            200, json={"data": None, "errors": [{"type": "NOT_FOUND"}]}
        )

    def _disarm(self, bearer, body: dict[str, Any]) -> httpx.Response:
        inst = self._installation_for(bearer)
        node = (body.get("variables") or {}).get("id")
        for (repo, _n), pull in self.pulls.items():
            if (
                pull["node_id"] == node
                and inst
                and inst.account["login"] == repo.split("/")[0]
            ):
                pull["autoMergeRequest"] = None
                self.writes.append(
                    {
                        "app": inst.app,
                        "repo": repo,
                        "number": pull["number"],
                        "what": "disable_auto_merge",
                        "body": {},
                    }
                )
                return httpx.Response(
                    200,
                    json={
                        "data": {
                            "disablePullRequestAutoMerge": {
                                "pullRequest": {"number": pull["number"]}
                            }
                        }
                    },
                )
        return httpx.Response(
            200, json={"data": None, "errors": [{"type": "NOT_FOUND"}]}
        )

    # ── sweep reads: issue details, blocker states, open PRs ─────────────────

    def _issue_graphql(self, bearer, body: dict[str, Any]) -> httpx.Response:
        import re as _re

        inst = self._installation_for(bearer)
        data: dict[str, Any] = {"rateLimit": {"cost": 1, "remaining": 4999}}
        errors: list[dict[str, Any]] = []
        for alias, owner, name, number in _re.findall(
            r'(\w+): repository\(owner: "([^"]+)", name: "([^"]+)"\) \{ ?'
            r"(?:issue|issueOrPullRequest)\(number: (\d+)\)",
            body["query"],
        ):
            repo = f"{owner}/{name}"
            if inst is None or inst.account["login"] != owner:
                data[alias] = None
                continue
            number = int(number)
            issue = self.issues.get((repo, number))
            pull = self.pulls.get((repo, number))
            if alias.startswith("b"):
                state = (issue or {}).get("state") or (pull or {}).get("state")
                node = {"state": state.upper()} if state else None
                if node is not None and issue is not None:
                    node["labels"] = {"nodes": list(issue.get("labels") or [])}
                if node is None:
                    # GitHub: a deleted issue is a NOT_FOUND for this alias.
                    errors.append(
                        {"type": "NOT_FOUND", "path": [alias, "issueOrPullRequest"]}
                    )
                data[alias] = {"issueOrPullRequest": node}
                continue
            if issue is None:
                data[alias] = {"issue": None}
                continue
            linked = [
                {
                    "number": p["number"],
                    "state": "MERGED" if p.get("merged") else p["state"].upper(),
                    "isDraft": p["draft"],
                    "mergeStateStatus": p.get("merge_state", "CLEAN"),
                    "baseRefName": p["base"]["ref"],
                    "headRefName": p["head"]["ref"],
                    "repository": {
                        "nameWithOwner": (p["base"].get("repo") or {}).get("full_name")
                        or repo
                    },
                }
                for p in self._linked_pulls(repo, number)
            ]
            parent = self.parents.get((repo, number))
            data[alias] = {
                "issue": {
                    "id": issue.get("node_id") or f"I_{number}",
                    "number": number,
                    "title": issue.get("title") or f"Issue {number}",
                    "state": issue.get("state", "open").upper(),
                    "body": issue.get("body") or "",
                    "updatedAt": issue.get("updated_at", "2026-01-01T00:00:00Z"),
                    "labels": {
                        "nodes": issue.get("labels") or [],
                        "pageInfo": {"hasNextPage": False},
                    },
                    "comments": {
                        "nodes": [
                            {"id": f"IC_{c['id']}"}
                            for c in self.comments.get((repo, number), [])[-1:]
                        ]
                    },
                    "parent": (
                        {
                            "number": parent["number"],
                            "repository": {
                                "nameWithOwner": "/".join(
                                    (parent.get("repository_url") or "").rsplit("/", 2)[
                                        -2:
                                    ]
                                )
                                or repo
                            },
                            "labels": {"nodes": parent.get("labels") or []},
                            "parent": parent.get("parent"),
                        }
                        if parent
                        else None
                    ),
                    "subIssuesSummary": {
                        "total": len(self.subs.get((repo, number), [])),
                        "completed": sum(
                            1
                            for x in self.subs.get((repo, number), [])
                            if x.get("state") == "closed"
                        ),
                    },
                    "closedByPullRequestsReferences": {
                        "totalCount": len(linked),
                        "nodes": linked,
                    },
                }
            }
        if errors:
            return httpx.Response(200, json={"data": data, "errors": errors})
        return httpx.Response(200, json={"data": data})

    def _linked_pulls(self, repo: str, number: int) -> list[dict[str, Any]]:
        return [
            p
            for (r, _n), p in sorted(self.pulls.items())
            # A qualified "owner/repo#N" links across repositories.
            if (r == repo and number in p.get("closes", []))
            or f"{repo}#{number}" in p.get("closes", [])
        ]

    def _open_pulls(self, bearer, body: dict[str, Any]) -> httpx.Response:
        variables = body.get("variables") or {}
        repo = f"{variables.get('owner')}/{variables.get('name')}"
        if self._authorised(bearer, repo) is None:
            return httpx.Response(
                200, json={"data": None, "errors": [{"type": "NOT_FOUND"}]}
            )
        rows = [
            {
                "number": p["number"],
                "state": "OPEN",
                "isDraft": p["draft"],
                "mergeStateStatus": p.get("merge_state", "CLEAN"),
                "baseRefName": p["base"]["ref"],
                "headRefName": p["head"]["ref"],
                "headRefOid": p["head"]["sha"],
                "body": p.get("body") or "",
                "createdAt": p.get("created_at", "2026-01-01T00:00:00Z"),
                "author": p.get("author", {"login": "someone", "__typename": "User"}),
                "labels": {"nodes": p["labels"]},
            }
            for (r, _n), p in sorted(self.pulls.items())
            if r == repo and p["state"] == "open" and not p.get("merged")
        ]
        page = {
            "totalCount": len(rows),
            "pageInfo": {"hasNextPage": False, "endCursor": None},
            "nodes": rows,
        }
        return httpx.Response(
            200,
            json={
                "data": {"repository": {"pullRequests": page}, "rateLimit": {"cost": 1}}
            },
        )
