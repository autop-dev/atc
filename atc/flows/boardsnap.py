"""The board sweep's reads: one snapshot of cards, linked and open PRs, and
blocker states, as Autop ATC.

Ported from boardsweep.py @48839d0: `_details_query` / `_issue_details`
(1030-1080, 30 aliases per query), `_open_pr_query` / `_open_pr_rows`
(1238-1450: every open PR of each card repository, 30 per page, at most
1000), `_native_blockers` (2185: `GET …/dependencies/blocked_by` for cards in
a dependency status; a failure falls back to `Blocked-by:` lines),
`_ref_states` (2219: a failed read leaves its refs unknown, and unknown
counts as open; read per alias here, so one deleted blocker no longer
leaves its whole chunk open) and `fetch_snapshot` (1451). Refs are
validated before they reach a query string. Open-PR labels are read in the same GraphQL page (the
core used a REST listing to save points; one read path is simpler here and
the label list is bounded the same way). Each card also carries the issue's
`updatedAt`, latest comment id and label completeness: the unchanged-implement
fingerprint (core ca2c722, #509; `_details_query`), and the parent's labels
so a `human-task` epic holds its sub-issues (core 5484f86, #433).
"""

from __future__ import annotations

from typing import Any

from atc.flows import boardrules as rules
from atc.github import board
from atc.github.client import GitHubClient, GitHubError

DETAILS_CHUNK = 30
OPEN_PR_PAGE = 30
OPEN_PR_LIMIT = 1000


class SnapshotError(RuntimeError):
    """A read the sweep cannot act without failed; the sweep does nothing."""


def _details_query(refs: list[str]) -> str:
    parts = []
    for i, ref in enumerate(refs):
        if not rules.valid_ref(ref):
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


def issue_details(
    client: GitHubClient, token: str, refs: list[str]
) -> tuple[dict, int]:
    out, cost = {}, 0
    for start in range(0, len(refs), DETAILS_CHUNK):
        chunk = refs[start : start + DETAILS_CHUNK]
        try:
            data = client.graphql(
                _details_query(chunk), {}, bearer=token, what="issue details"
            )
        except GitHubError as exc:
            raise SnapshotError(f"issue details failed: {exc}") from exc
        cost += int((data.get("rateLimit") or {}).get("cost") or 0)
        for i, ref in enumerate(chunk):
            node = ((data.get(f"i{i}") or {}).get("issue")) or None
            if node:
                out[ref] = node
    return out, cost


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


def open_pr_rows(
    client: GitHubClient, token: str, repos: set[str]
) -> tuple[dict[str, list[dict]], bool, int]:
    """(rows by repo, complete, cost). A malformed repo is omitted and the
    listing marked incomplete; ≥ 1000 rows are truncated (and incomplete)."""
    rows_by_repo: dict[str, list[dict]] = {}
    complete, cost = True, 0
    for repo in sorted(repos):
        owner, _, name = repo.partition("/")
        rows: list[dict] = []
        cursor, seen, total, ok = None, set(), None, True
        while True:
            try:
                data = client.graphql(
                    _OPEN_PRS,
                    {"owner": owner, "name": name, "cursor": cursor},
                    bearer=token,
                    what="open pull requests",
                )
            except GitHubError:
                ok = False
                break
            cost += int((data.get("rateLimit") or {}).get("cost") or 0)
            page = ((data.get("repository") or {}).get("pullRequests")) or {}
            nodes = page.get("nodes")
            if not isinstance(nodes, list):
                ok = False
                break
            if total is None:
                total = page.get("totalCount")
            elif total != page.get("totalCount"):
                ok = False
                break
            for node in nodes:
                if not isinstance(node, dict) or node.get("number") in seen:
                    ok = False
                    break
                seen.add(node.get("number"))
                rows.append(
                    {
                        **node,
                        "labels": list((node.get("labels") or {}).get("nodes") or []),
                    }
                )
            if not ok or not (page.get("pageInfo") or {}).get("hasNextPage"):
                break
            if len(rows) >= OPEN_PR_LIMIT:
                complete = False
                rows = rows[:OPEN_PR_LIMIT]
                break
            cursor = (page.get("pageInfo") or {}).get("endCursor")
            if not cursor:
                ok = False
                break
        if ok or len(rows) >= OPEN_PR_LIMIT:
            rows_by_repo[repo] = rows
        if not ok:
            complete = False
    return rows_by_repo, complete, cost


def native_blockers(
    client: GitHubClient,
    token: str,
    cards: list[dict],
    *,
    also: set[str] | frozenset[str] = frozenset(),
    failed: set[str] | None = None,
) -> dict:
    """`also`: card refs read whatever their status — epics whose final PR
    is open sit in Ready for Review, and their deploy gate must see the same
    native blockers that deferred or allowed the finalize (spec 300).
    `failed` collects the refs whose read failed: their `Blocked-by:` lines
    still apply, but an empty result there is unknown, not "no blockers"."""
    out: dict[str, list[str]] = {}
    for card in cards:
        if card["status"] not in rules.DEPENDENCY_STATUSES and card["ref"] not in also:
            continue
        try:
            rows = client.paginate_list(
                f"/repos/{card['repo']}/issues/{int(card['number'])}/dependencies/blocked_by",
                bearer=token,
                what="GET /repos/{repo}/issues/{n}/dependencies/blocked_by",
            )
        except GitHubError:
            if failed is not None:
                failed.add(card["ref"])
            continue
        refs = []
        for row in rows:
            url = str(row.get("repository_url") or "")
            repo = "/".join(url.rsplit("/", 2)[-2:]) if url else card["repo"]
            if isinstance(row.get("number"), int):
                refs.append(f"{repo}#{row['number']}")
        if refs:
            out[card["ref"]] = refs
    return out


