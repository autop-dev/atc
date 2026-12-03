"""The fake GitHub's native issue ↔ PR links (a mixin of `FakeGitHub`, beside
`fake_plane`): the `NativeLinks` read of an issue's closing references — the
board's Linked pull requests — and the `addCloseIssueReferences` mutation.
A link is the issue number in a pull's `closes` list."""

from __future__ import annotations

from typing import Any

import httpx


class LinkEndpoints:
    def _native_links(self, bearer, body: dict[str, Any]) -> httpx.Response:
        variables = body.get("variables") or {}
        repo = f"{variables.get('owner')}/{variables.get('name')}"
        number = int(variables.get("number") or 0)
        issue = self.issues.get((repo, number))
        if self._authorised(bearer, repo) is None or issue is None:
            return httpx.Response(
                200, json={"data": None, "errors": [{"type": "NOT_FOUND"}]}
            )
        self.link_reads += 1
        nodes = [
            {
                "number": p["number"],
                "state": "MERGED" if p.get("merged") else p["state"].upper(),
                "isDraft": p["draft"],
                "repository": {
                    "nameWithOwner": (p["base"].get("repo") or {}).get("full_name")
                    or repo
                },
            }
            for p in self._linked_pulls(repo, number)
        ]
        total = len(nodes)
        if self.partial_link_reads > 0:
            # A truncated page: GitHub says there is more than it returned.
            self.partial_link_reads -= 1
            nodes, total = nodes[:0], total + 1
        if self.null_link_nodes:
            # A linked PR this installation cannot see comes back null.
            nodes, total = [*nodes, None], total + 1
        refs = {
            "totalCount": total,
            "pageInfo": {"hasNextPage": False, "endCursor": None},
            "nodes": nodes,
        }
        return httpx.Response(
            200,
            json={
                "data": {
                    "repository": {
                        "nameWithOwner": repo,
                        "issue": {
                            "id": issue.get("node_id") or f"I_{number}",
                            "number": number,
                            "closedByPullRequestsReferences": refs,
                        },
                    }
                }
            },
        )

    def _link_write(self, bearer, body: dict[str, Any]) -> httpx.Response:
        inst = self._installation_for(bearer)
        variables = body.get("variables") or {}
        issue = next(
            (
                (repo, n)
                for (repo, n), i in self.issues.items()
                if (i.get("node_id") or f"I_{n}") == variables.get("issue")
            ),
            None,
        )
        pull = next(
            (
                (repo, p)
                for (repo, _n), p in self.pulls.items()
                if p["node_id"] == variables.get("pr")
            ),
            None,
        )
        if (
            inst is None
            or issue is None
            or pull is None
            or self.link_denied
            or inst.account["login"] != issue[0].split("/")[0]
        ):
            return httpx.Response(
                200, json={"data": None, "errors": [{"type": "FORBIDDEN"}]}
            )
        closes = pull[1].setdefault("closes", [])
        if issue[1] not in closes:
            closes.append(issue[1])
        self.writes.append(
            {
                "app": inst.app,
                "repo": pull[0],
                "number": pull[1]["number"],
                "what": "link",
                "body": {"issue": issue[1]},
            }
        )
        if self.ambiguous_links > 0:
            # Linked, but the answer is lost.
            self.ambiguous_links -= 1
            return httpx.Response(503, json={"message": "unavailable"})
        return httpx.Response(
            200, json={"data": {"addCloseIssueReferences": {"clientMutationId": None}}}
        )
