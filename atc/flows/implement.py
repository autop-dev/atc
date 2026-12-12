"""Building an `implement` job: the plane's half of the core's `implement`.

Ported from dispatcher.py `implement` (the pre-dispatch part: branch naming,
issue body read, `_stage_spec_for_implement`'s spec resolution) and specrefs.py
(`SPEC_LINE_RE`, `parse_spec_ref`, `fetch_spec_files`, `extract_story`).
Everything is read with the ATC App's installation token on the project's
organisation; the runner receives the result in the packet (D33) because its
per-job Coder token is narrowed to the job's own repository.

The spec guard is the core's, kept deliberately: the `Spec:` line comes from an
issue body anyone who can open or edit an issue controls, and what it points to
becomes the coder's binding scope. So the spec is read only from the project's
own control repo; any other repo is a `spec_error`, never a fetch.

The same holds for the feature's declared inputs (`spec_inputs`): read at the
pin, from the control repo only, and gated to the protocol that stages them.
The pre-review and PR repair jobs ship the same object (`followup_spec`,
control C39), resolved from the worked issue's current pin.

The route is the project's resolved implement route (`atc.routing`, the
core's resolver and its `purpose_config` gate).
"""

from __future__ import annotations

import posixpath
import re
import uuid
from collections.abc import Callable, Mapping
from typing import Any

from atc import projectconfig, protocol, routing
from atc.db import Rejected
from atc.flows import read_repos, spec_inputs
from atc.flows.implementation_hold import _ready
from atc.github import issues, queries, repo_auth
from atc.github.client import GitHubError, GitHubUnavailable
from atc.services import Services
from atc.store import intake
from atc.store.records import JobRecord, Project

SPEC_LINE_RE = re.compile(
    r"^Spec:\s*(?:(?P<owner>[A-Za-z0-9_.-]+)/(?P<repo>[A-Za-z0-9_.-]+))?"
    r"@(?P<sha>[0-9a-fA-F]{40}):(?P<path>[^\s#]+\.md)#user-story-(?P<story>\d+)\s*$",
    re.MULTILINE,
)
_STORY_HEADING_RE = re.compile(r"^###\s+User Story\s+(\d+)\b.*$", re.MULTILINE)
_NEXT_HEADING_RE = re.compile(r"^#{2,3}\s", re.MULTILINE)
CONSTITUTION_PATH = ".specify/memory/constitution.md"
CONVENTIONS = {
    "label": "autop",
    "question_label": "blocked-on-question",
    "marker": "<!-- autop -->",
    "compliance": "autop-compliance",
    "review_complete": "<!-- autop-review-complete -->",
}


def extract_story(spec_md: str, n: int) -> str:
    for m in _STORY_HEADING_RE.finditer(spec_md or ""):
        if int(m.group(1)) != n:
            continue
        tail = spec_md[m.end() :]
        nxt = _NEXT_HEADING_RE.search(tail)
        return (m.group(0) + (tail[: nxt.start()] if nxt else tail)).rstrip() + "\n"
    return ""


def _atc_installation(svc: Services, account_id: int) -> int:
    with svc.database().transaction() as conn:
        inst = intake.live_installation(conn, "atc", account_id)
    if inst is None or inst.status != "active":
        raise Rejected("install the Autop ATC App on this organisation first")
    return inst.installation_id


def _repo_name(svc: Services, repo_id: int) -> str:
    with svc.database().transaction() as conn:
        row = conn.execute(
            "SELECT full_name FROM github_repos WHERE id = %s", (repo_id,)
        ).fetchone()
    if row is None:
        raise Rejected("unknown repository")
    return row["full_name"]


