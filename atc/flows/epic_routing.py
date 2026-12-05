"""Resolve the native epic before dispatch or an automated merge (C16).

A missing or unreadable integration branch is a refusal, never permission to
ship a child directly to the default branch. All parent reads stay inside the
project's repositories, including its control repository.
"""

from __future__ import annotations

import re

from atc.db import Rejected
from atc.github.client import GitHubError


def integration_branch(body: str) -> str | None:
    if not isinstance(body, str):
        raise Rejected("epic-base: unreadable integration declaration")
    lines = re.findall(r"^Integration branch:[ \t]*(.*)$", body, re.MULTILINE)
    if not lines:
        return None
    if len(lines) != 1:
        raise Rejected("epic-base: ambiguous Integration branch declarations")
    value = lines[0].strip()
    if value.startswith("`") and value.endswith("`"):
        value = value[1:-1]
    if (
        not re.fullmatch(r"epic/[A-Za-z0-9._/-]+", value)
        or ".." in value
        or any(
            not p or p.startswith(".") or p.endswith((".", ".lock"))
            for p in value.split("/")
        )
    ):
        raise Rejected("epic-base: invalid Integration branch declaration")
    return value


def project_repos(svc, project) -> set[str]:
    # Project came from WorkspaceStore; platform repository facts are restricted
    # to its authorized ids, rather than an organisation-wide search.
    with svc.database().transaction() as conn:
        rows = conn.execute(
            "SELECT full_name FROM github_repos WHERE id = ANY(%s)",
            ([*project.repo_ids, project.control_repo_id],),
        ).fetchall()
    return {r["full_name"].casefold() for r in rows}


def _default_branch(svc, token: str, repo: str) -> str:
    with svc.database().transaction() as conn:
        row = conn.execute(
            "SELECT default_branch FROM github_repos WHERE lower(full_name) = lower(%s)",
            (repo,),
        ).fetchone()
    branch = row and row["default_branch"]
    if not branch:
        try:
            found = svc.github.request(
                "GET", f"/repos/{repo}", bearer=token, what="GET /repos/{repo}"
            ).json()
            branch = found.get("default_branch")
        except (AttributeError, ValueError) as exc:
            raise Rejected("epic-base: lookup unavailable") from exc
    if not isinstance(branch, str) or not branch:
        raise Rejected("epic-base: lookup unavailable")
    return branch


def _repo_of(issue: dict) -> str:
    url = issue.get("repository_url")
    match = re.fullmatch(r"https://[^/]+/repos/([\w.-]+/[\w.-]+)", str(url or ""))
    return match[1] if match else ""


def _issue_ref(issue) -> str:
    repo = _repo_of(issue) if isinstance(issue, dict) else ""
    number = issue.get("number") if isinstance(issue, dict) else None
    return f"{repo}#{number}" if repo and type(number) is int else ""


def _human_task(issue: dict) -> bool:
    return any(
        isinstance(label, dict) and label.get("name") == "human-task"
        for label in issue.get("labels") or []
    )


