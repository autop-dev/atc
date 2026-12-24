"""A project's setup facts (spec 044 US1, contracts/setup-facts.md).

One read-time projection of what the setup conversation and the console
checklist need: the organisation and its three installations, coverage,
the board's two Autop fields, the control repository's files and profiles,
per product repository its `AGENTS.md`/`CLAUDE.md` and the labels it lacks,
the runners with their runtimes and login state words, every dispatched
flow's route, and the scaffold the plane pins. Never stored, never cached.

Installations, coverage, runners and routes come from the plane's tables
and the project's configuration; GitHub is read as Autop ATC with at most
`2 + 2 * repositories` calls (one board fields read, one recursive tree of
the control repository, and per product repository one top-level tree and
one read of the required labels by name). Repositories past `REPO_CAP` (by
name) are `unchecked` with no call; a project repository no longer in the
organisation is `not_found` with no call. A failed, unparseable or
truncated read is one fixed word on its fact (`unreadable`, `not_found`,
`unavailable`), never absence and never a failed collection. The installation
token stays a local: no value of this dict is a token, a login detail, an
authenticated URL or a configuration value (FR-005).
"""

from __future__ import annotations

import datetime as dt
from typing import Any

from atc import projectconfig, routing
from atc.db import Rejected
from atc.github import boardadmin, queries, repo_auth
from atc.github.board import BoardError
from atc.github.client import GitHubError, GitHubUnavailable
from atc.projectconfig import resolve as res
from atc.store import runners as runner_records
from atc.store.records import APPS, Project, Repo
from atc.store.runner_auth import STATES
from atc.store.workspace import WorkspaceStore

# The CLI's `autop issue labels` baseline (runner `autop_runner/issues.py`
# `LABELS`) plus labels owned by control-plane actions.
SETUP_LABELS = (
    ("autop", "1d76db", "Worked by Autop / eligible for CI auto-fix"),
    ("autop-blocker", "b60205", "Autop defect blocking automated work"),
    ("epic", "3e4b9e", "Epic: parent of native sub-issues; never worked directly"),
    ("needs-human", "b60205", "Concrete human intervention required to resume"),
    (
        "human-task",
        "8250df",
        "Human-only step — Autop must NOT pick this; a person does it",
    ),
    (
        "blocked-on-question",
        "d4c5f9",
        "Autop asked a question on this issue — reply, then remove this label to resume",
    ),
    ("P0", "b60205", "Now / blocks others"),
    ("P1", "d93f0b", "High / foundations"),
    ("P2", "fbca04", "Medium / features"),
    ("P3", "0e8a16", "Low / tech-debt"),
    ("retro-proposal", "0e8a16", "Autop retrospective improvement proposal"),
)
LABEL_NAMES = tuple(name for name, _color, _description in SETUP_LABELS)

REPO_CAP = 40
CONTROL_FILES = (
    "AGENTS.md",
    "CLAUDE.md",
    "specs/README.md",
    ".specify/memory/constitution.md",
    ".specify/scripts/bash/create-new-feature.sh",
)
REPO_FILES = ("AGENTS.md", "CLAUDE.md")

# The US9 merge commit on `autop-dev/skills:epic/044-setup-project-chat`.
# Later integration refreshes must not silently change the copied bytes.
SETUP_SCAFFOLD_REF = "77f8c9655b9bb4f2b07cf63d05b175b8eac18ea3"
SETUP_SCAFFOLD_VERSION = 1

ROUTED_FLOWS = (*res.DISPATCHED_FLOWS, "issue_authoring")