def resolve_spec(
    svc: Services,
    installation_id: int,
    control_repo: str,
    body: str,
    *,
    control_repo_id: int | None = None,
    with_inputs: bool = False,
    spec_only: bool = False,
) -> tuple[dict[str, Any] | None, str]:
    """(spec, error). No `Spec:` line → (None, ""). `with_inputs` adds the
    feature's declared inputs (`spec_inputs`) to `files`; any failure to read
    or validate them is a spec error, so the job never starts without them.
    `spec_only` reads `spec.md` alone (the post-release follow-up context)."""
    m = SPEC_LINE_RE.search(body or "")
    if m is None:
        return None, ""
    token = (
        svc.apps["atc"]
        .installation_token(installation_id, repository_ids=[control_repo_id])
        .token
        if control_repo_id is not None
        else repo_auth.token_for_repo(svc, installation_id, control_repo)
    )
    owner_repo = f"{m['owner']}/{m['repo']}" if m["owner"] is not None else None
    ref_line = (
        f"Spec: {control_repo}@{m['sha'].lower()}:{m['path']}#user-story-{m['story']}"
    )
    if owner_repo is not None and owner_repo.lower() != control_repo.lower():
        if control_repo_id is None:
            return (
                None,
                "the Spec: line names a repository that is not this project's control repo",
            )
        try:
            named_repo_id = queries.repository_id(
                svc.apps, svc.github, installation_id, owner_repo, token=token
            )
        except GitHubUnavailable:
            raise
        except GitHubError as exc:
            return (
                None,
                "the Spec: line's repository could not be verified "
                f"(GitHub answered {exc.status})",
            )
        if named_repo_id != control_repo_id:
            return (
                None,
                "the Spec: line names a repository that is not this project's control repo",
            )
    if not queries.plain_path(m["path"]):
        return None, "the Spec: line's path is not a plain path in the control repo"
    sha, story = m["sha"].lower(), int(m["story"])
    feature_dir = posixpath.dirname(m["path"])
    files: dict[str, str] = {}
    for name in ("spec.md",) if spec_only else ("spec.md", "plan.md", "tasks.md"):
        text = queries.repo_file(
            svc.apps,
            svc.github,
            installation_id,
            control_repo,
            posixpath.join(feature_dir, name),
            sha,
            token=token,
        )
        if name == "spec.md" and text is None:
            return None, f"{ref_line} is unreachable"
        files[name] = text or ""
    if spec_only:
        return {"ref_line": ref_line, "story": story, "files": files}, ""
    files["constitution.md"] = (
        queries.repo_file(
            svc.apps,
            svc.github,
            installation_id,
            control_repo,
            CONSTITUTION_PATH,
            sha,
            token=token,
        )
        or ""
    )
    if with_inputs:

        def read(path: str, cap: int) -> bytes | None:
            try:
                return queries.repo_bytes(
                    svc.apps,
                    svc.github,
                    installation_id,
                    control_repo,
                    posixpath.join(feature_dir, path),
                    sha,
                    cap,
                    token=token,
                )
            except GitHubUnavailable:
                raise  # an outage is not a bad spec: refuse to build the job
            except GitHubError as exc:
                raise spec_inputs.SpecInputError(
                    f"{path} is unreadable ({exc.status})"
                ) from None

        try:
            files.update(spec_inputs.resolve(read) or {})
        except spec_inputs.SpecInputError as exc:
            return None, f"{ref_line}: {exc}"
    return {
        "ref_line": ref_line,
        "story": story,
        "story_text": extract_story(files["spec.md"], story),
        "files": files,
    }, ""


def followup_spec(
    svc: Services,
    installation_id: int,
    control_repo: str,
    repo: str,
    issue_number: int | None,
    *,
    control_repo_id: int | None = None,
    body: str | None = None,
    token: str | None = None,
) -> dict[str, Any] | None:
    """The `spec` a pre-review or repair job on the worked issue ships (control
    C39): implement's object, declared inputs included, resolved from the
    issue's current `Spec:` pin at build time, so a re-pinned issue gives the
    repair the new commit's files. `body` skips the issue read when the caller
    already holds it. No issue, an unreadable one, a pull request (a closing
    reference to a PR number) or no `Spec:` line → None (the job builds as
    before); a spec or input error refuses the job with implement's bounded
    `spec_error` text."""
    if body is None:
        if issue_number is None:
            return None
        issue = queries.issue(
            svc.apps,
            svc.github,
            installation_id,
            repo,
            issue_number,
            token=token
            if token is not None
            else repo_auth.token_for_repo(svc, installation_id, repo),
        )
        if not isinstance(issue, dict) or "pull_request" in issue:
            return None
        body = issue.get("body")
    spec, error = resolve_spec(
        svc,
        installation_id,
        control_repo,
        body or "",
        control_repo_id=control_repo_id,
        with_inputs=True,
    )
    if error:
        raise Rejected(error)
    return spec


