"""Branch refs, merges and sub-issue links (control spec 042 US13, S13.2):
the authoring filing's GitHub writes that `issues` has no helper for. Every
call is on `GitHubClient` with the caller's token (Autop ATC)."""

from __future__ import annotations

import urllib.parse
from collections.abc import Callable
from typing import Any

from atc.github.client import GitHubClient, GitHubError, GitHubUnavailable
from atc.github.dispatch import local

ZERO_OID = "0" * 40
REPO_ID_QUERY = """
query RepoNodeId($owner: String!, $name: String!) {
  repository(owner: $owner, name: $name) { id }
}
"""
# One compare-and-delete: `beforeOid` makes GitHub refuse the update when
# the ref moved, so a push between the plane's read and its delete is kept.
UPDATE_REFS_MUTATION = """
mutation UpdateRefs($repo: ID!, $updates: [RefUpdate!]!) {
  updateRefs(input: {repositoryId: $repo, refUpdates: $updates}) {
    clientMutationId
  }
}
"""
UPDATE_REFS_PREVIEW = "application/vnd.github.update-refs-preview+json"


def _ref(ref: str) -> str:
    return urllib.parse.quote(ref, safe="/")


def branch(client: GitHubClient, token: str, repo: str, branch: str) -> Any:
    return client.request(
        "GET",
        f"/repos/{repo}/branches/{branch}",
        bearer=token,
        what="GET /repos/{repo}/branches/{branch}",
    ).json()


@local
def branch_status(client: GitHubClient, token: str, repo: str, branch: str) -> Any:
    return client.request(
        "GET",
        f"/repos/{repo}/branches/{branch}",
        bearer=token,
        what="GET /repos/{repo}/branches/{branch}",
    )


@local
def branch_sha(client: GitHubClient, token: str, repo: str, branch: str) -> str | None:
    """The branch's head commit, or None when it does not exist (a 404); a
    200 without a commit sha raises `GitHubError`, never reads as absent."""
    try:
        got = client.request(
            "GET",
            f"/repos/{repo}/git/ref/heads/{_ref(branch)}",
            what="GET /repos/{repo}/git/ref/heads/{branch}",
            bearer=token,
            ok=(200,),
        ).json()
    except GitHubError as exc:
        if exc.status != 404:
            raise
        return None
    obj = got.get("object") if isinstance(got, dict) else None
    sha = obj.get("sha") if isinstance(obj, dict) else None
    if not isinstance(sha, str) or not sha:
        raise GitHubError(200, "GET /repos/{repo}/git/ref/heads/{branch} (no sha)")
    return sha


def create_ref(client: GitHubClient, token: str, repo: str, ref: str, sha: str) -> bool:
    """Create `refs/heads/…` at `sha`; False when it already exists (422,
    "Reference already exists"): an existing ref is kept as it is."""
    try:
        client.request(
            "POST",
            f"/repos/{repo}/git/refs",
            what="POST /repos/{repo}/git/refs",
            bearer=token,
            json={"ref": ref, "sha": sha},
            ok=(201,),
        )
    except GitHubError as exc:
        # A 422 is also a validation failure: only a ref read back is kept.
        branch = ref.removeprefix("refs/heads/")
        if exc.status != 422 or branch_sha(client, token, repo, branch) is None:
            raise
        return False
    return True


