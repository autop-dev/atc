"""The fake GitHub's Contents API writes (a mixin of `FakeGitHub`, control
spec 035 US6): a file's JSON read (base64 content and blob sha, the raw reads
stay `_repo_read`'s) and its create or update through PUT, refused with 409
when an update's `sha` is not the current blob's, and a repository's
visibility and default branch (`repo_private` and `repo_default_branch`
override the installed repository's). Files live in the same
`files` map the raw reads serve; every write is recorded in `content_writes`
with the App that made it (never the token). `content_write_errors` answers
a status, or a whole response, to the writes of a (repo, branch, path)."""

from __future__ import annotations

import base64
import hashlib
import json

import httpx


def blob_sha(data: bytes) -> str:
    """Git's blob id of `data`, as GitHub names a file's `sha`."""
    return hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()


class ContentsEndpoints:
    def _contents(self, method: str, path: str, url, bearer, request):
        parts = path.split("/")
        if parts[1:2] == ["repos"] and len(parts) == 4 and method == "GET":
            return self._repo_meta(f"{parts[2]}/{parts[3]}", bearer)
        if parts[1:2] != ["repos"] or len(parts) < 6 or parts[4] != "contents":
            return None
        accept = request.headers.get("accept", "")
        if method not in {"GET", "PUT"} or (method == "GET" and "raw" in accept):
            return None  # the raw reads are `_repo_read`'s
        repo = f"{parts[2]}/{parts[3]}"
        name = "/".join(parts[5:])
        inst = self._authorised(bearer, repo)
        if inst is None:
            return httpx.Response(404, json={"message": "Not Found"})
        if method == "GET":
            key = (repo, url.params.get("ref", ""), name)
            self.content_reads.append(key)
            error = self.file_errors.get(key)
            if error is not None:
                return (
                    error
                    if isinstance(error, httpx.Response)
                    else httpx.Response(error)
                )
            data = self._file_bytes(key)
            if data is None:
                return httpx.Response(404, json={"message": "Not Found"})
            return httpx.Response(
                200,
                json={
                    "type": "file",
                    "path": name,
                    "sha": blob_sha(data),
                    "encoding": "base64",
                    # As GitHub does: wrapped lines.
                    "content": base64.encodebytes(data).decode(),
                },
            )
        body = json.loads(request.content or b"{}")
        key = (repo, str(body.get("branch") or ""), name)
        error = self.content_write_errors.get(key)
        if error is not None:
            return error if isinstance(error, httpx.Response) else httpx.Response(error)
        current = self._file_bytes(key)
        if current is not None and body.get("sha") != blob_sha(current):
            return httpx.Response(409, json={"message": "sha does not match"})
        data = base64.b64decode(body["content"])
        self.files[key] = data.decode()
        commit = f"{next(self._n):040x}"
        self.content_writes.append(
            {
                "app": inst.app,
                "installation_id": inst.id,
                "repo": repo,
                "branch": key[1],
                "path": name,
                "message": body.get("message"),
                "content": data.decode(),
                "sha": body.get("sha"),
                "commit": commit,
            }
        )
        if key in self.content_write_non_json_once:
            self.content_write_non_json_once.remove(key)
            return httpx.Response(201 if current is None else 200, text="not json")
        return httpx.Response(
            201 if current is None else 200,
            json={
                "content": {"path": name, "sha": blob_sha(data)},
                "commit": {"sha": commit},
            },
        )

    def _repo_meta(self, repo: str, bearer) -> httpx.Response:
        """GET /repos/{o}/{r}: visibility and default branch from the installed
        repository, or `repo_private` / `repo_default_branch` when a test
        changed them on GitHub."""
        if repo in self.repo_meta_errors:
            return httpx.Response(self.repo_meta_errors[repo])
        if repo in self.repo_moved:
            return httpx.Response(
                301,
                headers={
                    "Location": (
                        f"https://api.github.test/repositories/{self.repo_moved[repo]}"
                    )
                },
            )
        if self._authorised(bearer, repo) is None:
            return httpx.Response(404, json={"message": "Not Found"})
        known = [
            r
            for inst in self.installations.values()
            for r in inst.repos
            if r.get("full_name") == repo
        ]
        if not known:
            return httpx.Response(404, json={"message": "Not Found"})
        private = self.repo_private.get(repo, bool(known[0].get("private")))
        branch = self.repo_default_branch.get(
            repo, known[0].get("default_branch") or "main"
        )
        return httpx.Response(
            200,
            json={
                "id": known[0]["id"],
                "full_name": repo,
                "private": private,
                "default_branch": branch,
            },
        )

    def _file_bytes(self, key: tuple[str, str, str]) -> bytes | None:
        text = self.files.get(key)
        return text.encode() if isinstance(text, str) else text
