"""GraphQL reads specific to the board snapshot."""

from __future__ import annotations

import re
from typing import Any

from atc.github.client import GitHubClient

_REF_RE = re.compile(r"^[\w.-]+/[\w.-]+#\d+$")


class SnapshotError(RuntimeError):
    """A read the sweep cannot act without failed; the sweep does nothing."""


def _details_query(refs: list[str]) -> str:
    parts = []
    for i, ref in enumerate(refs):
        if not _REF_RE.match(ref or ""):
            raise SnapshotError(f"malformed ref {ref!r}")
        owner_repo, num = ref.split("#")
        owner, name = owner_repo.split("/")
        parts.append(
            f'i{i}: repository(owner: "{owner}", name: "{name}") {{'
            f" issue(number: {int(num)}) {{"
            " id number title state body updatedAt"
            " labels(first: 30) { nodes { name } pageInfo { hasNextPage } }"
            " comments(last: 1) { nodes { id } }"
            # The parent's labels ride along so a `human-task` epic holds
            # every sub-issue without a second per-card lookup (core 5484f86).
            " parent { number repository { nameWithOwner }"
            " labels(first: 30) { nodes { name } } parent { number } }"
            " subIssuesSummary { total completed }"
            " closedByPullRequestsReferences(first: 10, includeClosedPrs: true)"
            " { totalCount nodes { number state isDraft mergeStateStatus baseRefName"
            " headRefName repository { nameWithOwner } } } } }"
        )
    return (
        "query IssueDetails {\n"
        + "\n".join(parts)
        + "\nrateLimit { cost remaining resetAt }\n}"
    )


_OPEN_PRS = """
query OpenPullRequests($owner: String!, $name: String!, $cursor: String) {
  repository(owner: $owner, name: $name) {
    pullRequests(first: 30, after: $cursor, states: [OPEN]) {
      totalCount pageInfo { hasNextPage endCursor }
      nodes { number state isDraft mergeStateStatus baseRefName headRefName
              headRefOid body createdAt author { login __typename }
              labels(first: 30) { nodes { name } } }
    }
  }
  rateLimit { cost remaining resetAt }
}
""".strip()


def issue_details(client: GitHubClient, token: str, chunk: list[str]) -> dict[str, Any]:
    return client.graphql(_details_query(chunk), {}, bearer=token, what="issue details")


def open_pulls_page(
    client: GitHubClient,
    token: str,
    owner: str,
    name: str,
    cursor: str | None,
) -> dict[str, Any]:
    return client.graphql(
        _OPEN_PRS,
        {"owner": owner, "name": name, "cursor": cursor},
        bearer=token,
        what="open pull requests",
    )


def blocker_states(
    client: GitHubClient, token: str, refs: list[str]
) -> tuple[dict[str, Any], set[str]]:
    parts = []
    for i, ref in enumerate(refs):
        if not _REF_RE.match(ref or ""):
            raise SnapshotError(f"malformed ref {ref!r}")
        owner_repo, num = ref.split("#")
        owner, name = owner_repo.split("/")
        parts.append(
            f'b{i}: repository(owner: "{owner}", name: "{name}") '
            f"{{ issueOrPullRequest(number: {int(num)}) "
            "{ ... on Issue { state labels(first: 50) { nodes { name } } } "
            "... on PullRequest { state } } }"
        )
    return client.graphql_aliases(
        "query RefStates {\n" + "\n".join(parts) + "\n}",
        bearer=token,
        what="blocker states",
    )
