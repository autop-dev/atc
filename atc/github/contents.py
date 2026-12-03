"""Repository file writes through the Contents API (control spec 035 US6).

The plane's one Contents write is the audit report, committed as Autop Coder
(`flows.audit_actions.commit_report`). Errors name the path template only:
never the path, the content, a token or a response body.
"""

from __future__ import annotations

import base64
import binascii
import json
from collections.abc import Callable
from urllib.parse import quote

from atc.github import queries
from atc.github.client import GitHubClient, GitHubError

_READ = "GET /repos/{repo}/contents/{path}"
_WRITE = "PUT /repos/{repo}/contents/{path}"


_REPO = "GET /repos/{repo}"


def live_repo(client: GitHubClient, token: str, repo: str) -> tuple[bool, str]:
    """GitHub's live `(private, default branch)` of `repo`. Anything but
    `private: true` (an absent or malformed field included) counts as public;
    a response without a default branch is an error, never a guessed branch."""
    found = client.request("GET", f"/repos/{repo}", what=_REPO, bearer=token).json()
    if not isinstance(found, dict):
        raise GitHubError(502, f"{_REPO} (malformed response)")
    branch = found.get("default_branch")
    if not isinstance(branch, str) or not branch:
        raise GitHubError(502, f"{_REPO} (no default branch)")
    return found.get("private") is True, branch


def put_file(
    client: GitHubClient,
    token: str,
    repo: str,
    path: str,
    content: str,
    message: str,
    branch: str,
    *,
    before_write: Callable[[], None] | None = None,
) -> dict[str, str]:
    """Create or update the UTF-8 text file `path` on `branch`. Unchanged
    content is not rewritten (`{"sha": <blob sha>, "note": "unchanged"}`);
    otherwise `{"sha": <commit sha>, "note": "created"|"updated"}`, an update
    carrying the current blob sha. The read before the write also reconciles
    a retried write that GitHub had applied (D4)."""
    if not queries.plain_path(path):
        raise GitHubError(400, f"{_WRITE} (dot segment)")
    url = f"/repos/{repo}/contents/{quote(path, safe='/')}"
    data = content.encode()
    current: str | None = None
    try:
        found = client.request(
            "GET", url, what=_READ, bearer=token, params={"ref": branch}
        ).json()
    except GitHubError as exc:
        if exc.status != 404:  # an outage (status 0 or 5xx) included
            raise
        found = None
    if isinstance(found, dict) and found.get("type") == "file":
        current = str(found.get("sha") or "") or None
        if found.get("encoding") == "base64" and current:
            try:
                existing = base64.b64decode(str(found.get("content") or ""))
            except (binascii.Error, ValueError):
                existing = None
            if existing == data:
                return {"sha": current, "note": "unchanged"}
    body = {
        "message": message,
        "content": base64.b64encode(data).decode(),
        "branch": branch,
    }
    if current:
        body["sha"] = current
    if before_write is not None:
        before_write()
    response = client.request(
        "PUT", url, what=_WRITE, bearer=token, json=body, ok=(200, 201)
    )
    try:
        written = response.json()
    except json.JSONDecodeError:
        raise GitHubError(502, f"{_WRITE} (malformed response)") from None
    commit = written.get("commit") if isinstance(written, dict) else None
    sha = commit.get("sha") if isinstance(commit, dict) else None
    if not isinstance(sha, str) or not sha:
        # Never a completed write without its commit: the retry's read
        # reconciles a write GitHub did apply.
        raise GitHubError(502, f"{_WRITE} (no commit sha)")
    return {"sha": sha, "note": "updated" if current else "created"}