def delete_branch_at(
    client: GitHubClient,
    token: str,
    repo: str,
    branch: str,
    sha: str,
    fence: Callable[[], None],
) -> bool:
    """Delete `branch` only while its head is `sha` (`updateRefs` with
    `beforeOid`, `fence` right before the write), then read it back: True
    when it is gone, False when it points elsewhere (a newer push, kept); a
    refused delete that left it at `sha` raises `GitHubError`."""
    owner, _, name = repo.partition("/")
    data = client.graphql(
        REPO_ID_QUERY,
        {"owner": owner, "name": name},
        bearer=token,
        what="repository node id",
    )
    repo_id = (data.get("repository") or {}).get("id")
    if not repo_id:
        raise GitHubError(200, "repository node id (missing)")
    update = {"name": f"refs/heads/{branch}", "beforeOid": sha, "afterOid": ZERO_OID}
    fence()
    try:
        client.graphql(
            UPDATE_REFS_MUTATION,
            {"repo": repo_id, "updates": [update]},
            bearer=token,
            what="updateRefs (delete a branch)",
            accept=UPDATE_REFS_PREVIEW,
        )
    except GitHubUnavailable:
        raise
    except GitHubError:
        pass  # a moved or missing ref is refused too: the read below decides
    now = branch_sha(client, token, repo, branch)
    if now == sha:
        raise GitHubError(422, "updateRefs (the branch was not deleted)")
    return now is None


def fast_forward(
    client: GitHubClient, token: str, repo: str, branch: str, sha: str
) -> bool:
    """Move `branch` to `sha` only as a fast-forward; False when GitHub
    refuses (not a descendant, or a protected branch)."""
    try:
        client.request(
            "PATCH",
            f"/repos/{repo}/git/refs/heads/{_ref(branch)}",
            what="PATCH /repos/{repo}/git/refs/heads/{branch}",
            bearer=token,
            json={"sha": sha, "force": False},
            ok=(200,),
        )
    except GitHubError as exc:
        if exc.status not in (403, 409, 422):
            raise
        return False
    return True


def merge(
    client: GitHubClient, token: str, repo: str, *, base: str, head: str, message: str
) -> bool:
    """Merge `head` into `base`: True when a merge commit was made (201),
    False when `base` already contains it (204); a conflict (409) or any
    other refusal raises `GitHubError`."""
    answer = client.request(
        "POST",
        f"/repos/{repo}/merges",
        what="POST /repos/{repo}/merges",
        bearer=token,
        json={"base": base, "head": head, "commit_message": message},
        ok=(201, 204),
    )
    return answer.status_code == 201


def add_sub_issue(
    client: GitHubClient, token: str, repo: str, parent_number: int, sub_issue_id: int
) -> None:
    """The issue whose database id is `sub_issue_id` as a native sub-issue of
    `repo#parent_number` (the sweep's re-parent call); a 422 is done only
    when the parent's sub-issues, read back, hold it (a child of another
    parent answers 422 too)."""
    try:
        client.request(
            "POST",
            f"/repos/{repo}/issues/{int(parent_number)}/sub_issues",
            what="POST /repos/{repo}/issues/{number}/sub_issues",
            bearer=token,
            json={"sub_issue_id": int(sub_issue_id)},
            ok=(200, 201),
        )
    except GitHubError as exc:
        if exc.status != 422:
            raise
        subs = client.paginate_list(
            f"/repos/{repo}/issues/{int(parent_number)}/sub_issues",
            bearer=token,
            what="GET /repos/{repo}/issues/{number}/sub_issues",
        )
        if not any(int(s.get("id") or 0) == int(sub_issue_id) for s in subs):
            raise


def remove_sub_issue(
    client: GitHubClient, token: str, repo: str, parent_number: int, sub_issue_id: int
) -> None:
    client.request(
        "DELETE",
        f"/repos/{repo}/issues/{int(parent_number)}/sub_issue",
        what="DELETE /repos/{repo}/issues/{number}/sub_issue",
        bearer=token,
        json={"sub_issue_id": int(sub_issue_id)},
        ok=(200, 204),
    )


def add_sub_issue_raw(
    client: GitHubClient, token: str, repo: str, parent_number: int, sub_issue_id: int
) -> None:
    """Add without `add_sub_issue`'s 422 reconciliation read."""
    client.request(
        "POST",
        f"/repos/{repo}/issues/{int(parent_number)}/sub_issues",
        what="POST /repos/{repo}/issues/{number}/sub_issues",
        bearer=token,
        json={"sub_issue_id": int(sub_issue_id)},
        ok=(200, 201),
    )
