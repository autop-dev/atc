"""Pull-request reads and writes the review flows need (REST + one GraphQL).

Every function takes the installation token of the identity that must act, so
the call site states who is acting (D31): reads and plane actions (labels,
reviewer requests, draft→ready) as Autop ATC; reviews and review comments as
Autop Reviewer. These replace the core's `gh pr view|diff|review|comment|edit`
subprocesses (dispatcher.py `_changed_files`, `_pr_comments`,
`_latest_reviewer_verdict`'s review listing, `_review_continuity`,
`_compare_changed_files`, `publish_pr_for_review`, `_post_policy_hold_review`).

Errors carry the path template only (see `GitHubClient`), never a body.
"""

from __future__ import annotations

import json
from typing import Any

from atc.github import issues
from atc.github.client import GitHubClient, GitHubError
from atc.github.dispatch import local

# The files endpoint returns at most 3,000 records; a response at that ceiling
# is indistinguishable from a truncated one (the core's `_changed_files`).
FILES_LIMIT = 3_000
# `compare` lists at most 300 files; the exact ceiling may be truncated.
COMPARE_FILES_LIMIT = 300

_DETAIL = """
query PullDetail($owner: String!, $name: String!, $number: Int!) {
  repository(owner: $owner, name: $name) {
    defaultBranchRef { name }
    pullRequest(number: $number) {
      id number title state baseRefName headRefName headRefOid isDraft
      mergeable mergeStateStatus body
      autoMergeRequest { enabledAt }
      labels(first: 100) { nodes { name } }
      reviews(last: 100) { nodes { state author { login } commit { oid } } }
      reviewRequests(first: 100) {
        nodes { requestedReviewer { __typename ... on User { login } ... on Team { slug } } }
      }
      commits(last: 1) { nodes { commit { statusCheckRollup {
        contexts(first: 100) { nodes {
          __typename
          ... on CheckRun { databaseId name status conclusion detailsUrl }
          ... on StatusContext { context state }
        } }
      } } } }
    }
  }
}
""".strip()

_AUTO_MERGE = """
mutation Arm($id: ID!) {
  enablePullRequestAutoMerge(input: {pullRequestId: $id, mergeMethod: SQUASH}) {
    pullRequest { number }
  }
}
""".strip()

_DISABLE_AUTO_MERGE = """
mutation Disarm($id: ID!) {
  disablePullRequestAutoMerge(input: {pullRequestId: $id}) {
    pullRequest { number }
  }
}
""".strip()


def detail_graph(
    client: GitHubClient, token: str, repo: str, number: int
) -> dict[str, Any]:
    owner, _, name = repo.partition("/")
    return client.graphql(
        _DETAIL,
        {"owner": owner, "name": name, "number": int(number)},
        bearer=token,
        what="pullRequest detail",
    )


def enable_auto_merge(client: GitHubClient, token: str, node_id: str) -> dict[str, Any]:
    return client.graphql(
        _AUTO_MERGE,
        {"id": node_id},
        bearer=token,
        what="enablePullRequestAutoMerge",
    )


def disable_auto_merge(
    client: GitHubClient, token: str, node_id: str
) -> dict[str, Any]:
    return client.graphql(
        _DISABLE_AUTO_MERGE,
        {"id": node_id},
        bearer=token,
        what="disablePullRequestAutoMerge",
    )


def merge_squash(
    client: GitHubClient,
    token: str,
    repo: str,
    number: int,
    sha: str,
) -> Any:
    return client.request(
        "PUT",
        f"/repos/{repo}/pulls/{int(number)}/merge",
        what="PUT /repos/{repo}/pulls/{number}/merge",
        bearer=token,
        json={"merge_method": "squash", "sha": sha},
        ok=(200,),
    )


def _response_json(response: Any, what: str) -> Any:
    try:
        return response.json()
    except json.JSONDecodeError:
        raise GitHubError(502, f"{what} (malformed response)") from None


@local
def pull(
    client: GitHubClient,
    token: str,
    repo: str,
    number: int,
    *,
    what: str = "GET /repos/{repo}/pulls/{number}",
) -> dict[str, Any]:
    return client.request(
        "GET",
        f"/repos/{repo}/pulls/{int(number)}",
        what=what,
        bearer=token,
    ).json()