def root_parent(
    client,
    token,
    repo: str,
    number: int,
    allowed: set[str],
    *,
    relations=None,
    issue=None,
):
    from atc.github import reads

    found, seen = None, set()
    current = issue
    for _ in range(4):
        key = (repo.casefold(), number)
        if key[0] not in allowed or key in seen:
            raise Rejected("epic-base: parent outside project or cyclic ancestry")
        seen.add(key)
        try:
            parent = client.request(
                "GET",
                f"/repos/{repo}/issues/{number}/parent",
                bearer=(
                    relations
                    if relations is not None
                    else token(repo)
                    if callable(token)
                    else token
                ),
                what="GET /repos/{repo}/issues/{number}/parent",
            ).json()
        except GitHubError as exc:
            if exc.status == 404:
                repo_token = token(repo) if callable(token) else token
                try:
                    reference = reads.named_parent(
                        client, repo_token, repo, number, current
                    )
                except GitHubError as confirm:
                    raise Rejected("epic-base: parent lookup unavailable") from confirm
                if reference is not None:
                    match = re.fullmatch(
                        r"https://[^/]+/repos/([\w.-]+/[\w.-]+)/issues/[1-9]\d*",
                        reference,
                    )
                    if match and match[1].casefold() not in allowed:
                        raise Rejected(
                            "epic-base: parent repository outside project"
                        ) from None
                    raise Rejected(
                        "epic-base: native parent exists but cannot be read"
                    ) from None
                return found
            raise Rejected("epic-base: parent lookup unavailable") from exc
        except ValueError:
            raise Rejected("epic-base: parent lookup unavailable") from None
        if (
            not isinstance(parent, dict)
            or type(parent.get("number")) is not int
            or parent["number"] < 1
        ):
            raise Rejected("epic-base: malformed parent")
        if any(
            isinstance(label, dict) and label.get("name") == "human-task"
            for label in parent.get("labels") or []
        ):
            raise Rejected("epic-base: parent epic has a human hold")
        repository_url = parent.get("repository_url")
        if repository_url is not None:
            # Only extract the identity; requests always use our configured API
            # origin. The project allowlist below is the authority, not this URL.
            match = (
                re.fullmatch(r"https://[^/]+/repos/([\w.-]+/[\w.-]+)", repository_url)
                if isinstance(repository_url, str)
                else None
            )
            if match is None:
                raise Rejected("epic-base: malformed parent repository")
            repo = match[1]
        if repo.casefold() not in allowed:
            raise Rejected("epic-base: parent repository outside project")
        number = parent["number"]
        found = {**parent, "ref": f"{repo}#{number}"}
        current = parent
    raise Rejected("epic-base: parent ancestry exceeds the supported depth")


