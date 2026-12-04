"""Building an `epic_finalize` job: the plane's checks before the landing PR.

Ported from dispatcher.py @48839d0 `epic_finalize` (11445) up to the worktree:
the execution-time re-check of the epic's `Blocked-by:` refs
(`_open_epic_blockers` 2866 with boardsweep.py `parse_blockers` 267, fail
closed: an unreadable blocker still blocks), the integration branch's
existence on origin, and the already-merged short cut (`_merged_pr_number`).
A `human-task` epic is refused (core 5484f86, #433). Spec 300 with D94's
narrower rule: open blockers that are all issues labelled `human-task`
(deploy-time steps) no longer refuse the job — they ride in the packet as
`deploy_blockers`, and the settle gates the published PR with them
(`deploy_gate`). Read as Autop ATC.
The deferral comment, the needs-human escalations and the attempt cap are
phase-4 plane actions; here a failed check refuses the job with the core's
reason.

Spec 012 (control C36, C14): an epic planned in one repository (typically
the control repo) releases from the integration branch of each product
repository it names. `build_epic_finalize_job(..., epic_repo_id=...)` builds
one such per-target job: the epic is read (labels, blockers relative to its
own repo) where it lives, the branch where it is released, and the packet
names the epic's repository so the runner writes a qualified reference.
`Escalate` is the refusal a person must resolve; the sweep posts it once.
"""

from __future__ import annotations

import re
import uuid
from collections.abc import Callable, Mapping
from typing import Any

from atc import projectconfig, protocol, routing
from atc.db import Rejected
from atc.flows import boardrules as rules
from atc.flows import implement, read_repos
from atc.flows.review import Reads
from atc.github import issues, queries
from atc.github.client import GitHubError
from atc.redact import redact_text
from atc.services import Services
from atc.store import intake
from atc.store.records import JobRecord, Project

_BLOCKED_LINE_RE = re.compile(r"^\s*blocked[- ]by:\s*(.+?)\s*$", re.IGNORECASE)
_BLOCKED_REF_RE = re.compile(r"(?:([\w.-]+/[\w.-]+))?#(\d+)")
_INTEGRATION_BRANCH_RE = re.compile(
    r"Integration branch:\s*`?(epic/[A-Za-z0-9._/-]+?)`?\s*$", re.MULTILINE
)
TITLE_CHARS = 256
EXCERPT_BYTES = 2_048
_MACHINE_LINE_RE = re.compile(
    r"^\s*(?:spec|blocked[- ]by|integration branch|integration repositories|release order):",
    re.IGNORECASE,
)
_HTML_COMMENT_RE = re.compile(r"<!--.*?-->", re.DOTALL)
_BLANK_RUN_RE = re.compile(r"\n{3,}")


# The three vendor Apps every release repository must be covered by.
RELEASE_APPS = ("atc", "coder", "reviewer")


class Escalate(Rejected):
    """A refusal no retry fixes: the caller escalates it on the epic once
    (`policy_id` keys the escalation) instead of noting it every sweep."""

    def __init__(self, policy_id: str, message: str):
        super().__init__(message)
        self.policy_id = policy_id


def release_repo(svc: Services, project: Project, name: str) -> int:
    """The project repository `name` an epic may release into: one of the
    project's own repos, owned by the project's organisation and covered by
    all three Apps. Anything else is refused (projects are organisation-bound)."""
    with svc.database().transaction() as conn:
        row = conn.execute(
            "SELECT id, account_id FROM github_repos WHERE lower(full_name) = lower(%s)",
            (name,),
        ).fetchone()
        if (
            row is None
            or int(row["account_id"]) != project.account_id
            or int(row["id"]) not in {*project.repo_ids, project.control_repo_id}
        ):
            raise Escalate(
                "epic-release-target",
                f"Epic release refused: `{name}` is not a repository of this "
                f"project's organisation `{project.org_login}`.",
            )
        missing = [
            app
            for app in RELEASE_APPS
            if intake.covering_installation(conn, app, int(row["id"])) is None
        ]
    if missing:
        raise Escalate(
            "epic-release-target",
            f"Epic release refused: `{name}` is not covered by the Autop "
            f"{', '.join(missing)} App installation(s).",
        )
    return int(row["id"])


def branch_repos(
    svc: Services, project: Project, token: str | Callable[[str], str], branch: str
) -> list[str]:
    """Every project repository (the control repo included) where `branch`
    exists — the shared integration-branch name's evidence of the release
    set. A failed read other than 404 raises (callers defer, fail closed)."""
    found = []
    for repo_id in sorted({*project.repo_ids, project.control_repo_id}):
        name = implement._repo_name(svc, repo_id)
        try:
            svc.github.request(
                "GET",
                f"/repos/{name}/branches/{branch}",
                what="GET /repos/{repo}/branches/{branch}",
                bearer=token(name) if callable(token) else token,
            )
        except GitHubError as exc:
            if exc.status != 404:
                raise
            continue
        found.append(name)
    return found


