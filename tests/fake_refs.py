"""The fake GitHub's git refs, merges and sub-issue writes (a mixin of
`FakeGitHub`, control spec 042 US13): branch heads live in `branch_heads`,
shared with the `/branches/` read; every write is recorded in `writes`."""

from __future__ import annotations

import itertools
import json
from typing import Any

import httpx

_SHAS = itertools.count(1)


class RefEndpoints:
    # The answer of POST /merges: 201 (a merge commit), 204 (already
    # merged) or 409 (a conflict); a fast-forward is refused (422) unless
    # `fast_forward` is set.
    merge_answer: int = 201
    fast_forward: bool = False
    # A ref creation answered 422 without a ref (a validation failure); a
    # branch delete (`updateRefs`) refused whatever its head; a push that
    # lands on a branch right before the next `updateRefs` reads it
    # (`push_before_ref_update`, set per instance by `FakeGitHub`).
    refuse_create_ref: bool = False
    refuse_ref_update: bool = False
    push_before_ref_update: dict[tuple[str, str], str]

    def _write(self, inst, repo: str, what: str, body: dict[str, Any]) -> None:
        self.writes.append(
            {"app": inst.app, "repo": repo, "number": None, "what": what, "body": body}
        )

    def _refs(self, method: str, path: str, bearer, request):
        parts = path.split("/")
        if parts[1:2] != ["repos"] or len(parts) < 5:
            return None
        repo = f"{parts[2]}/{parts[3]}"
        sub = parts[4] == "issues" and len(parts) == 7 and parts[6] == "sub_issues"
        git = parts[4] == "git" and len(parts) > 5 and parts[5] in {"ref", "refs"}
        merges = parts[4] == "merges" and len(parts) == 5
        if not (git or merges or (sub and method == "POST")):
            return None
        inst = self._authorised(bearer, repo)
        if inst is None:
            return httpx.Response(404)
        body = json.loads(request.content or b"{}")
        heads = self.branch_heads
        if sub:
            child = {"id": int(body["sub_issue_id"])}
            if not self._issue_accessible(bearer, child["id"]):
                return httpx.Response(404)
            subs = self.subs.setdefault((repo, int(parts[5])), [])
            if child in subs:
                return httpx.Response(422, json={"message": "already a sub-issue"})
            if any(child in other for other in self.subs.values()):
                return httpx.Response(422, json={"message": "already has a parent"})
            subs.append(child)
            self._write(inst, repo, "sub_issue", {"parent": int(parts[5]), **body})
            return httpx.Response(201, json={"number": int(parts[5])})
        if merges:
            head = heads.get((repo, body["head"]), body["head"])
            self._write(inst, repo, "merges", body)
            if self.merge_answer == 201:
                heads[(repo, body["base"])] = f"m{next(_SHAS):039d}"
            elif self.merge_answer == 204:
                pass
            else:
                return httpx.Response(self.merge_answer, json={"message": "conflict"})
            return httpx.Response(self.merge_answer, json={"sha": head})
        name = "/".join(parts[7:]) if parts[6:7] == ["heads"] else None
        if method == "GET" and name is not None:
            if (repo, name) not in heads:
                return httpx.Response(404, json={"message": "Not Found"})
            return httpx.Response(200, json={"object": {"sha": heads[(repo, name)]}})
        if method == "POST" and len(parts) == 6:
            branch = str(body["ref"]).removeprefix("refs/heads/")
            if self.refuse_create_ref:
                return httpx.Response(422, json={"message": "Invalid request"})
            if (repo, branch) in heads:
                return httpx.Response(422, json={"message": "Reference already exists"})
            heads[(repo, branch)] = body["sha"]
            self._write(inst, repo, "create_ref", body)
            return httpx.Response(201, json={"ref": body["ref"]})
        if method == "PATCH" and name is not None:
            if not self.fast_forward:
                return httpx.Response(422, json={"message": "not a fast forward"})
            heads[(repo, name)] = body["sha"]
            self._write(inst, repo, "fast_forward", {"branch": name, **body})
            return httpx.Response(200, json={"object": {"sha": body["sha"]}})
        return httpx.Response(404)

    def _refs_graphql(self, bearer, body: dict[str, Any]) -> httpx.Response:
        """`query RepoNodeId` and `updateRefs` (a compare-and-set per ref on
        `beforeOid`; an `afterOid` of zeros deletes it, as on GitHub)."""
        variables = body.get("variables") or {}
        refused = {"data": None, "errors": [{"type": "UNPROCESSABLE"}]}
        if "query RepoNodeId" in body["query"]:
            repo = f"{variables['owner']}/{variables['name']}"
            if self._authorised(bearer, repo) is None:
                return httpx.Response(200, json=refused)
            found = {"repository": {"id": f"R:{repo}"}}
            return httpx.Response(200, json={"data": found})
        repo = str(variables["repo"]).removeprefix("R:")
        inst = self._authorised(bearer, repo)
        if inst is None:
            return httpx.Response(200, json=refused)
        heads, updates = self.branch_heads, variables["updates"]
        names = [str(u["name"]).removeprefix("refs/heads/") for u in updates]
        for name in names:
            pushed = self.push_before_ref_update.pop((repo, name), None)
            if pushed is not None:
                heads[(repo, name)] = pushed
        if self.refuse_ref_update or any(
            heads.get((repo, n), "0" * 40) != u["beforeOid"]
            for n, u in zip(names, updates, strict=True)
        ):
            return httpx.Response(200, json=refused)
        for name, update in zip(names, updates, strict=True):
            if update["afterOid"] == "0" * 40:
                heads.pop((repo, name), None)
                self._write(inst, repo, "delete_ref", {"branch": name})
            else:
                heads[(repo, name)] = update["afterOid"]
        return httpx.Response(200, json={"data": {"updateRefs": {}}})