def ship_spec(packet: dict[str, Any], spec: Mapping[str, Any] | None) -> None:
    """Put a follow-up job's `spec` in its packet and gate it to the protocol
    whose runner stages it for that kind (`protocol.REPAIR_SPEC`)."""
    if spec is None:
        return
    packet["spec"] = dict(spec)
    packet["min_protocol"] = max(
        int(packet.get("min_protocol") or 0),
        protocol.REPAIR_SPEC,
    )


RESUME_MAX_ATTEMPTS = 2  # the core's config.IMPLEMENT_RESUME_MAX_ATTEMPTS
RESUME_MAX_TURNS = 120  # config.IMPLEMENT_RESUME_MAX_TURNS


def recovery_state(
    svc: Services, project: Project, repo_id: int, key: str, branch: str
) -> dict[str, Any]:
    """What earlier attempts at this issue left for the next one (D39): the
    branch heads a runner created (the core's receiver-ownership ledger), the
    resume budget still unspent since the last PR (`{key}:publication`), and
    the consecutive wall-clock timeouts (the timeout-publication attempt).
    Read from this workspace's own job history only.

    Owned heads also come from Autop Coder pushes to the branch (C32,
    `intake_push`), newest first: a run whose lease was lost after it pushed
    never reports its head, and without them the next run would read its
    own commits as foreign. The runner only matches the current remote head,
    so the newest ten pushes leave the packet's twenty room for reported
    heads."""
    with svc.database().transaction() as conn:
        pushed = conn.execute(
            """
            SELECT head_sha FROM pushed_branch_heads
            WHERE workspace_id = %s AND project_id = %s AND repo_id = %s
              AND branch = %s
            ORDER BY pushed_at DESC LIMIT 10
            """,
            (project.workspace_id, project.id, repo_id, branch),
        ).fetchall()
        rows = conn.execute(
            """
            SELECT a.outcome FROM attempts a
            JOIN jobs j ON j.workspace_id = a.workspace_id AND j.id = a.job_id
            WHERE j.workspace_id = %s AND j.project_id = %s AND j.kind = 'implement'
              AND j.repo_id = %s
              AND (j.idempotency_key = %s OR j.idempotency_key LIKE %s)
              AND a.state IN ('succeeded', 'failed')
            ORDER BY a.updated_at DESC LIMIT 50
            """,
            (project.workspace_id, project.id, repo_id, key, f"{key}:terminal:%"),
        ).fetchall()
    outcomes = [dict(r["outcome"] or {}) for r in rows]
    owned = [str(r["head_sha"]) for r in pushed] + [
        str(o["branch_head"])
        for o in outcomes
        if o.get("branch_owner") == "runner" and o.get("branch_head")
    ]
    resumes_used = 0
    for o in outcomes:
        if o.get("pr"):
            break  # a published PR resets the publication-recovery counter
        resumes_used += int(o.get("resume_attempts_used") or 0)
    timeouts = 0
    durations: list[int] = []
    last_gate = ""
    for o in outcomes:
        run = o.get("run") or {}
        if run.get("subtype") != "timeout":
            break
        timeouts += 1
        durations.append(
            int(run.get("elapsed_seconds") or run.get("timeout_seconds") or 0)
        )
        last_gate = last_gate or str(run.get("last_gate") or "")
    return {
        "owned_branch_heads": list(dict.fromkeys(owned))[:20],
        "resume": {
            "attempts_left": max(0, RESUME_MAX_ATTEMPTS - resumes_used),
            "max_turns": RESUME_MAX_TURNS,
        },
        "timeout_attempt": timeouts + 1,
        # For the timeout-cap hand-off (oldest first, as the core rendered it).
        "timeout_durations": list(reversed(durations)),
        "timeout_last_gate": last_gate,
    }


BUILD_HOLDS = ("needs-human", "human-task", "blocked-on-question")


def _unverified(number: int, why: str) -> Rejected:
    return Rejected(
        f"could not verify the holds on #{number} ({why}); no new implement run"
    )


def _hold_labels(issue: dict[str, Any]) -> set[str] | None:
    """The issue's label names; None when the list is not readable (a
    missing list or an entry without a name), never a partial set."""
    labels = issue.get("labels")
    if not isinstance(labels, list):
        return None
    names = [label.get("name") if isinstance(label, dict) else None for label in labels]
    if not all(isinstance(name, str) and name for name in names):
        return None
    return set(names)