def pulls_page(
    client: GitHubClient,
    token: str,
    repo: str,
    params: dict[str, Any],
) -> Any:
    return client.request(
        "GET",
        f"/repos/{repo}/pulls",
        what="GET /repos/{repo}/pulls",
        bearer=token,
        params=params,
    ).json()


def check_runs(client: GitHubClient, token: str, repo: str, sha: str) -> Any:
    return client.request(
        "GET",
        f"/repos/{repo}/commits/{sha}/check-runs",
        what="GET /repos/{repo}/commits/{sha}/check-runs",
        bearer=token,
        params={"per_page": 100},
    ).json()


@local
def create_pull(
    client: GitHubClient,
    token: str,
    repo: str,
    *,
    title: str,
    body: str,
    head: str,
    base: str,
    draft: bool = False,
) -> dict[str, Any]:
    """Open one pull request. Labels and closing links are deliberately absent."""
    what = "POST /repos/{repo}/pulls"
    payload: dict[str, Any] = {"title": title, "body": body, "head": head, "base": base}
    if draft:
        payload["draft"] = True
    return _response_json(
        client.request(
            "POST",
            f"/repos/{repo}/pulls",
            what=what,
            bearer=token,
            json=payload,
            ok=(201,),
        ),
        what,
    )


@local
def open_by_head(
    client: GitHubClient, token: str, repo: str, head: str
) -> dict[str, Any] | None:
    """The open PR from this repository's branch, or None when absent."""
    owner = repo.partition("/")[0]
    what = "GET /repos/{repo}/pulls?state=open&head={owner}:{branch}"
    found = _response_json(
        client.request(
            "GET",
            f"/repos/{repo}/pulls",
            what=what,
            bearer=token,
            params={"state": "open", "head": f"{owner}:{head}"},
        ),
        what,
    )
    if not isinstance(found, list):
        raise GitHubError(502, f"{what} (malformed response)")
    return found[0] if found else None


def release_pull(
    client: GitHubClient,
    token: str,
    repo: str,
    number: int,
    *,
    branch: str,
    base: str,
    head: str = "",
) -> tuple[dict[str, Any] | None, str]:
    """(record, "") for one exact release PR, or (None, reason). The PR must
    come from `branch` in `repo` (at `head` when the release set knows it)
    into the authorized `base`, and be open and ready or merged; the record
    is `{repo, number, head, base, state, body, author}`. GitHub's `null`
    body is empty text; a response without a text-or-null `body` is
    incomplete ("body-missing"). A failed read raises."""
    p = pull(client, token, repo, number)
    h, b = p.get("head") or {}, p.get("base") or {}
    sha, same = str(h.get("sha") or ""), repo.lower()
    if (
        p.get("number") != int(number)
        or h.get("ref") != branch
        or str((h.get("repo") or {}).get("full_name") or "").lower() != same
        or not sha
        or (head and sha != head)
    ):
        return None, "wrong-head"
    if b.get("ref") != base or (
        str((b.get("repo") or {}).get("full_name") or "").lower() != same
    ):
        return None, "wrong-base"
    if p.get("merged_at"):
        state = "MERGED"
    elif p.get("state") == "open" and p.get("draft") is False:
        state = "OPEN"
    else:
        return None, "closed-unmerged" if p.get("state") == "closed" else "not-ready"
    if "body" not in p or not isinstance(p["body"], str | None):
        return None, "body-missing"
    record = {"repo": repo, "number": int(number), "head": sha, "base": base}
    author = str((p.get("user") or {}).get("login") or "")
    return record | {
        "state": state,
        "body": p["body"] or "",
        "author": author,
    }, ""


@local
def changed_files(
    client: GitHubClient, token: str, repo: str, number: int
) -> list[str] | None:
    """Sorted, de-duplicated changed paths; None when possibly truncated."""
    records = client.paginate_list(
        f"/repos/{repo}/pulls/{int(number)}/files",
        bearer=token,
        what="GET /repos/{repo}/pulls/{number}/files",
        limit=FILES_LIMIT,
    )
    names = [str(r.get("filename") or "").strip() for r in records]
    names = [n for n in names if n]
    if len(names) >= FILES_LIMIT:
        return None
    return sorted(set(names))


@local
def reviews(
    client: GitHubClient, token: str, repo: str, number: int
) -> list[dict[str, Any]]:
    return client.paginate_list(
        f"/repos/{repo}/pulls/{int(number)}/reviews",
        bearer=token,
        what="GET /repos/{repo}/pulls/{number}/reviews",
    )


