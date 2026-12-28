"""The GitHub reads the tenancy rules depend on, each with its App identity.

* `org_role` — is this user an owner of the organisation? Read with the ATC
  App's installation on that organisation (*Members: read*), because the user's
  own token is discarded at sign-in (FR-001) and sweeps have no user present.
* `installation_repositories` — the repo set an installation grants, for the
  coverage grid and for `installation` deliveries whose payload omits repos.
* `app_installation` — the installation as its App sees it (App JWT): the
  authoritative repository selection and suspension, for the sweep's coverage
  refresh (a lost delivery may have changed either) and the selection an
  `installation` delivery writes (a newer delivery may have changed it).
* `org_board` — the organisation-owned Projects v2 board a project names,
  through the ATC App's organisation *Projects* permission (D-B). The spike
  recorded in DECISIONS.md is what proves this path against real GitHub.
"""

from __future__ import annotations

import re
from typing import Any
from urllib.parse import quote

from atc.github.apps import GitHubApps
from atc.github.client import GitHubClient, GitHubError, GitHubUnavailable
from atc.github.dispatch import local

_REPOSITORY_URL_ID = re.compile(r"/repositories/(\d+)(?:$|[/?#])")


@local
def repository_id(
    apps: GitHubApps,
    client: GitHubClient,
    atc_installation_id: int,
    repo: str,
    *,
    token: str | None = None,
) -> int | None:
    """The repository's stable GitHub id, without following a rename redirect."""
    if token is None:
        token = apps["atc"].installation_token(atc_installation_id).token
    what = "GET /repos/{owner}/{repo}"
    try:
        response = client.request(
            "GET",
            f"/repos/{repo}",
            what=what,
            bearer=token,
            ok=(200, 301),
        )
    except GitHubError as exc:
        if exc.status == 404 and not isinstance(exc, GitHubUnavailable):
            return None
        raise
    if response.status_code == 200:
        try:
            value = response.json().get("id")
        except (AttributeError, ValueError):
            value = None
        if type(value) is int:
            return value
    else:
        target = response.headers.get("location", "")
        match = _REPOSITORY_URL_ID.search(target)
        if match is None:
            try:
                target = str(response.json().get("url") or "")
            except (AttributeError, ValueError):
                target = ""
            match = _REPOSITORY_URL_ID.search(target)
        if match is not None:
            return int(match.group(1))
    raise GitHubError(response.status_code, what)


def org_role(
    apps: GitHubApps,
    client: GitHubClient,
    atc_installation_id: int,
    org_login: str,
    user_login: str,
) -> str:
    """'admin' (owner), 'member', or 'none' (not a member, or invite pending)."""
    token = apps["atc"].installation_token(atc_installation_id).token
    try:
        body = client.request(
            "GET",
            f"/orgs/{org_login}/memberships/{user_login}",
            what="GET /orgs/{org}/memberships/{user}",
            bearer=token,
        ).json()
    except GitHubError as exc:
        if exc.status == 404:
            return "none"
        raise
    if body.get("state") != "active":
        return "none"
    return "admin" if body.get("role") == "admin" else "member"


def installation_repositories(
    apps: GitHubApps, client: GitHubClient, app: str, installation_id: int
) -> list[dict[str, Any]]:
    token = apps[app].installation_token(installation_id).token
    return list(
        client.paginate(
            "/installation/repositories",
            key="repositories",
            bearer=token,
            what="GET /installation/repositories",
        )
    )


def app_installation(
    apps: GitHubApps, client: GitHubClient, app: str, installation_id: int
) -> dict[str, Any] | None:
    """`GET /app/installations/{id}` with the App's JWT: `repository_selection`
    and `suspended_at` as GitHub holds them now (no installation token, so a
    suspended installation still answers), or None on a 404 (GitHub no longer
    knows the installation)."""
    try:
        return client.request(
            "GET",
            f"/app/installations/{int(installation_id)}",
            what="GET /app/installations/{id}",
            bearer=apps[app].jwt(),
        ).json()
    except GitHubError as exc:
        if exc.status == 404 and not isinstance(exc, GitHubUnavailable):
            return None
        raise