def counter_key(repo: str, packet: dict, number: int) -> str:
    """The attempt counter of one finalize: a per-target release of an epic
    in another repository counts apart from that repository's own issues."""
    epic_repo = packet.get("epic_repo")
    if epic_repo:
        return f"epicfinal:{repo}<{epic_repo}#{number}"
    return f"epicfinal:{repo}#{number}"


def reset_finalize_counters(
    conn: Any, workspace_id: str, project_id: str, repo: str, number: int
) -> None:
    """Every finalize attempt counter of the epic `repo#number`: its own
    repository's and each per-target release's (`counter_key`). The retry cap
    tells a person to "trigger a new finalize attempt once the problem is
    resolved"; only a successful finalize reset these, so removing
    `needs-human` re-escalated on the next sweep (atc#154, 2026-10-12)."""
    escaped = repo.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    conn.execute(
        "DELETE FROM retry_state WHERE workspace_id = %s AND scope = %s "
        "AND (state_key = %s OR state_key LIKE %s ESCAPE '\\' OR state_key = %s)",
        (
            workspace_id,
            str(project_id),
            f"epicfinal:{repo}#{int(number)}",
            f"epicfinal:%<{escaped}#{int(number)}",
            f"epicfindings-rounds:{repo.lower()}#{int(number)}",
        ),
    )


def parse_blockers(body: str, own_repo: str) -> list[str]:
    refs: list[str] = []
    for line in (body or "").splitlines():
        m = _BLOCKED_LINE_RE.match(line)
        if not m:
            continue
        for repo, num in _BLOCKED_REF_RE.findall(m.group(1)):
            refs.append(f"{repo or own_repo}#{num}")
    return refs


def open_blockers(reads: Reads, body: str, number: int) -> list[str]:
    return [ref for ref, _task in open_blocker_labels(reads, body, number)]


def open_blocker_labels(reads: Reads, body: str, number: int) -> list[tuple[str, bool]]:
    """Each open (or unreadable — fail closed) blocker, and whether it is
    known to be an issue labelled `human-task` (an unreadable one is not)."""
    out = []
    try:
        native = issues.blocked_by(reads.svc.github, reads.token, reads.repo, number)
    except GitHubError:
        raise Rejected("blockers unreadable — finalize deferred") from None
    native_refs = []
    for blocker in native:
        if not isinstance(blocker, dict) or type(blocker.get("number")) is not int:
            raise Rejected("blockers unreadable — finalize deferred")
        url = str(blocker.get("repository_url") or "")
        if not url:
            raise Rejected("blockers unreadable — finalize deferred")
        repo = "/".join(url.rsplit("/", 2)[-2:])
        native_refs.append(f"{repo}#{blocker['number']}")
    for ref in dict.fromkeys([*parse_blockers(body, reads.repo), *native_refs]):
        repo, _, num = ref.partition("#")
        found = queries.issue(
            reads.svc.apps,
            reads.svc.github,
            reads.installation_id,
            repo,
            int(num),
            token=reads.token_for_repo(repo),
        )
        if not isinstance(found, dict) or found.get("state") != "closed":
            task = (
                isinstance(found, dict)
                and "pull_request" not in found
                and any(
                    isinstance(x, dict) and x.get("name") == "human-task"
                    for x in found.get("labels") or []
                )
            )
            out.append((ref, task))
    return out


def _clip_bytes(text: str, limit: int) -> str:
    marker = "…[truncated]"
    encoded = text.encode()
    if len(encoded) <= limit:
        return text
    prefix = encoded[: limit - len(marker.encode())].decode("utf-8", errors="ignore")
    return prefix + marker


def epic_context(epic: Mapping[str, Any]) -> dict[str, str]:
    """Bound untrusted epic text for a token that cannot read its source repo."""
    title = redact_text(str(epic.get("title") or ""), max_len=TITLE_CHARS)
    body = _HTML_COMMENT_RE.sub("", str(epic.get("body") or ""))
    body = "\n".join(
        line for line in body.splitlines() if not _MACHINE_LINE_RE.match(line)
    )
    body = _BLANK_RUN_RE.sub("\n\n", body).strip()
    # Spec 071: packet text crosses the token's scope, so untrusted issue text
    # is redacted and byte-bounded before it enters the durable job record.
    excerpt = _clip_bytes(redact_text(body), EXCERPT_BYTES)
    return {"epic_title": title, "epic_excerpt": excerpt}