def resolve(
    client,
    token,
    repo,
    number,
    allowed,
    *,
    body="",
    base=None,
    epic=None,
    relations=None,
    issue=None,
):
    from atc.flows import boardrules as rules
    from atc.flows import epic as epic_flow
    from atc.github import issues, reads

    repo_token = token(repo) if callable(token) else token
    parent = root_parent(
        client, token, repo, number, allowed, relations=relations, issue=issue
    )
    mirror = integration_branch(body)
    if parent is None:
        if epic or mirror:
            raise Rejected("epic-base: declared epic has no native parent")
        return base, None
    branch = integration_branch(parent.get("body") or "")
    if branch is None:
        raise Rejected("epic-base: parent has no Integration branch")
    if epic and epic.casefold() != parent["ref"].casefold():
        raise Rejected("epic-base: requested epic disagrees with native parent")
    owner, parent_body = rules._owner(parent["ref"]), parent.get("body") or ""
    direct = rules.direct_repos(parent_body, owner) or ()
    if repo.casefold() in map(str.casefold, direct):
        integration = rules.integration_repos(parent_body, owner) or ()
        if repo.casefold() in map(str.casefold, integration):
            raise Rejected("epic-base: repository is both direct and integration")
        parent_repo, _, parent_number = parent["ref"].partition("#")
        subs = reads.sub_issues(
            client,
            token(parent_repo) if callable(token) else token,
            parent_repo,
            int(parent_number),
        )
        if not isinstance(subs, list):
            raise Rejected("epic-base: sub-issues unreadable")
        sub_refs = [_issue_ref(sub) for sub in subs]
        if not all(sub_refs):
            raise Rejected("epic-base: sub-issues unreadable")
        if (
            sum(
                not _human_task(sub)
                and ref.rpartition("#")[0].casefold() == repo.casefold()
                for sub, ref in zip(subs, sub_refs, strict=True)
            )
            > 1
        ):
            raise epic_flow.Escalate(
                "epic-direct-second-story",
                "epic-base: direct repository has more than one story",
            )
        own_ref = f"{repo}#{int(number)}".casefold()
        for sibling, sibling_ref in zip(subs, sub_refs, strict=True):
            sibling_repo = sibling_ref.rpartition("#")[0]
            if sibling_repo.casefold() == repo.casefold() or _human_task(sibling):
                continue
            if sibling_repo.casefold() not in allowed:
                raise Rejected("epic-base: sibling repository outside project")
            blocker_refs = {
                ref.casefold()
                for ref in epic_flow.parse_blockers(
                    str(sibling.get("body") or ""), sibling_repo
                )
            }
            try:
                native = issues.blocked_by(
                    client,
                    token(sibling_repo) if callable(token) else token,
                    sibling_repo,
                    int(sibling["number"]),
                )
            except (GitHubError, KeyError, TypeError, ValueError) as exc:
                raise Rejected("epic-base: sibling blockers unreadable") from exc
            if not isinstance(native, list):
                raise Rejected("epic-base: sibling blockers unreadable")
            native_refs = [_issue_ref(blocker).casefold() for blocker in native]
            if not all(native_refs):
                raise Rejected("epic-base: sibling blockers unreadable")
            if own_ref in blocker_refs or own_ref in native_refs:
                raise Rejected(
                    "epic-base: direct story blocks a sibling in another repository"
                )
        if base is not None:
            raise Rejected("epic-base: requested base disagrees with parent")
        if mirror:
            raise Rejected("epic-base: direct story mirrors the integration branch")
        try:
            client.request(
                "GET",
                f"/repos/{repo}/branches/{branch}",
                bearer=repo_token,
                what="GET /repos/{repo}/branches/{branch}",
            )
        except GitHubError as exc:
            if exc.status == 404:
                return None, parent["ref"]
            raise Rejected("epic-base: integration branch lookup unavailable") from exc
        raise Rejected("epic-base: direct repository has the integration branch")
    if (base and base != branch) or (mirror and mirror != branch):
        raise Rejected("epic-base: requested base disagrees with parent")
    try:
        client.request(
            "GET",
            f"/repos/{repo}/branches/{branch}",
            bearer=repo_token,
            what="GET /repos/{repo}/branches/{branch}",
        )
    except GitHubError as exc:
        raise Rejected(
            "epic-base: integration branch unavailable in implementation repository"
        ) from exc
    return branch, parent["ref"]


def _parents(ctx, repo: str, pr: dict):
    """Yield each worked issue and root parent, cached for this PR evaluation."""
    from atc.flows import implement
    from atc.flows import review_context as rc
    from atc.github import repo_auth
    from atc.store import WorkspaceStore

    cache = getattr(ctx, "_epic_parent_cache", None)
    if cache is None:
        cache = ctx._epic_parent_cache = {}
    head_oid = pr.get("headRefOid") or (pr.get("head") or {}).get("sha")
    head_name = pr.get("headRefName") or (pr.get("head") or {}).get("ref")
    cache_key = (
        repo.casefold(),
        pr.get("number"),
        head_oid,
        head_name,
        pr.get("body"),
    )
    if cache_key not in cache:
        action = getattr(ctx, "action", None)
        workspace_id = (
            action.workspace_id if action is not None else ctx.project.workspace_id
        )
        project_id = action.project_id if action is not None else ctx.project.id
        project = WorkspaceStore(ctx.svc.database(), workspace_id).project(project_id)
        allowed = project_repos(ctx.svc, project)
        relations = None
        if hasattr(ctx, "token_for_repo"):
            relations = repo_auth.relationship_token(
                ctx.svc,
                implement._atc_installation(ctx.svc, project.account_id),
                [*project.repo_ids, project.control_repo_id],
            )
        body, head = pr.get("body") or "", head_name or ""
        matches = list(rc.CLOSING_RE.finditer(rc.closing_text(body)))
        refs = [(m.group("repo") or repo, int(m.group("number"))) for m in matches]
        # The conventional head also binds a local worked issue; changing a
        # closing keyword must not erase its native parent constraint.
        refs.extend((repo, n) for n in rc.closing_refs("", head, repo))
        cache[cache_key] = [
            (
                issue_repo,
                root_parent(
                    ctx.svc.github,
                    getattr(ctx, "token_for_repo", None) or ctx.token,
                    issue_repo,
                    number,
                    allowed,
                    relations=relations,
                ),
            )
            for issue_repo, number in dict.fromkeys(refs)
        ]
    yield from cache[cache_key]