def _refuse_held(
    svc: Services,
    token: str | Callable[[str], str],
    repo: str,
    number: int,
    issue: Any,
    allowed: set[str],
    relations: str | None = None,
) -> None:
    """Refuse a fresh implement run of a held issue (control spec 026 US2):
    a hold label, a `human-task` root epic, or a hold that cannot be read
    (unknown is not clear). Every caller (console re-run, sweep pick, P0
    webhook, question resume) gets the same reason; the labels come from the
    issue the builder already read."""
    from atc.github import reads

    labels = _hold_labels(issue) if isinstance(issue, dict) else None
    if labels is None:
        raise _unverified(number, "issue unreadable")
    for label in BUILD_HOLDS:
        if label in labels:
            raise Rejected(
                f"#{number} carries the {label} label — remove it and return "
                "the card to Todo before re-running"
            )
    try:
        root = reads.root_epic(
            svc.github,
            token,
            repo,
            number,
            strict=True,
            within=allowed,
            relations=relations,
            payload=issue,
        )
    except reads.HiddenParent:
        raise _unverified(number, "parent not readable") from None
    except GitHubError:
        raise _unverified(number, "parent lookup failed") from None
    if root is not None and "human-task" in root["labels"]:
        raise Rejected(
            f"#{number} belongs to human-task epic {root['ref']} — no new "
            "implement run; to lift the hold, remove the human-task label from "
            f"{root['ref']} and return the card to Todo before re-running"
        )


