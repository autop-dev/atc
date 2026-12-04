"""Mode-preserving scaffold writes through Git trees (control spec 044)."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable
from typing import Any
from urllib.parse import quote

from atc.github import queries, refs
from atc.github.client import GitHubClient, GitHubError


def _object(response: Any, what: str) -> dict[str, Any]:
    try:
        value = response.json()
    except json.JSONDecodeError:
        value = None
    if not isinstance(value, dict) or not isinstance(value.get("sha"), str):
        raise GitHubError(502, f"{what} (malformed response)")
    if not value["sha"]:
        raise GitHubError(502, f"{what} (no sha)")
    return value


def read_tree(
    client: GitHubClient, token: str | None, repo: str, ref: str
) -> dict[str, Any]:
    """Read a complete recursive tree, including each entry's Git mode."""
    what = "GET /repos/{repo}/git/trees/{ref}"
    tree = _object(
        client.request(
            "GET",
            f"/repos/{repo}/git/trees/{quote(ref, safe='')}",
            what=what,
            bearer=token,
            params={"recursive": "1"},
        ),
        what,
    )
    entries = tree.get("tree")
    if (
        tree.get("truncated") is not False
        or not isinstance(entries, list)
        or not all(
            isinstance(entry, dict)
            and all(
                isinstance(entry.get(key), str) and entry[key]
                for key in ("path", "mode", "type", "sha")
            )
            for entry in entries
        )
    ):
        raise GitHubError(502, f"{what} (incomplete tree)")
    return tree


def put_files(
    client: GitHubClient,
    token: str,
    repo: str,
    branch: str,
    files: list[tuple[str, str, str]],
    *,
    before_write: Callable[[], None],
) -> None:
    """Commit UTF-8 files with explicit modes, reconciling content and mode.

    The parent is the setup branch's current head. A non-forced update refuses
    a concurrent push; a retry re-reads it, including an ambiguously applied
    update, before deciding whether another commit is needed.
    """
    parent = refs.branch_sha(client, token, repo, branch)
    if parent is None:
        raise GitHubError(404, "GET setup branch ref")
    base = read_tree(client, token, repo, parent)
    existing = {entry["path"]: entry for entry in base["tree"]}
    changes = []
    for path, content, mode in files:
        if not queries.plain_path(path) or mode not in {"100644", "100755"}:
            raise GitHubError(400, "setup tree entry")
        data = content.encode()
        sha = hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()
        current = existing.get(path, {})
        if (current.get("sha"), current.get("mode")) != (sha, mode):
            changes.append(
                {"path": path, "content": content, "mode": mode, "type": "blob"}
            )
    if not changes:
        return

    def create(kind: str, body: dict[str, Any]) -> str:
        what = f"POST /repos/{{repo}}/git/{kind}"
        before_write()
        return _object(
            client.request(
                "POST",
                f"/repos/{repo}/git/{kind}",
                what=what,
                bearer=token,
                json=body,
                ok=(201,),
            ),
            what,
        )["sha"]

    tree = create("trees", {"base_tree": base["sha"], "tree": changes})
    commit = create(
        "commits",
        {
            "message": "chore(autop): bootstrap control scaffold",
            "tree": tree,
            "parents": [parent],
        },
    )
    before_write()
    client.request(
        "PATCH",
        f"/repos/{repo}/git/refs/heads/{quote(branch, safe='/')}",
        what="PATCH /repos/{repo}/git/refs/heads/{branch}",
        bearer=token,
        json={"sha": commit, "force": False},
        ok=(200,),
    )