def build_epic_finalize_job(
    svc: Services,
    project: Project,
    repo_id: int,
    issue: int,
    *,
    branch: str | None = None,
    priority: str = "P1",
    epic_repo_id: int | None = None,
    releases: int = 1,
    release_repos: tuple[str, ...] | list[str] = (),
    release_order: tuple[str, ...] | list[str] = (),
) -> JobRecord:
    """`repo_id` is where the release PR opens; `epic_repo_id` (spec 012)
    where the epic issue lives when that is another repository, with
    `releases` the epic's number of release repositories."""
    reads = Reads(svc, project, repo_id)
    cross = epic_repo_id is not None and epic_repo_id != repo_id
    # Planned by the sweep as one of an epic's releases (any repo but the
    # epic's own, or its own among several): the spec-012 packet.
    planned = cross or (epic_repo_id is not None and releases > 1)
    epic_reads = Reads(svc, project, epic_repo_id) if cross else reads
    if cross:
        release_repo(svc, project, reads.repo)
    epic = queries.issue(
        svc.apps,
        svc.github,
        epic_reads.installation_id,
        epic_reads.repo,
        issue,
        token=epic_reads.token,
    )
    if not isinstance(epic, dict):
        raise Rejected("epic body unreadable — finalize deferred")
    if "pull_request" in epic:
        raise Rejected(f"#{issue} is a pull request, not an epic")
    labels = {str(label.get("name")) for label in epic.get("labels") or []}
    if "needs-human" in labels:
        raise Rejected("already needs-human")
    if "human-task" in labels:
        # 5484f86 (#433): a person owns a human-task epic end to end; no path
        # (sweep, issue-closed webhook, console) opens its finalizing PR.
        raise Rejected("human-task epic — a person owns its finalize")
    body = str(epic.get("body") or "")
    if epic_repo_id is None and rules.direct_repos(body, rules._owner(reads.repo)):
        raise Rejected("epic with direct repositories — the sweep releases it")
    if not branch:
        m = _INTEGRATION_BRANCH_RE.search(body)
        branch = m.group(1) if m else ""
    if not branch or not branch.startswith("epic/"):
        raise Rejected("no epic/* integration branch named for this epic")
    if epic_repo_id is None:
        listed = rules.integration_repos(body, rules._owner(reads.repo)) or []
        others = [n for n in listed if n.lower() != reads.repo.lower()] or [
            n
            for n in branch_repos(svc, project, reads.token_for_repo, branch)
            if n.lower() != reads.repo.lower()
        ]
        if others:
            # Never open the release in the epic's own repo for work that
            # landed elsewhere (nor a `Closes #N` that would end a
            # multi-repository release early): the sweep plans the set.
            raise Rejected(
                "cross-repository epic — the sweep releases it in " + ", ".join(others)
            )
    blocked = open_blocker_labels(epic_reads, body, issue)
    deferring = [ref for ref, task in blocked if not task]
    if deferring:
        raise Rejected(f"finalize deferred — open blockers: {', '.join(deferring)}")
    deploy_blockers = sorted(ref for ref, _task in blocked)
    token = reads.token
    try:
        svc.github.request(
            "GET",
            f"/repos/{reads.repo}/branches/{branch}",
            what="GET /repos/{repo}/branches/{branch}",
            bearer=token,
        )
    except GitHubError as exc:
        if exc.status != 404:
            raise
        merged = svc.github.request(
            "GET",
            f"/repos/{reads.repo}/pulls",
            what="GET /repos/{repo}/pulls",
            bearer=token,
            params={"state": "closed", "head": f"{reads.repo.split('/')[0]}:{branch}"},
        ).json()
        number = next((p.get("number") for p in merged if p.get("merged_at")), None)
        if number:
            raise Rejected(
                f"{branch} already merged via PR #{number}; nothing to finalize"
            ) from None
        raise Escalate(
            "epic-finalize-branch-missing",
            f"Epic-finalize cannot find integration branch `{branch}` on origin — "
            "needs a human",
        ) from None
    config = projectconfig.for_project(project)
    route = routing.flow_route(config, "epic_finalize")
    packet: dict = {
        "issue": issue,
        "branch": branch,
        "route": route,
        "prompt_append": config.prompt_append("epic_finalize"),
        "conventions": implement.CONVENTIONS,
        # Spec 300: the open human-task blockers the PR opens past.
        "deploy_blockers": deploy_blockers,
        **epic_context(epic),
    }
    key = f"epic_finalize:{repo_id}#{issue}"
    if planned:
        # Spec 012: the runner names the epic as `owner/repo#N`; one release
        # repository closes it on merge, several leave the close to the
        # plane once every release has merged (`epic_release`).
        packet.update(
            epic_repo=epic_reads.repo,
            epic_repo_id=epic_repo_id,
            closes=releases <= 1,
            releases=releases,
            release_repos=list(release_repos),
            release_order=list(release_order),
            min_protocol=protocol.CROSS_REPO_EPIC,
        )
        key = f"epic_finalize:{repo_id}<{epic_repo_id}#{issue}"
    read_repos.add(
        packet, svc, project, config, reads.repo, branch, reads.token_for_repo
    )
    return JobRecord(
        id=str(uuid.uuid4()),
        idempotency_key=key,
        project_id=project.id,
        kind="epic_finalize",
        # The epic's ref: the whole-epic lock covers it and its children.
        target=f"{epic_reads.repo}#{issue}",
        priority=priority,
        state="queued",
        packet=packet,
        repo_id=repo_id,
        runtime=route["full"].get("provider"),
        mutating=True,
    )