def direct_story(ctx, repo: str, pr: dict) -> bool:
    """Whether this PR works a story in one of its epic's direct repositories."""
    from atc.flows import boardrules as rules

    for issue_repo, parent in _parents(ctx, repo, pr):
        if parent is None:
            continue
        direct = (
            rules.direct_repos(parent.get("body") or "", rules._owner(parent["ref"]))
            or ()
        )
        if issue_repo.casefold() in map(str.casefold, direct):
            return True
    return False


def expected_base(ctx, repo: str, pr: dict) -> str:
    """Return the base a PR should use when a dependency wait ends."""
    from atc.flows import boardrules as rules

    expected = []
    for issue_repo, parent in _parents(ctx, repo, pr):
        if parent is None:
            continue
        body = parent.get("body") or ""
        direct = rules.direct_repos(body, rules._owner(parent["ref"])) or ()
        value = (
            _default_branch(
                ctx.svc,
                ctx.token_for_repo(issue_repo)
                if hasattr(ctx, "token_for_repo")
                else ctx.token,
                issue_repo,
            )
            if issue_repo.casefold() in map(str.casefold, direct)
            else integration_branch(body)
        )
        if value is None:
            raise Rejected("epic-base: parent has no Integration branch")
        expected.append(value)
    if not expected:
        return _default_branch(ctx.svc, ctx.token, repo)
    if len(set(expected)) != 1:
        raise Rejected("epic-base: worked issues require different bases")
    return expected[0]


def check_pr(ctx, repo: str, pr: dict) -> str:
    """Return a refusal before either native auto-merge or a direct merge.

    Closing references may name a different project repo (paired stories).
    A final epic PR closes the parent itself and therefore has no parent to
    constrain its base. It still passes the ordinary release/review policy.
    """
    try:
        parents = [item for item in _parents(ctx, repo, pr) if item[1] is not None]
        if not parents:
            return ""
        expected = expected_base(ctx, repo, pr)
        if pr.get("baseRefName") == expected:
            return ""
        from atc.flows import boardrules as rules

        is_direct = any(
            issue_repo.casefold()
            in map(
                str.casefold,
                rules.direct_repos(
                    parent.get("body") or "", rules._owner(parent["ref"])
                )
                or (),
            )
            for issue_repo, parent in parents
        )
        raise Rejected(
            "epic-base: child PR must target its repository's default branch "
            "(direct repository)"
            if is_direct
            else "epic-base: child PR must target its parent's integration branch"
        )
    except (Rejected, GitHubError) as exc:
        return (
            str(exc) if isinstance(exc, Rejected) else "epic-base: lookup unavailable"
        )
    return ""


def unchanged_pr(ctx, repo: str, pr: dict) -> bool:
    """GitHub's merge SHA condition does not fence a base-only retarget."""
    from atc.github import pulls

    try:
        current = pulls.pull(ctx.svc.github, ctx.token, repo, pr["number"])
    except GitHubError:
        return False
    # Share parent reads within the initial policy evaluation, but re-read at
    # the mutation boundary: the epic can change without any PR field changing.
    ctx._epic_parent_cache = {}
    return (
        current.get("state") == "open"
        and not current.get("draft")
        and (current.get("head") or {}).get("sha") == pr.get("headRefOid")
        and (current.get("head") or {}).get("ref") == pr.get("headRefName")
        and (current.get("base") or {}).get("ref") == pr.get("baseRefName")
        and (current.get("body") or "") == (pr.get("body") or "")
        and not check_pr(ctx, repo, pr)
    )