def collect(svc: Any, store: WorkspaceStore, project: Project) -> dict[str, Any]:
    org = store.org(project.account_id)
    wanted = {*project.repo_ids, project.control_repo_id}
    repos = [r for r in store.org_repos(project.account_id) if r.id in wanted]
    branches = _default_branches(store, [r.id for r in repos])
    atc = org.installations.get("atc")
    reader = _Reader(svc, atc.installation_id if atc else None, atc)
    control = next((r for r in repos if r.id == project.control_repo_id), None)
    control_facts = _control(reader, control, branches)
    products = [r for r in repos if r.id in set(project.repo_ids)]
    gone = sorted(set(project.repo_ids) - {r.id for r in products})
    return {
        "facts": 1,
        "read_at": dt.datetime.now(dt.UTC).isoformat(),
        "project": {
            "id": project.id,
            "name": project.name,
            "slug": project.slug,
            "status": project.status,
            "paused_reason": project.paused_reason,
        },
        "org": {"id": org.account_id, "login": org.login, "owner": org.role == "admin"},
        "installations": {
            app: None
            if inst is None
            else {
                "installation_id": inst.installation_id,
                "status": inst.status,
                "repository_selection": inst.repository_selection,
            }
            for app, inst in org.installations.items()
        },
        "board": _board(reader, project),
        "control_repo": control_facts,
        "repos": [
            *(
                _product(reader, r, branches, control_facts.get("profiles"), i)
                for i, r in enumerate(products)
            ),
            *(_gone(repo_id) for repo_id in gone),
        ],
        "labels_required": list(LABEL_NAMES),
        "runners": _runners(svc, store, wanted),
        "routes": _routes(project),
        "scaffold": {"ref": SETUP_SCAFFOLD_REF, "version": SETUP_SCAFFOLD_VERSION},
    }


class _Reader:
    """The GitHub reads as Autop ATC. `blocked` is the word every read
    answers without a call when no active ATC installation (or no token)
    is there to read with; the token itself is never kept."""

    def __init__(self, svc: Any, installation_id: int | None, inst: Any) -> None:
        self.svc = svc
        self.installation_id = installation_id
        self.blocked: str | None = None
        if inst is None or inst.status != "active":
            self.blocked = "unreadable"
            return
        try:  # one mint up front: an outage here costs no further call
            repo_auth.installation_token(svc, "atc", installation_id)
        except GitHubError as exc:
            self.blocked = _word(exc)

    def token(self) -> str:
        return repo_auth.installation_token(self.svc, "atc", self.installation_id).token

    def tree(self, repo: str, ref: str, *, recursive: bool = False):
        return queries.repo_tree(
            self.svc.apps,
            self.svc.github,
            self.installation_id,
            repo,
            ref,
            recursive=recursive,
        )

    def labels(self, repo: str) -> set[str] | None:
        return queries.repo_labels(
            self.svc.apps, self.svc.github, self.installation_id, repo, LABEL_NAMES
        )


def _word(exc: GitHubError) -> str:
    # The shared client retries malformed HTTP-200 GraphQL bodies as
    # unavailable; setup facts still distinguish unreadable data from outages.
    if isinstance(exc, GitHubUnavailable) and exc.status != 200:
        return "unavailable"
    return "not_found" if exc.status == 404 else "unreadable"


def _default_branches(store: WorkspaceStore, repo_ids: list[int]) -> dict[int, str]:
    # `github_repos` is platform scope (D20); the ids are the project's own,
    # already resolved through the workspace's organisation.
    with store.db.transaction() as conn:
        rows = conn.execute(
            "SELECT id, default_branch FROM github_repos WHERE id = ANY(%s)",
            (sorted(repo_ids),),
        ).fetchall()
    return {int(r["id"]): r["default_branch"] or "main" for r in rows}


def _repo_base(repo: Repo, branches: dict[int, str]) -> dict[str, Any]:
    return {
        "id": repo.id,
        "full_name": repo.full_name,
        "default_branch": branches.get(repo.id, "main"),
        "private": repo.private,
        "coverage": dict(repo.coverage),
        "covered": repo.covered,
    }


def _board(reader: _Reader, project: Project) -> dict[str, Any]:
    number, org = project.board_number, project.org_login
    if reader.blocked:
        return {"number": number, "error": reader.blocked}
    try:
        f = boardadmin.fields(reader.svc.github, reader.token(), org, number)
    except GitHubError as exc:
        if exc.status != 200:  # GraphQL NOT_FOUND / FORBIDDEN is a 200
            return {"number": number, "error": _word(exc)}
        error = "not_found" if "NOT_FOUND" in str(exc) else "unreadable"
        return {"number": number, "error": error}
    except BoardError:  # no board of that number, or an unreadable answer
        return {"number": number, "error": "not_found"}
    if f["project_id"] != project.board_node_id:  # never another board's fields
        return {"number": number, "error": "not_found"}
    health = boardadmin.health(f)
    return {
        "number": number,
        "title": f["title"],
        "url": f["url"],
        "closed": health["closed"],
        "ready": health["ready"],
        "fields": health["fields"],
    }