@local
def review_comments(
    client: GitHubClient,
    token: str,
    repo: str,
    number: int,
    review_id: int,
) -> list[dict[str, Any]]:
    return client.paginate_list(
        f"/repos/{repo}/pulls/{int(number)}/reviews/{int(review_id)}/comments",
        bearer=token,
        what="GET /repos/{repo}/pulls/{number}/reviews/{id}/comments",
    )


@local
def issue_comments(
    client: GitHubClient, token: str, repo: str, number: int
) -> list[dict[str, Any]]:
    return client.paginate_list(
        f"/repos/{repo}/issues/{int(number)}/comments",
        bearer=token,
        what="GET /repos/{repo}/issues/{number}/comments",
    )


@local
def compare(
    client: GitHubClient, token: str, repo: str, base: str, head: str
) -> dict[str, Any]:
    return client.request(
        "GET",
        f"/repos/{repo}/compare/{base}...{head}",
        what="GET /repos/{repo}/compare/{base}...{head}",
        bearer=token,
    ).json()


@local
def commit(client: GitHubClient, token: str, repo: str, sha: str) -> dict[str, Any]:
    """One commit, used when the plane must prove its exact parent graph."""
    return client.request(
        "GET",
        f"/repos/{repo}/commits/{sha}",
        what="GET /repos/{repo}/commits/{sha}",
        bearer=token,
    ).json()


def update_branch(
    client: GitHubClient, token: str, repo: str, number: int, expected_head: str
) -> None:
    """GitHub's "Update branch": merge the base into the PR's head, refused
    (422) when the head is no longer `expected_head` or the merge conflicts."""
    client.request(
        "PUT",
        f"/repos/{repo}/pulls/{int(number)}/update-branch",
        what="PUT /repos/{repo}/pulls/{number}/update-branch",
        bearer=token,
        json={"expected_head_sha": expected_head},
        ok=(202,),
    )


@local
def set_base(
    client: GitHubClient, token: str, repo: str, number: int, base: str
) -> None:
    """Retarget an open pull request without choosing or performing a merge."""
    client.request(
        "PATCH",
        f"/repos/{repo}/pulls/{int(number)}",
        what="PATCH /repos/{repo}/pulls/{number}",
        bearer=token,
        json={"base": base},
        ok=(200,),
    )


@local
def post_review(
    client: GitHubClient,
    token: str,
    repo: str,
    number: int,
    *,
    commit_id: str,
    event: str,
    body: str,
) -> dict[str, Any]:
    """One formal review bound to the reviewed commit (not whatever the head
    is by the time GitHub processes the request)."""
    return client.request(
        "POST",
        f"/repos/{repo}/pulls/{int(number)}/reviews",
        what="POST /repos/{repo}/pulls/{number}/reviews",
        bearer=token,
        json={"commit_id": commit_id, "event": event, "body": body},
        ok=(200,),
    ).json()


@local
def post_comment(
    client: GitHubClient, token: str, repo: str, number: int, body: str
) -> dict[str, Any]:
    return client.request(
        "POST",
        f"/repos/{repo}/issues/{int(number)}/comments",
        what="POST /repos/{repo}/issues/{number}/comments",
        bearer=token,
        json={"body": body},
        ok=(201,),
    ).json()


@local
def add_labels(
    client: GitHubClient, token: str, repo: str, number: int, labels: list[str]
) -> None:
    client.request(
        "POST",
        f"/repos/{repo}/issues/{int(number)}/labels",
        what="POST /repos/{repo}/issues/{number}/labels",
        bearer=token,
        json={"labels": list(labels)},
        ok=(200,),
    )


def request_reviewers(
    client: GitHubClient,
    token: str,
    repo: str,
    number: int,
    logins: list[str],
    *,
    reason: issues.ReviewReason,
    author: str,
    head: str = "",
    once_per_head: bool = False,
) -> bool:
    # The same @login / org/team translation and explanation as every handoff.
    return issues.request_reviewers(
        client,
        token,
        repo,
        number,
        logins,
        reason=reason,
        author=author,
        head=head,
        once_per_head=once_per_head,
    )


_READY = """
mutation Ready($id: ID!) {
  markPullRequestReadyForReview(input: {pullRequestId: $id}) {
    pullRequest { isDraft }
  }
}
""".strip()


