"""Git tree/commit endpoints for setup's mode-preserving scaffold writes."""

from __future__ import annotations

import hashlib
import json

import httpx

from tests.fake_contents import blob_sha


def _tree(entries):
    ordered = sorted(entries, key=lambda entry: entry["path"])
    sha = hashlib.sha1(json.dumps(ordered, sort_keys=True).encode()).hexdigest()
    return {"sha": sha, "tree": ordered, "truncated": False}


class GitTreeEndpoints:
    def _git_trees(self, method, path, bearer, request):
        from tests.fakegithub import SCAFFOLD_FILES, SCAFFOLD_MODES, SCAFFOLD_REF

        parts = path.split("/")
        if len(parts) < 6 or parts[1] != "repos" or parts[4] != "git":
            return None
        repo, kind = "/".join(parts[2:4]), parts[5]
        if kind not in {"trees", "commits", "refs"}:
            return None
        if (
            method == "GET"
            and repo == "autop-dev/skills"
            and kind == "trees"
            and parts[6:] == [SCAFFOLD_REF]
        ):
            return httpx.Response(
                200,
                json=_tree(
                    [
                        {
                            "path": f"templates/control-repo/{name}",
                            "type": "blob",
                            "mode": SCAFFOLD_MODES.get(name, "100644"),
                            "sha": blob_sha(text.encode()),
                        }
                        for name, text in SCAFFOLD_FILES.items()
                    ]
                ),
            )
        inst = self._authorised(bearer, repo)
        if inst is None:
            return httpx.Response(404)
        body = json.loads(request.content or b"{}")
        if kind == "trees" and method == "GET":
            sha = parts[6]
            if (
                sha not in self.git_commits
                and sha not in self.git_trees
                and not any(
                    r == repo and branch.startswith("autop/setup-") and head == sha
                    for (r, branch), head in self.branch_heads.items()
                )
            ):
                return None
            tree_sha = self.git_commits.get(sha, {}).get("tree", sha)
            tree = self.git_trees.get(tree_sha)
            if tree is None:
                # The initial default branch's files.
                entries = []
                for (file_repo, branch, name), text in self.files.items():
                    if (
                        file_repo != repo
                        or self.branch_heads.get((repo, branch)) != sha
                    ):
                        continue
                    data = text.encode() if isinstance(text, str) else text
                    oid = blob_sha(data)
                    self.git_blobs[oid] = data
                    entries.append(
                        {"path": name, "type": "blob", "mode": "100644", "sha": oid}
                    )
                tree = _tree(entries)
                self.git_trees[tree["sha"]] = tree
            return httpx.Response(200, json=tree)
        if kind == "trees" and method == "POST":
            base = self.git_trees[body["base_tree"]]
            entries = {entry["path"]: entry for entry in base["tree"]}
            for entry in body["tree"]:
                data = entry["content"].encode()
                oid = blob_sha(data)
                self.git_blobs[oid] = data
                entries[entry["path"]] = {
                    key: entry[key] for key in ("path", "mode", "type")
                } | {"sha": oid}
            tree = _tree(list(entries.values()))
            self.git_trees[tree["sha"]] = tree
            self._write(inst, repo, "create_tree", body)
            return httpx.Response(201, json=tree)
        if kind == "commits" and method == "POST":
            sha = hashlib.sha1(json.dumps(body, sort_keys=True).encode()).hexdigest()
            self.git_commits[sha] = body
            self._write(inst, repo, "create_commit", body)
            return httpx.Response(201, json={"sha": sha})
        if kind == "refs" and method == "PATCH" and body.get("sha") in self.git_commits:
            branch = "/".join(parts[7:])
            pushed = self.push_before_ref_update.pop((repo, branch), None)
            if pushed:
                self.branch_heads[(repo, branch)] = pushed
            commit = self.git_commits[body["sha"]]
            assert body["force"] is False
            if self.branch_heads[(repo, branch)] not in commit["parents"]:
                return httpx.Response(422)
            self.branch_heads[(repo, branch)] = body["sha"]
            for entry in self.git_trees[commit["tree"]]["tree"]:
                self.files[(repo, branch, entry["path"])] = self.git_blobs[entry["sha"]]
            self._write(inst, repo, "update_ref", body)
            if self.fail_tree_ref_updates:
                self.fail_tree_ref_updates -= 1
                return httpx.Response(503)
            return httpx.Response(200, json={"object": {"sha": body["sha"]}})
        return None