def build_job(
    svc: Services,
    project: Project,
    repo_id: int,
    issue_number: int,
    priority: str,
    *,
    base: str | None = None,
    epic: str | None = None,
    direct: bool = False,
    recover: Mapping[str, Any] | None = None,
) -> JobRecord:
    """The implement job for one issue of one of the project's repos. `base`
    is the branch the PR targets (an epic's integration branch for its
    sub-issues; the repo's default branch when None). `direct` marks the P0
    webhook path (the core's `request_implement(direct=True)`), the one path
    the unchanged-terminal cap does not stop.

    `recover` (`{"sha", "branch", "runner_id"}`, from `credential_recovery`)
    builds the no-agent exact-SHA recovery instead (core 5885ecf, D78):
    addressed to the runner holding the kept checkout and gated to protocol
    `RECOVER`. Without it, an issue with a pending recovery is refused — the
    one rule that keeps every path (sweep, webhook, console) from starting a
    fresh agent over a commit that only needs republishing."""
    if repo_id not in {*project.repo_ids, project.control_repo_id}:
        raise Rejected("repo_id must be one of the project's repositories")
    config = projectconfig.for_project(project)
    route = routing.flow_route(config, "implement")
    installation_id = _atc_installation(svc, project.account_id)
    repo = _repo_name(svc, repo_id)
    if recover is None:
        from atc.flows import credential_recovery

        with svc.database().transaction() as conn:
            if credential_recovery.pending(
                conn, project.workspace_id, project.id, repo, issue_number
            ):
                raise Rejected(
                    "an exact-SHA credential recovery of this issue's kept "
                    "commit is pending; no new implement run"
                )
    control = _repo_name(svc, project.control_repo_id)
    try:
        token = (
            svc.apps["atc"]
            .installation_token(installation_id, repository_ids=[repo_id])
            .token
        )
    except GitHubError:
        if recover is not None:
            raise
        # No token, no read: the holds are as unknown as on a failed read.
        raise _unverified(issue_number, "issue unreadable") from None
    try:
        issue = queries.issue(
            svc.apps, svc.github, installation_id, repo, issue_number, token=token
        )
    except (GitHubUnavailable, ValueError):  # an outage or a body not JSON
        if recover is not None:
            raise
        # Unknown is not clear (spec 026 FR-007): refused like a failed walk.
        raise _unverified(issue_number, "issue unreadable") from None
    body = issue.get("body") if isinstance(issue, dict) else None
    if isinstance(issue, dict) and "pull_request" in issue:
        raise Rejected(f"#{issue_number} is a pull request, not an issue")
    from atc.flows import epic_routing

    def token_for_repo(name: str) -> str:
        return (
            token
            if name.casefold() == repo.casefold()
            else repo_auth.token_for_repo(svc, installation_id, name)
        )

    allowed = epic_routing.project_repos(svc, project)
    try:
        relations = repo_auth.relationship_token(
            svc,
            installation_id,
            [*project.repo_ids, project.control_repo_id],
        )
    except GitHubError:
        if recover is not None:
            raise
        raise _unverified(issue_number, "parent lookup failed") from None
    if recover is None:
        # A recovery republishes a kept commit and re-checks holds there.
        _refuse_held(
            svc,
            token_for_repo,
            repo,
            issue_number,
            issue,
            allowed,
            relations,
        )
    base, epic = epic_routing.resolve(
        svc.github,
        token_for_repo,
        repo,
        issue_number,
        allowed,
        body=body or "",
        base=base,
        epic=epic,
        relations=relations,
        issue=issue,
    )
    spec, spec_error = (
        (None, "")
        if body is None
        # A recovery starts no agent and stages nothing (D78): no inputs.
        else resolve_spec(
            svc,
            installation_id,
            control,
            body,
            control_repo_id=project.control_repo_id,
            with_inputs=recover is None,
        )
    )
    packet = {
        "issue": {"number": issue_number, "body": body},
        "priority": priority,
        "branch": f"feat/issue-{issue_number}",
        "base": base,
        # The parent epic the sweep picked this under: its live run covers
        # every sibling (the core's whole-epic lock).
        "epic": epic,
        "route": route,
        "prompt_append": config.prompt_append("implement"),
        "question_mentions": list(config.question_mentions_for(repo)),
        "spec": spec,
        "spec_error": spec_error,
        "conventions": CONVENTIONS,
        **recovery_state(
            svc,
            project,
            repo_id,
            f"implement:{repo_id}#{issue_number}",
            f"feat/issue-{issue_number}",
        ),
    }
    if direct:
        # A plane-only gate input, like `timeout_durations`; the runner
        # ignores it.
        packet["direct"] = True
    if recover is not None:
        # The runner never starts an agent for this packet; only the named
        # runner may claim it, and only over protocol 4 (`LeaseStore.claim_next`).
        packet["recover"] = {
            "sha": str(recover["sha"]),
            "branch": str(recover["branch"]),
        }
        packet["runner_id"] = str(recover["runner_id"])
        packet["min_protocol"] = protocol.RECOVER
    try:
        pre_route = routing.flow_route(config, "pre_review")
    except Rejected:
        pre_route = None
    if pre_route is not None:
        # C15: the coder self-reviews and opens a draft. Independent review
        # and repair get their own lease after publication; do not send C12's
        # local-review field, which would defer draft creation on the runner.
        packet["min_protocol"] = protocol.DRAFT_FIRST
        # C101: that pre-review runs the dedicated code review, so the coder
        # need not. `outcomes_implement._published` enqueues it on the same
        # route check. An older runner ignores the key and reviews in full.
        packet["pre_review_follows"] = True
    if spec is not None and spec_inputs.MANIFEST in spec["files"]:
        # An older runner stages only the four documents; it must not claim.
        packet["min_protocol"] = max(
            int(packet.get("min_protocol") or 0),
            protocol.SPEC_INPUTS,
        )
    if epic and base is None:
        packet["epic_direct"] = True
        packet["min_protocol"] = max(
            int(packet.get("min_protocol") or 0), protocol.EPIC_DIRECT
        )
    if recover is None:
        try:
            blockers = issues.blocked_by(svc.github, relations, repo, issue_number)
        except (GitHubError, ValueError):
            blockers = None
        if not isinstance(blockers, list) or any(
            not isinstance(row, dict)
            or row.get("state") not in {"open", "closed"}
            or (row["state"] == "open" and _ready(row) is not False)
            for row in blockers or ()
        ):
            packet["min_protocol"] = max(
                int(packet.get("min_protocol") or 0), protocol.READY_BLOCKER
            )
    read_repos.add(packet, svc, project, config, repo, base, token_for_repo)
    return JobRecord(
        id=str(uuid.uuid4()),
        idempotency_key=f"implement:{repo_id}#{issue_number}",
        project_id=project.id,
        kind="implement",
        target=f"{repo}#{issue_number}",
        priority=priority,
        state="queued",
        packet=packet,
        repo_id=repo_id,
        runtime=route["full"].get("provider"),
        mutating=True,
    )