def _control(
    reader: _Reader, repo: Repo | None, branches: dict[int, str]
) -> dict[str, Any]:
    if repo is None:  # no longer a repository of the organisation
        return {"files": None, "profiles": None, "error": "not_found"}
    out = _repo_base(repo, branches)
    error = reader.blocked
    paths: set[str] = set()
    if error is None:
        try:
            read = reader.tree(repo.full_name, out["default_branch"], recursive=True)
            if read is None:
                error = "not_found"
            elif read[1]:  # a truncated listing proves no file absent
                error = "unreadable"
            else:
                paths = read[0]
        except GitHubError as exc:
            error = _word(exc)
    if error:
        return out | {"files": None, "profiles": None, "error": error}
    profiles = sorted(
        p[len("profile/") : -len(".md")]
        for p in paths
        if p.startswith("profile/") and p.endswith(".md") and p.count("/") == 1
    )
    files = {name: name in paths for name in CONTROL_FILES}
    return out | {"files": files, "profiles": profiles, "error": None}


def _product(
    reader: _Reader,
    repo: Repo,
    branches: dict[int, str],
    profiles: list[str] | None,
    index: int,
) -> dict[str, Any]:
    out = _repo_base(repo, branches) | {"archived": repo.archived}
    out["profile"] = (
        None if profiles is None else repo.full_name.split("/")[-1] in profiles
    )
    if index >= REPO_CAP:
        unchecked = {"missing": None, "unchecked": True}
        return out | {"files": None, "labels": unchecked, "error": "unchecked"}
    error = reader.blocked
    if error is None:
        try:
            read = reader.tree(repo.full_name, out["default_branch"])
            have = reader.labels(repo.full_name) if read is not None else None
            if read is None or have is None:
                error = "not_found"
            elif read[1]:
                error = "unreadable"
        except GitHubError as exc:
            error = _word(exc)
    if error:
        return out | {"files": None, "labels": None, "error": error}
    files = {name: name in read[0] for name in REPO_FILES}
    labels = {"missing": [n for n in LABEL_NAMES if n not in have], "unchecked": False}
    return out | {"files": files, "labels": labels, "error": None}


def _gone(repo_id: int) -> dict[str, Any]:
    """A project repository the organisation no longer holds (transferred
    or deleted): kept, by id only, as `not_found`; no name of another
    organisation's repository and no GitHub call."""
    return {
        "id": repo_id,
        "full_name": None,
        "default_branch": None,
        "private": None,
        "coverage": dict.fromkeys(APPS, False),
        "covered": False,
        "archived": None,
        "profile": None,
        "files": None,
        "labels": None,
        "error": "not_found",
    }


def _runners(svc: Any, store: WorkspaceStore, wanted: set[int]) -> list[dict]:
    window = 2 * svc.settings.runner_claim_wait_seconds + 15
    runner_store = runner_records.RunnerStore(store.db, store.workspace_id)
    with store.db.transaction() as conn:
        runners = runner_store.runners_in(conn)
    out = []
    for runner in runners:
        status = runner_records.status(runner, window)
        if status == "revoked":
            continue
        caps = runner.capabilities
        runtimes = [str(rt) for rt in caps.get("runtimes") or ()]
        auth = caps.get("runtime_auth") or {}
        login = {}
        # A runtime whose login failed leaves the claimable `runtimes`
        # (spec 029): its state is still the fact setup needs.
        for rt in [*runtimes, *(str(k) for k in auth if k not in runtimes)]:
            state = (auth.get(rt) or {}).get("state")
            login[rt] = state if state in STATES else "unreported"
        have = {int(i) for i in caps.get("repo_ids") or ()}
        out.append(
            {
                "id": runner.id,
                "name": runner.name,
                "status": status,
                "protocol": runner.protocol,
                "runtimes": runtimes,
                "login": login,
                "serves_project": wanted <= have,
            }
        )
    return out


def _routes(project: Project) -> dict[str, dict[str, Any]]:
    config = projectconfig.for_project(project)
    routes: dict[str, dict[str, Any]] = {}
    for flow in ROUTED_FLOWS:
        try:
            if flow == "issue_authoring":  # not a job kind: the purpose check
                full, reason = res.purpose_config(config, flow)
                if full is None:
                    raise Rejected(reason)
                wire = full.wire()
            else:
                wire = routing.flow_route(config, flow)["full"]
        except Rejected as exc:
            routes[flow] = {"ok": False, "provider": None, "model": None}
            routes[flow]["reason"] = str(exc)
            continue
        routes[flow] = {
            "ok": True,
            "provider": wire["provider"],
            "model": wire["model"],
            "reason": None,
        }
    return routes