def org_installation(
    apps: GitHubApps, client: GitHubClient, app: str, org_login: str
) -> dict[str, Any] | None:
    """Read one App's live installation on an organisation by name.

    This works before its installation webhook reaches ATC, and answers None
    for an App that has not been installed yet.
    """
    try:
        return client.request(
            "GET",
            f"/orgs/{quote(org_login, safe='')}/installation",
            what="GET /orgs/{org}/installation",
            bearer=apps[app].jwt(),
        ).json()
    except GitHubError as exc:
        if exc.status == 404 and not isinstance(exc, GitHubUnavailable):
            return None
        raise


_BOARD = """
query OrgBoard($org: String!, $number: Int!) {
  organization(login: $org) {
    projectV2(number: $number) { id title closed }
  }
}
""".strip()


def org_board(
    apps: GitHubApps,
    client: GitHubClient,
    atc_installation_id: int,
    org_login: str,
    number: int,
) -> dict[str, Any] | None:
    """The org-owned board `number`, or None if it is not visible to the ATC
    App on that organisation. A user-owned board can never be returned: the
    query is rooted at `organization(login:)`."""
    token = apps["atc"].installation_token(atc_installation_id).token
    try:
        data = client.graphql(
            _BOARD,
            {"org": org_login, "number": int(number)},
            bearer=token,
            what="organization.projectV2",
        )
    except GitHubError as exc:
        if exc.status == 200:  # GraphQL NOT_FOUND / FORBIDDEN
            return None
        raise
    board = ((data.get("organization") or {}).get("projectV2")) or None
    return board


@local
def issue(
    apps: GitHubApps,
    client: GitHubClient,
    atc_installation_id: int,
    repo: str,
    number: int,
    *,
    token: str | None = None,
) -> dict[str, Any] | None:
    """One issue (body, labels, state) read as the ATC App; None if unreadable."""
    if token is None:
        token = apps["atc"].installation_token(atc_installation_id).token
    try:
        return client.request(
            "GET",
            f"/repos/{repo}/issues/{int(number)}",
            what="GET /repos/{repo}/issues/{number}",
            bearer=token,
        ).json()
    except GitHubUnavailable:
        raise  # an outage is not "unreadable": refuse to build the job
    except GitHubError as exc:
        if exc.status == 429:
            raise GitHubUnavailable(429, "GET /repos/{repo}/issues/{number}") from exc
        return None


@local
def repo_file(
    apps: GitHubApps,
    client: GitHubClient,
    atc_installation_id: int,
    repo: str,
    path: str,
    ref: str,
    *,
    token: str | None = None,
) -> str | None:
    """Raw file contents at an exact ref, or None when absent/unreadable."""
    if token is None:
        token = apps["atc"].installation_token(atc_installation_id).token
    try:
        response = client.request(
            "GET",
            _contents_url(repo, path),
            what="GET /repos/{repo}/contents/{path}",
            bearer=token,
            params={"ref": ref},
            accept="application/vnd.github.raw+json",
        )
    except GitHubUnavailable:
        raise
    except GitHubError:
        return None
    return response.text


def repo_tree(
    apps: GitHubApps,
    client: GitHubClient,
    atc_installation_id: int,
    repo: str,
    ref: str,
    *,
    recursive: bool = False,
) -> tuple[set[str], bool] | None:
    """The blob paths of one tree listing at `ref` (top level, or the whole
    tree with `recursive`) and GitHub's `truncated` flag, or None on a 404
    (repository or ref absent). A refusal, or an answer that is not a tree
    listing, raises `GitHubError` and an outage `GitHubUnavailable`, so the
    caller can tell the three apart."""
    what = "GET /repos/{repo}/git/trees/{ref}"
    token = apps["atc"].installation_token(atc_installation_id).token
    try:
        response = client.request(
            "GET",
            f"/repos/{repo}/git/trees/{quote(ref, safe='')}",
            what=what,
            bearer=token,
            params={"recursive": "1"} if recursive else None,
        )
    except GitHubError as exc:
        if exc.status == 404 and not isinstance(exc, GitHubUnavailable):
            return None
        raise
    body = _json(response, what)
    tree = body.get("tree") if isinstance(body, dict) else None
    if not isinstance(tree, list):  # a 200 without a listing is no evidence
        raise GitHubError(200, f"{what} (no tree)")
    truncated = body.get("truncated")
    entries_whole = all(
        isinstance(e, dict)
        and isinstance(e.get("path"), str)
        and e["path"]
        and isinstance(e.get("type"), str)
        for e in tree
    )
    if not isinstance(truncated, bool) or not entries_whole:
        # An entry without its path or type, or no word on truncation, is a
        # listing that cannot prove a file absent.
        raise GitHubError(200, f"{what} (unreadable)")
    paths = {e["path"] for e in tree if e["type"] == "blob"}
    return paths, truncated