def blockers_removed(
    client: GitHubClient, token: str, cards: list[dict]
) -> tuple[set[str], set[str]]:
    """Of these blocker-less Blocked cards, the refs whose issue timeline has
    a `blocked_by_removed` event: a person removed the structured blockers the
    card waited on, so it is released, not a freeform block. Returns
    (released, failed); a failed timeline read is neither."""
    released: set[str] = set()
    failed: set[str] = set()
    for card in cards:
        try:
            events = client.paginate_list(
                f"/repos/{card['repo']}/issues/{int(card['number'])}/timeline",
                bearer=token,
                what="GET /repos/{repo}/issues/{number}/timeline",
            )
        except GitHubError:
            failed.add(card["ref"])
            continue
        if any(
            isinstance(e, dict) and e.get("event") == "blocked_by_removed"
            for e in events
        ):
            released.add(card["ref"])
    return released, failed


def ref_states(client: GitHubClient, token: str, refs: set[str]) -> dict[str, str]:
    return ref_details(client, token, refs)[0]


def ref_details(
    client: GitHubClient, token: str, refs: set[str]
) -> tuple[dict[str, str], set[str], set[str]]:
    """Blocker states and refs carrying the human-task or release-ready label.

    A failed ref has neither label fact: it stays open and blocks.
    """
    states: dict[str, str] = {}
    human_tasks: set[str] = set()
    ready: set[str] = set()
    valid = sorted(r for r in refs if rules.valid_ref(r))
    for start in range(0, len(valid), DETAILS_CHUNK):
        chunk = valid[start : start + DETAILS_CHUNK]
        parts = []
        for i, ref in enumerate(chunk):
            owner_repo, num = ref.split("#")
            owner, name = owner_repo.split("/")
            parts.append(
                f'b{i}: repository(owner: "{owner}", name: "{name}") '
                f"{{ issueOrPullRequest(number: {int(num)}) "
                "{ ... on Issue { state labels(first: 50) { nodes { name } } } "
                "... on PullRequest { state } } }"
            )
        try:
            # Per alias: one deleted or unreadable blocker leaves
            # only its own ref unknown, not every ref in its chunk.
            data, failed = client.graphql_aliases(
                "query RefStates {\n" + "\n".join(parts) + "\n}",
                bearer=token,
                what="blocker states",
            )
        except GitHubError:
            continue  # unknown stays open
        for i, ref in enumerate(chunk):
            if f"b{i}" in failed:
                continue  # unknown stays open
            node = ((data.get(f"b{i}") or {}).get("issueOrPullRequest")) or {}
            if node.get("state"):
                states[ref] = str(node["state"])
            labels = (node.get("labels") or {}).get("nodes") or []
            if any(
                isinstance(x, dict) and x.get("name") == "human-task" for x in labels
            ):
                human_tasks.add(ref)
            if node.get("state") == "OPEN" and any(
                isinstance(x, dict) and x.get("name") == rules.READY_LABEL
                for x in labels
            ):
                ready.add(ref)
    return states, human_tasks, ready


def fetch(
    client: GitHubClient,
    token: str,
    org: str,
    number: int,
    *,
    project_repos: set[str] = frozenset(),
) -> dict[str, Any]:
    """meta → items → details → cards → open PRs → attach. Open PRs are read
    for the card repos *and* the project's repos (the core read card repos
    here and project repos again in its merge and replay sweeps)."""
    try:
        meta = board.meta(client, token, org, number)
        items, telemetry = board.items(client, token, org, number)
    except (board.BoardError, GitHubError) as exc:
        raise SnapshotError(str(exc)) from exc
    refs = [f"{i['repo']}#{i['number']}" for i in items]
    details, detail_cost = issue_details(client, token, refs)
    cards = [
        rules.card_from(item, details[f"{item['repo']}#{item['number']}"])
        for item in items
        if f"{item['repo']}#{item['number']}" in details
    ]
    rows, complete, pr_cost = open_pr_rows(
        client, token, {c["repo"] for c in cards} | set(project_repos)
    )
    rules.attach_unlinked_prs(cards, rows)
    return {
        "meta": meta,
        "cards": cards,
        "pr_rows": rows,
        "pr_list_complete": complete,
        "graphql_cost": int(meta.get("graphql_cost") or 0)
        + int(telemetry.get("graphql_cost") or 0)
        + detail_cost
        + pr_cost,
        "graphql_remaining": telemetry.get("graphql_remaining"),
    }
