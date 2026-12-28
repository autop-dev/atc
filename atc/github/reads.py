"""The GitHub reads intake and the sweep decide from, as Autop ATC.

Ported from dispatcher.py @48839d0: `pr_checks_state` (485, the check rollup
of one immutable head: success | pending | failing | unknown | empty |
stale; this plane's own `Autop / …` statuses never count), `root_epic` (the
parent walk, ≤ 3 hops, fail closed), the sub-issue listing of
`maybe_finalize_epic` (2925), `latest_reviewer_feedback` (5346), `pr_for_branch`,
the remote branch head of the unchanged-implement fingerprint (ca2c722),
and app.py `_sender_has_write_access` (432). No `gh` subprocess: REST and
GraphQL with the caller's installation token.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from typing import Any

from atc.github.client import GitHubClient, GitHubError, GitHubUnavailable
from atc.github.dispatch import local

STATUS_PREFIX = "Autop / "


class HiddenParent(GitHubError):
    def __init__(self) -> None:
        super().__init__(404, "an issue parent that cannot be read")


def repository(
    client: GitHubClient, token: str, repo: str, *, what: str
) -> dict[str, Any]:
    return client.request(
        "GET",
        f"/repos/{repo}",
        bearer=token,
        what=what,
    ).json()


def rate_limit(client: GitHubClient, token: str) -> dict[str, Any]:
    return client.request(
        "GET",
        "/rate_limit",
        what="GET /rate_limit",
        bearer=token,
    ).json()


def issue_parent(client: GitHubClient, token: str, repo: str, number: int) -> Any:
    return client.request(
        "GET",
        f"/repos/{repo}/issues/{number}/parent",
        bearer=token,
        what="GET /repos/{repo}/issues/{number}/parent",
    ).json()


def parent_reference(payload: Any) -> str | None:
    if not isinstance(payload, dict):
        raise GitHubError(200, "an unreadable issue payload")
    value = payload.get("parent_issue_url")
    if value is None:
        return None
    return value if isinstance(value, str) else ""


def named_parent(client, token: str, repo: str, number: int, payload=None):
    if payload is None:
        try:
            payload = client.request(
                "GET",
                f"/repos/{repo}/issues/{number}",
                bearer=token,
                what="GET /repos/{repo}/issues/{number}",
            ).json()
        except ValueError:
            raise GitHubError(200, "an unreadable issue payload") from None
    return parent_reference(payload)


_ROLLUP = """
query Rollup($owner: String!, $name: String!, $number: Int!) {
  repository(owner: $owner, name: $name) {
    pullRequest(number: $number) {
      headRefOid
      commits(last: 1) { nodes { commit { statusCheckRollup {
        contexts(first: 100) {
          nodes {
            __typename
            ... on CheckRun { name status conclusion }
            ... on StatusContext { context state }
          }
          pageInfo { hasNextPage }
        }
      } } } }
    }
  }
}
""".strip()


@local
def checks_state(
    client: GitHubClient, token: str, repo: str, pr: int, head_sha: str
) -> str:
    """Classify the complete check rollup of one PR head (the core's
    `pr_checks_state`); any read or shape problem is "unknown"."""
    owner, _, name = repo.partition("/")
    try:
        data = client.graphql(
            _ROLLUP,
            {"owner": owner, "name": name, "number": int(pr)},
            bearer=token,
            what="pullRequest.statusCheckRollup",
        )
        pull = data["repository"]["pullRequest"]
        current = pull["headRefOid"]
    except (GitHubError, KeyError, TypeError):
        return "unknown"
    if current != head_sha:
        return "stale"
    try:
        commits = pull["commits"]["nodes"]
        if len(commits) != 1:
            return "unknown"
        rollup = commits[0]["commit"]["statusCheckRollup"]
        if rollup is None:
            return "empty"
        contexts = rollup["contexts"]
        checks = contexts["nodes"]
    except (KeyError, IndexError, TypeError):
        return "unknown"
    if (
        (contexts.get("pageInfo") or {}).get("hasNextPage") is not False
        or not isinstance(checks, list)
        or not all(isinstance(c, dict) for c in checks)
    ):
        return "unknown"
    if not checks:
        return "empty"
    pending = failing = False
    for check in checks:
        if check.get("__typename") == "StatusContext":
            if str(check.get("context") or "").startswith(STATUS_PREFIX):
                continue  # this plane's own statuses are not repository CI
            state = str(check.get("state") or "").upper()
            if state == "SUCCESS":
                continue
            if state in {"PENDING", "EXPECTED"}:
                pending = True
                continue
            if state in {"ERROR", "FAILURE"}:
                failing = True
                continue
            return "unknown"
        if check.get("__typename") == "CheckRun":
            status = str(check.get("status") or "").upper()
            if status in {"QUEUED", "IN_PROGRESS", "PENDING", "WAITING", "REQUESTED"}:
                pending = True
                continue
            if status != "COMPLETED":
                return "unknown"
            conclusion = str(check.get("conclusion") or "").upper()
            if conclusion in {"SUCCESS", "NEUTRAL", "SKIPPED"}:
                continue
            if conclusion in {
                "ACTION_REQUIRED",
                "CANCELLED",
                "FAILURE",
                "STALE",
                "STARTUP_FAILURE",
                "TIMED_OUT",
            }:
                failing = True
                continue
            return "unknown"
        return "unknown"
    if failing:
        return "failing"
    return "pending" if pending else "success"


@local
def has_write_access(
    client: GitHubClient, token: str, repo: str, login: str, *, strict: bool = False
) -> bool:
    """admin | maintain | write; strict callers distinguish unknown from denial."""
    try:
        body = client.request(
            "GET",
            f"/repos/{repo}/collaborators/{login}/permission",
            what="GET /repos/{repo}/collaborators/{login}/permission",
            bearer=token,
        ).json()
    except GitHubError as exc:
        if strict and (
            isinstance(exc, GitHubUnavailable) or exc.status not in {403, 404}
        ):
            raise
        return False
    role = str(body.get("role_name") or body.get("permission") or "").lower()
    return role in {"admin", "maintain", "write"}


def _readable_labels(labels: Any) -> bool:
    return isinstance(labels, list) and all(
        isinstance(label, dict) and isinstance(label.get("name"), str) and label["name"]
        for label in labels
    )


def root_epic(
    client: GitHubClient,
    token: str | Callable[[str], str],
    repo: str,
    issue: int,
    *,
    strict: bool = False,
    within: set[str] | None = None,
    relations: str | None = None,
    payload: Any = None,
) -> dict[str, Any] | None:
    """The top-level parent of an issue (≤ 3 hops); None when it has no
    parent or a lookup fails (fail closed). `strict` keeps None for "no
    parent" (a 404 on `/parent`) only and raises `GitHubError` for an
    unavailable, refused, undecodable or malformed lookup, a parent label
    list or repository URL included (the implement builder's hold gate:
    unknown is not clear). `within`
    (casefolded full names) raises for a parent outside those repositories
    before anything of it is read."""
    cur_repo, cur_issue, found, current = repo, issue, None, payload
    for _ in range(3):
        try:
            parent = client.request(
                "GET",
                f"/repos/{cur_repo}/issues/{int(cur_issue)}/parent",
                what="GET /repos/{repo}/issues/{number}/parent",
                bearer=(
                    relations
                    if relations is not None
                    else token(cur_repo)
                    if callable(token)
                    else token
                ),
            ).json()
        except GitHubError as exc:
            if strict and exc.status == 404:
                repo_token = token(cur_repo) if callable(token) else token
                if (
                    named_parent(client, repo_token, cur_repo, int(cur_issue), current)
                    is not None
                ):
                    raise HiddenParent() from None
            if strict and exc.status != 404:
                raise
            if isinstance(exc, GitHubUnavailable):
                return None
            break
        except ValueError:  # a body that is not JSON
            if strict:
                raise GitHubError(200, "an unreadable issue parent") from None
            return None
        try:
            number = parent["number"]
            if strict and (
                not isinstance(number, int) or isinstance(number, bool) or number < 1
            ):
                # No coercion: True or 1.5 is not issue #1.
                raise ValueError("an issue parent number")
            number = int(number)
            url = parent.get("repository_url")
            if strict:
                # No guess at the current repository: an absent or partial
                # URL leaves a cross-repository parent's chain unverified.
                tail = url.rsplit("/", 2)[-2:] if isinstance(url, str) else []
                if len(tail) != 2 or not all(tail):
                    raise ValueError("an issue parent repository")
            parent_repo = "/".join((url or "").rsplit("/", 2)[-2:]) or cur_repo
        except (AttributeError, KeyError, TypeError, ValueError):
            if strict:
                raise GitHubError(200, "a malformed issue parent") from None
            return None
        if within is not None and parent_repo.casefold() not in within:
            raise GitHubError(200, "an issue parent outside the project")
        if strict and not _readable_labels(parent.get("labels")):
            # A missing or partial label list is unknown, not "no hold".
            raise GitHubError(200, "an issue parent with unreadable labels")
        found = {
            "ref": f"{parent_repo}#{number}",
            "repo": parent_repo,
            "number": number,
            "labels": {
                str(label.get("name"))
                for label in parent.get("labels") or []
                if isinstance(label, dict)
            },
            "state": str(parent.get("state") or "").lower(),
            "body": str(parent.get("body") or ""),
        }
        current = parent
        cur_repo, cur_issue = parent_repo, number
    return found


def sub_issues(
    client: GitHubClient, token: str, repo: str, issue: int
) -> list[dict[str, Any]] | None:
    try:
        return client.paginate_list(
            f"/repos/{repo}/issues/{int(issue)}/sub_issues",
            bearer=token,
            what="GET /repos/{repo}/issues/{number}/sub_issues",
        )
    except GitHubError:
        return None


@local
def pr_for_branch(
    client: GitHubClient, token: str, repo: str, branch: str, *, strict: bool = False
) -> int | None:
    """The open PR from `branch`, or None; `strict` raises on a failed read
    instead of answering None (reconciliation must not read "absent")."""
    owner = repo.split("/", 1)[0]
    try:
        pulls = client.request(
            "GET",
            f"/repos/{repo}/pulls",
            what="GET /repos/{repo}/pulls",
            bearer=token,
            params={"state": "open", "head": f"{owner}:{branch}"},
        ).json()
    except GitHubError:
        if strict:
            raise
        return None
    for pull in pulls if isinstance(pulls, list) else []:
        if isinstance(pull.get("number"), int):
            return int(pull["number"])
    return None


@local
def branch_head(client: GitHubClient, token: str, repo: str, branch: str) -> str | None:
    """The remote head of `branch`: its SHA, "" when GitHub says it does not
    exist, None when unreadable. The plane's view of the one git fact of the
    unchanged-implement fingerprint it can re-read itself (the core ran
    `git ls-remote` in `_local_fingerprint`, ca2c722); callers fail open on
    None."""
    try:
        body = client.request(
            "GET",
            f"/repos/{repo}/branches/{branch}",
            what="GET /repos/{repo}/branches/{branch}",
            bearer=token,
        ).json()
    except GitHubUnavailable:
        return None
    except GitHubError as exc:
        return "" if exc.status == 404 else None
    sha = str(((body or {}).get("commit") or {}).get("sha") or "")
    return sha.lower() if re.fullmatch(r"[0-9a-fA-F]{40,64}", sha) else None


@local
def pushed_only_by(
    client: GitHubClient,
    token: str,
    repo: str,
    branch: str,
    *,
    since: str,
    head: str,
    actor: str,
) -> bool:
    """True iff `branch` went from `since` to `head` through plain pushes by
    `actor` alone, read from the branch's activity (newest first) as one
    unbroken before→after chain. Push actors cannot be forged the way commit
    authors can, and a force push, another pusher, or a gap in the page is a
    plain False: the caller treats anything unproven as ambiguous. Only a
    GitHub outage raises, so the caller can retry later."""
    try:
        page = client.request(
            "GET",
            f"/repos/{repo}/activity",
            what="GET /repos/{repo}/activity",
            bearer=token,
            params={"ref": f"refs/heads/{branch}", "per_page": 30},
        ).json()
    except GitHubUnavailable:
        raise
    except GitHubError:
        return False
    since, expected = since.lower(), head.lower()
    for entry in page if isinstance(page, list) else []:
        if str(entry.get("after") or "").lower() != expected:
            return False
        login = str((entry.get("actor") or {}).get("login") or "")
        if entry.get("activity_type") != "push" or login.lower() != actor.lower():
            return False
        expected = str(entry.get("before") or "").lower()
        if expected == since:
            return True
    return False


def latest_reviewer_feedback(
    reviews: list[dict[str, Any]], reviewer_bot: str
) -> dict[str, Any] | None:
    """The latest non-empty REQUEST_CHANGES from the Reviewer App, unless a
    later approval by it superseded it (the core's replay source)."""
    who = reviewer_bot.strip().lower()
    trusted = [
        r
        for r in reviews
        if str((r.get("user") or {}).get("login") or "").strip().lower() == who
    ]
    actionable = [
        r
        for r in trusted
        if str(r.get("state") or "").upper() == "CHANGES_REQUESTED"
        and str(r.get("body") or "").strip()
        and r.get("id") is not None
    ]
    if not actionable:
        return None
    latest = max(actionable, key=lambda r: r.get("submitted_at") or "")
    at = latest.get("submitted_at") or ""
    if any(
        str(r.get("state") or "").upper() == "APPROVED"
        and (r.get("submitted_at") or "") > at
        for r in trusted
    ):
        return None
    return latest