LABELS_QUERY = """
query RepoLabels($owner: String!, $name: String!, %s) {
  repository(owner: $owner, name: $name) { %s }
}
"""


def repo_labels(
    apps: GitHubApps,
    client: GitHubClient,
    atc_installation_id: int,
    repo: str,
    names: tuple[str, ...],
) -> set[str] | None:
    """Which of `names` the repository has, each looked up by name in one
    GraphQL read (however many labels the repository holds), or None when
    GitHub does not know the repository. A refusal, an outage or an
    unreadable answer raises, as `repo_tree`."""
    what = "repository labels"
    owner, name = repo.split("/", 1)
    token = apps["atc"].installation_token(atc_installation_id).token
    query = LABELS_QUERY % (
        ", ".join(f"$l{i}: String!" for i in range(len(names))),
        " ".join(f"l{i}: label(name: $l{i}) {{ name }}" for i in range(len(names))),
    )
    variables = {"owner": owner, "name": name}
    variables |= {f"l{i}": label for i, label in enumerate(names)}
    try:
        data = client.graphql(query, variables, bearer=token, what=what)
    except GitHubError as exc:
        if exc.status == 200 and "NOT_FOUND" in str(exc):
            return None
        raise
    except (ValueError, AttributeError) as exc:  # not a JSON object
        raise GitHubError(200, f"{what} (not JSON)") from exc
    if "repository" not in data:
        raise GitHubError(200, f"{what} (no repository)")
    found = data["repository"]
    if found is None:
        return None
    if not isinstance(found, dict):
        raise GitHubError(200, f"{what} (unreadable)")
    aliases = [f"l{i}" for i in range(len(names))]
    if any(a not in found for a in aliases):  # an omitted alias is no answer
        raise GitHubError(200, f"{what} (unreadable)")
    nodes = [found[a] for a in aliases]
    if any(n is not None and not isinstance(n, dict) for n in nodes):
        raise GitHubError(200, f"{what} (unreadable)")
    return {label for label, n in zip(names, nodes, strict=True) if n is not None}


def _json(response: Any, what: str) -> Any:
    try:
        return response.json()
    except ValueError as exc:
        raise GitHubError(200, f"{what} (not JSON)") from exc


def plain_path(path: str) -> bool:
    """A relative path with no empty, `.` or `..` segment: the request URL
    would resolve those past `contents/` into another repository."""
    return all(part not in ("", ".", "..") for part in path.split("/"))


def _contents_url(repo: str, path: str) -> str:
    # One encoding for every contents read, so a feature's documents and its
    # declared inputs always name the same directory.
    if not plain_path(path):
        raise GitHubError(400, "GET /repos/{repo}/contents/{path} (dot segment)")
    return f"/repos/{repo}/contents/{quote(path, safe='/')}"


def public_bytes(
    client: GitHubClient, repo: str, path: str, ref: str, cap: int, *, what: str
) -> bytes:
    return client.get_capped(
        _contents_url(repo, path),
        what=what,
        bearer=None,
        cap=cap,
        params={"ref": ref},
        accept="application/vnd.github.raw+json",
    )


@local
def repo_bytes(
    apps: GitHubApps,
    client: GitHubClient,
    atc_installation_id: int,
    repo: str,
    path: str,
    ref: str,
    cap: int,
    *,
    token: str | None = None,
) -> bytes | None:
    """Raw file bytes at an exact ref, at most `cap` + 1 of them (more means
    "over the cap"; the rest is never downloaded), or None only on a
    confirmed 404. Any other refusal raises: unreadable is never absent, and
    a rate limit (429, or a rate-limit 403) is `GitHubUnavailable` (try
    later), not a refusal of this file."""
    if token is None:
        token = apps["atc"].installation_token(atc_installation_id).token
    try:
        return client.get_capped(
            _contents_url(repo, path),
            what="GET /repos/{repo}/contents/{path}",
            bearer=token,
            cap=cap,
            params={"ref": ref},
            accept="application/vnd.github.raw+json",
        )
    except GitHubError as exc:
        if exc.status == 404:
            return None
        raise