@local
def mark_ready(client: GitHubClient, token: str, node_id: str) -> None:
    """Draft → ready. REST has no endpoint for this transition."""
    client.graphql(
        _READY, {"id": node_id}, bearer=token, what="markPullRequestReadyForReview"
    )


# Native issue ↔ PR association (control spec 007): the issue's closing
# references, which GitHub shows as the board's Linked pull requests. Read
# in pages of 50 up to LINKS_LIMIT; past it, or with anything null or
# inconsistent, the list is incomplete — an absent link is unknown.
LINKS_LIMIT = 200

_LINKS = """
query NativeLinks($owner: String!, $name: String!, $number: Int!, $cursor: String) {
  repository(owner: $owner, name: $name) {
    nameWithOwner
    issue(number: $number) {
      id number
      closedByPullRequestsReferences(first: 50, after: $cursor, includeClosedPrs: true) {
        totalCount pageInfo { hasNextPage endCursor }
        nodes { number state isDraft repository { nameWithOwner } }
      }
    }
  }
}
""".strip()

_LINK = """
mutation LinkIssue($issue: ID!, $pr: ID!) {
  addCloseIssueReferences(input: {issueId: $issue, pullRequestIds: [$pr]}) { clientMutationId }
}
""".strip()


@local
def native_links(
    client: GitHubClient, token: str, repo: str, issue: int
) -> tuple[str, list[dict[str, Any]], bool] | None:
    """(issue node id, linked PRs as {repo, number, state, draft}, complete);
    None when the answer is not this repository's issue. Incomplete — a null
    or malformed node, a count mismatch, no cursor, the cap — means a link
    present is still proof, but one absent is unknown."""
    owner, _, name = repo.partition("/")
    issue_id, links, cursor, complete = "", [], None, True
    for _page in range(LINKS_LIMIT // 50):
        data = client.graphql(
            _LINKS,
            {"owner": owner, "name": name, "number": int(issue), "cursor": cursor},
            bearer=token,
            what="native issue links",
        )
        found = (data.get("repository") or {}).get("issue") or {}
        refs = found.get("closedByPullRequestsReferences") or {}
        nodes, info = refs.get("nodes"), refs.get("pageInfo") or {}
        if (
            str((data.get("repository") or {}).get("nameWithOwner")).casefold()
            != repo.casefold()
            or found.get("number") != int(issue)
            or not found.get("id")
            or (issue_id and found["id"] != issue_id)
        ):
            return None
        issue_id = str(found["id"])
        for node in nodes if isinstance(nodes, list) else [None]:
            if not isinstance(node, dict) or not isinstance(node.get("number"), int):
                complete = False
                continue
            links.append(
                {
                    "repo": str((node.get("repository") or {}).get("nameWithOwner")),
                    "number": node["number"],
                    "state": str(node.get("state") or ""),
                    "draft": node.get("isDraft") is not False,
                }
            )
        cursor = info.get("endCursor")
        if info.get("hasNextPage") is True and cursor:
            continue
        complete = (
            complete
            and info.get("hasNextPage") is False
            and refs.get("totalCount") == len(links)
        )
        return issue_id, links, complete
    return issue_id, links, False


@local
def add_native_link(
    client: GitHubClient, token: str, issue_id: str, pr_id: str
) -> None:
    """One issue, one PR: GitHub's supported closing-reference mutation."""
    client.graphql(
        _LINK,
        {"issue": issue_id, "pr": pr_id},
        bearer=token,
        what="addCloseIssueReferences",
    )


def default_head(pull_payload: dict[str, Any]) -> str:
    """The head ref when it is the base repository's default branch, else "".

    A release PR (`main` → `production`) has the default branch as its head.
    No coder job may run on it: the runner's base clone holds that branch,
    and its work would land on the default branch without review. An absent
    `default_branch` proves nothing and refuses nothing."""
    head = str((pull_payload.get("head") or {}).get("ref") or "")
    base_repo = (pull_payload.get("base") or {}).get("repo") or {}
    default = str(base_repo.get("default_branch") or "")
    return head if head and head == default else ""


def labels_of(pull_payload: dict[str, Any]) -> set[str]:
    return {
        str(label.get("name"))
        for label in pull_payload.get("labels") or []
        if isinstance(label, dict) and label.get("name")
    }


@local
def review(
    client: GitHubClient, token: str, repo: str, number: int, review_id: int
) -> dict[str, Any]:
    return client.request(
        "GET",
        f"/repos/{repo}/pulls/{int(number)}/reviews/{int(review_id)}",
        what="GET /repos/{repo}/pulls/{number}/reviews/{id}",
        bearer=token,
    ).json()


@local
def review_comment(
    client: GitHubClient, token: str, repo: str, comment_id: int
) -> dict[str, Any]:
    return client.request(
        "GET",
        f"/repos/{repo}/pulls/comments/{int(comment_id)}",
        what="GET /repos/{repo}/pulls/comments/{id}",
        bearer=token,
    ).json()


@local
def issue_comment(
    client: GitHubClient, token: str, repo: str, comment_id: int
) -> dict[str, Any]:
    return client.request(
        "GET",
        f"/repos/{repo}/issues/comments/{int(comment_id)}",
        what="GET /repos/{repo}/issues/comments/{id}",
        bearer=token,
    ).json()


@local
def failing_checks(client: GitHubClient, token: str, repo: str, sha: str) -> str:
    """Bounded failure evidence for one head (the core's
    `_failing_check_excerpt`: `name: STATE link` per failing check), read as
    Autop ATC — the Coder App holds no Checks permission. Best-effort: "" on
    any failure, as in the core."""
    try:
        runs = client.request(
            "GET",
            f"/repos/{repo}/commits/{sha}/check-runs",
            what="GET /repos/{repo}/commits/{sha}/check-runs",
            bearer=token,
            params={"per_page": 100},
        ).json()
    except Exception:  # noqa: BLE001 — evidence is best-effort
        return ""
    lines = []
    for run in runs.get("check_runs") or []:
        if not isinstance(run, dict):
            continue
        if run.get("status") != "completed":
            state = "PENDING"
        else:
            conclusion = str(run.get("conclusion") or "").upper()
            state = "SKIPPING" if conclusion == "SKIPPED" else conclusion
        if state in {"SUCCESS", "PENDING", "SKIPPING"}:
            continue
        lines.append(
            f"{run.get('name', 'unnamed')}: {state or 'unknown'} "
            f"{run.get('html_url') or ''}".strip()
        )
    return "\n".join(lines)


def workflow_runs(
    client: GitHubClient, token: str, repo: str, head_sha: str
) -> list[dict[str, Any]]:
    """Every workflow run of one head, across pages, read as Autop ATC
    (spec 020 FR-010)."""
    runs = client.paginate(
        f"/repos/{repo}/actions/runs",
        key="workflow_runs",
        bearer=token,
        what="GET /repos/{repo}/actions/runs?head_sha",
        params={"head_sha": head_sha},
    )
    return [r for r in runs if isinstance(r, dict)]


def workflow_run(
    client: GitHubClient, token: str, repo: str, run_id: int
) -> dict[str, Any]:
    """One workflow run as it is now, read as Autop ATC (spec 020 FR-011)."""
    run = client.request(
        "GET",
        f"/repos/{repo}/actions/runs/{int(run_id)}",
        what="GET /repos/{repo}/actions/runs/{id}",
        bearer=token,
    ).json()
    return run if isinstance(run, dict) else {}


def workflow_runs_of(
    client: GitHubClient,
    token: str,
    repo: str,
    workflow_id: int,
    params: dict[str, Any],
) -> Any:
    return client.request(
        "GET",
        f"/repos/{repo}/actions/workflows/{int(workflow_id)}/runs",
        what="GET /repos/{repo}/actions/workflows/{id}/runs",
        bearer=token,
        params=params,
    ).json()


def rerun_failed_jobs(client: GitHubClient, token: str, repo: str, run_id: int) -> None:
    """Re-run the failed jobs of one run; needs the installation's
    *Actions: write* (spec 020)."""
    client.request(
        "POST",
        f"/repos/{repo}/actions/runs/{int(run_id)}/rerun-failed-jobs",
        what="POST /repos/{repo}/actions/runs/{id}/rerun-failed-jobs",
        bearer=token,
        ok=(201,),
    )


def rerun_workflow(client: GitHubClient, token: str, repo: str, run_id: int) -> None:
    """Re-run every job of one cancelled workflow run; needs the
    installation's *Actions: write*."""
    client.request(
        "POST",
        f"/repos/{repo}/actions/runs/{int(run_id)}/rerun",
        what="POST /repos/{repo}/actions/runs/{id}/rerun",
        bearer=token,
        ok=(201,),
    )
