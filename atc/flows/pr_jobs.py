"""Building the PR/issue repair jobs: `ci_fix`, `conflict_fix`, `address_review`,
`apply_suggestion`, `address_issue_comment` (D37).

The plane's half of the core's flows (dispatcher.py @48839d0 `ci_fix` 11157,
`conflict_fix` 11321, `address_review` 11635, `apply_suggestion` 15324,
`address_issue_comment` 12562) before dispatch: it reads the GitHub context
with its ATC token and ships it; the runner does clone/agent/push.

Kept here: the hold-label gates, the fork refusal (the coder cannot push to a
fork), the default-branch-head refusal (a release PR's head is `main`), the
reviewer-round classification (`bot_round_needs_no_run`, 12362: no
BLOCKING finding, or this plane's own policy hold, is a human's call and never
costs a run), the forwarded feedback (a bot round's BLOCKING lines unless its
format drifted), the failing-check excerpt, the suggestion parse, and the
mention context. Every one ships the worked issue's pinned `spec`, declared
inputs included (`implement.followup_spec`, control C39): the issue the PR
closes, or the commented issue itself. Deferred to phase 4, because they are
intake/scheduler state:
attempt counters and caps with their escalations, feedback reservations, the
retry-progress gate, reactions, statuses and the refusal comments.

Routes are the project's resolved routing (`atc.routing`).
"""

from __future__ import annotations

import uuid
from typing import Any

from atc import projectconfig, routing
from atc.db import Rejected
from atc.flows import (
    arbitration,
    arbitration_outcome,
    comment_guard,
    comment_intake,
    implement,
    mention_context,
    read_repos,
    rubric,
    scope_handoff,
    spec_defect,
    suggestions,
)
from atc.flows import review_context as rc
from atc.flows.review import Reads
from atc.github import pulls, queries, threads
from atc.github import reads as github_reads
from atc.github.client import GitHubError
from atc.services import Services
from atc.store.records import JobRecord, Project
from atc.store.verdicts import VerdictStore

MENTION_CONTEXT_MAX_BYTES = 16_000
MENTION_CONVERSATION_FALLBACK = 5


def bot_round_needs_no_run(
    feedback: str, *, policy_hold: bool = False, gate: str = "blocking"
) -> bool:
    """A trusted reviewer verdict the coder has nothing to do about (the core's
    rule): findings that parsed with none at or above the approval gate
    (BLOCKING by default, spec 018), or a policy hold. A body with NO parsable
    finding may carry real blockers in an unrecognised shape and must reach
    the coder (bounded by the round cap)."""
    if rubric.has_gated(feedback, gate):
        return False
    if policy_hold:
        return True
    if rubric.has_unparsed_severity(feedback):
        return False
    return bool(rubric.parse_findings(feedback))


def _pr_target(reads: Reads, number: int, *, mention: bool = False) -> dict[str, Any]:
    pull = reads.pull(number)
    held = sorted(pulls.labels_of(pull).intersection(rc.HOLD_LABELS))
    # D94 item 2 (the core's `_dispatch_coder_mention` / `address_review`,
    # f10f526): a trusted `@autop-coder` mention is a person explicitly
    # asking for work, so `needs-human` does not refuse it. The fork refusal
    # below still applies; the loop, write-standing and closed-PR guards ran
    # at intake. The label stays for a human to remove.
    if held and not mention:
        raise Rejected(f"automation hold ({', '.join(held)})")
    head_repo = str(((pull.get("head") or {}).get("repo") or {}).get("full_name") or "")
    if head_repo.lower() != reads.repo.lower():
        raise Rejected("the PR head lives in a fork the coder cannot push to")
    if branch := pulls.default_head(pull):
        raise Rejected(
            f"the PR head is the default branch {branch}, which the coder never "
            "commits to"
        )
    return pull


def _job(
    project: Project,
    reads: Reads,
    kind: str,
    key: str,
    target: str,
    packet: dict[str, Any],
    priority: str,
    *,
    spec: dict[str, Any] | None = None,
    base: str | None = None,
) -> JobRecord:
    config = projectconfig.for_project(project)
    route = routing.flow_route(config, kind)
    packet = {
        **packet,
        "route": route,
        "prompt_append": config.prompt_append(kind),
        "conventions": implement.CONVENTIONS,
    }
    implement.ship_spec(packet, spec)
    if base is not None:
        read_repos.add(
            packet, reads.svc, project, config, reads.repo, base, reads.token_for_repo
        )
    return JobRecord(
        id=str(uuid.uuid4()),
        idempotency_key=key,
        project_id=project.id,
        kind=kind,
        target=target,
        priority=priority,
        state="queued",
        packet=packet,
        repo_id=reads.repo_id,
        runtime=route["full"].get("provider"),
        mutating=True,
    )


def build_ci_fix_job(
    svc: Services, project: Project, repo_id: int, number: int, *, priority="P1"
) -> JobRecord:
    reads = Reads(svc, project, repo_id)
    pull = _pr_target(reads, number)
    sha = rc.commit_oid((pull.get("head") or {}).get("sha"))
    # C51 (runner#45): a failure event can outlive its head. A repository CI
    # rollup that is green or still running on the PR's current head (this
    # plane's own `Autop / …` statuses excluded) has nothing to fix; only a
    # failing or unreadable rollup builds the job.
    rollup = github_reads.checks_state(svc.github, reads.token, reads.repo, number, sha)
    if rollup in {"success", "pending"}:
        raise Rejected(f"CI is {rollup} on the current head {sha[:12]}")
    packet = {
        "pr": number,
        "branch": str(pull["head"]["ref"]),
        "head_sha": sha,
        "failing_checks": pulls.failing_checks(
            svc.github, reads.token, reads.repo, sha
        ),
    }
    return _job(
        project,
        reads,
        "ci_fix",
        f"ci_fix:{repo_id}#{number}",
        f"{reads.repo}#{number}",
        packet,
        priority,
        spec=reads.pr_spec(pull),
        base=str((pull.get("base") or {}).get("ref") or ""),
    )


# A live job counts from the moment it is queued: once claimed, it holds the
# branch's worktree on its runner until it ends.
_LIVE = ("queued", "leased", "reconciling")


def branch_holder(svc: Services, project: Project, repo_id: int, branch: str):
    """The kind of another live change-making job on `branch`, or None.

    Not the safety rule: the claim runs one change-making job per branch at a
    time (C43). This only avoids queueing a redundant conflict_fix behind one:
    the holder merges the base itself when it freshens the branch, which
    usually resolves the conflict, and the runner's conflict_fix would still
    spend an agent run on a clean branch (landing#20)."""
    with svc.database().transaction() as conn:
        row = conn.execute(
            "SELECT kind FROM jobs WHERE workspace_id = %s AND project_id = %s "
            "AND repo_id = %s AND mutating AND kind <> 'conflict_fix' "
            "AND state = ANY(%s) AND COALESCE(NULLIF(packet->>'branch', ''), "
            "NULLIF(packet #>> ARRAY['pr', 'branch'], '')) = %s "
            "ORDER BY created_at LIMIT 1",
            (project.workspace_id, project.id, repo_id, list(_LIVE), branch),
        ).fetchone()
    return str(row["kind"]) if row else None


def build_conflict_fix_job(
    svc: Services, project: Project, repo_id: int, number: int, *, priority="P1"
) -> JobRecord:
    reads = Reads(svc, project, repo_id)
    pull = _pr_target(reads, number)
    branch = str(pull["head"]["ref"])
    # Refused, not queued: the sweep re-reads the merge state each pass and
    # asks again once the branch is free, if the conflict is still there.
    if holder := branch_holder(svc, project, reads.repo_id, branch):
        raise Rejected(f"a live {holder} job holds {branch}")
    return _job(
        project,
        reads,
        "conflict_fix",
        f"conflict_fix:{repo_id}#{number}",
        f"{reads.repo}#{number}",
        {
            "pr": number,
            "branch": branch,
            "head_sha": rc.commit_oid(pull["head"].get("sha")),
        },
        priority,
        spec=reads.pr_spec(pull),
        base=str((pull.get("base") or {}).get("ref") or ""),
    )


def build_address_review_job(
    svc: Services,
    project: Project,
    repo_id: int,
    number: int,
    *,
    review_id: int | None = None,
    comment_id: int | None = None,
    comment_kind: str = "issue",
    source: str | None = None,
    validated: comment_intake.ValidatedInvocation | None = None,
    priority: str = "P1",
) -> JobRecord:
    """Feedback is one formal review (`review_id`), one human comment — a
    conversation comment or an inline review comment (`comment_kind`) — on a
    reactive PR (`source="human"`, the core's `_dispatch_review`), or one
    coder mention (`source="mention"`; the default for a bare `comment_id`).
    A mention is a conversation comment, an inline review comment, or — with
    `review_id` — a formal review body (f10f526, #415)."""
    if validated is not None and any(
        value is not None for value in (review_id, comment_id, source)
    ):
        raise Rejected("validated feedback has one original source")
    if source == "external" and review_id is None:
        raise Rejected("external feedback needs a review id")
    if validated is None and (review_id is None) == (comment_id is None):
        raise Rejected("address_review needs exactly one of review_id or comment_id")
    # The branches below: a formal review not sent as a mention, a human
    # comment, else a mention.
    mention = (
        validated is None
        and source not in ("human", "external")
        and (review_id is None or source == "mention")
    )
    reads = Reads(svc, project, repo_id)
    pull = _pr_target(reads, number, mention=mention)
    token, gh = reads.token, svc.github
    packet: dict[str, Any] = {
        "pr": number,
        "branch": str(pull["head"]["ref"]),
        "head_sha": rc.commit_oid(pull["head"].get("sha")),
        "bots": {"coder": reads.bots["coder"]},
    }
    if validated is not None:
        invocation = validated.invocation
        live = comment_guard.validate(
            svc,
            project,
            repo_id,
            invocation.source_identity,
            template="code",
            expected_head=validated.validation.target_head,
        )
        if (
            validated.validation.reason is not None
            or "code" not in validated.validation.permitted_actions
            or live.source != validated.validation.source
            or live.reason is not None
            or "code" not in live.permitted_actions
            or invocation.target_kind != "pr"
            or invocation.number != number
        ):
            raise Rejected("validated PR coding source is no longer authorized")
        surface = invocation.surface
        if surface not in {"issue_comment", "review_body", "review_comment"}:
            raise Rejected("unsupported PR coding source")
        fields, _identity = _mention(
            reads,
            number,
            review_id=invocation.source_id if surface == "review_body" else None,
            comment_id=invocation.source_id if surface != "review_body" else None,
            inline=surface == "review_comment",
            instruction_override=invocation.instruction,
        )
        packet |= fields | {
            "source": "human",
            "comment_request_source": {
                "surface": surface,
                "id": invocation.source_id,
            },
        }
        key = (
            f"address_review:{repo_id}#{number}:request:"
            f"{surface}:{invocation.source_id}"
        )
    elif source == "external":
        try:
            review = pulls.review(gh, token, reads.repo, number, review_id)
        except GitHubError as exc:
            if exc.status == 404:
                raise Rejected(f"review {review_id} is not on PR #{number}") from None
            raise
        body = str(review.get("body") or "").strip()
        login = str((review.get("user") or {}).get("login") or "")
        if not rc.bot_login(review.get("user") or {}).endswith("[bot]"):
            raise Rejected(f"external review by {login} is not a bot")
        state = str(review.get("state") or "").lower()
        if state not in {"commented", "changes_requested"}:
            raise Rejected("external review without findings — nothing to address")
        comments = [
            comment
            for comment in pulls.review_comments(
                gh, token, reads.repo, number, review_id
            )
            if comment.get("in_reply_to_id") is None
        ]
        if not comments and not (state == "changes_requested" and body):
            raise Rejected("external review without findings — nothing to address")
        digest = (
            mention_context.inline_digest(
                review_id,
                login,
                comments,
                max_bytes=max(
                    MENTION_CONTEXT_MAX_BYTES - len(body.encode("utf-8")), 2_000
                ),
            )
            if comments
            else ""
        )
        packet |= {
            "feedback": "\n\n".join(part for part in (body, digest) if part),
            "state": state,
            "source": "external",
            "review_id": review_id,
            "trigger_comment_id": None,
        }
        key = f"address_review:{repo_id}#{number}:review:{review_id}"
    elif review_id is not None and source != "mention":
        try:
            review = pulls.review(gh, token, reads.repo, number, review_id)
        except GitHubError as exc:
            if exc.status == 404:
                raise Rejected(f"review {review_id} is not on PR #{number}") from None
            raise
        body = str(review.get("body") or "").strip()
        login = str((review.get("user") or {}).get("login") or "")
        source = (
            "bot"
            if rc.login_key(login) == rc.login_key(reads.bots["reviewer"])
            else "human"
        )
        if not body:
            raise Rejected("the review has no body to address")
        if source == "bot":
            if spec_defect.held(body):
                raise Rejected("spec-defect hold — waiting for a person's decision")
            posts = VerdictStore(svc.database(), project.workspace_id).posts_for_pr(
                repo_id, number
            )
            policy_hold = any(
                row["policy_hold"] and review.get("id") in (row["github_ids"] or [])
                for row in posts
            )
            gate = projectconfig.for_project(project).approval_gate_for(reads.repo)
            if bot_round_needs_no_run(body, policy_hold=policy_hold, gate=gate):
                raise Rejected(
                    "policy hold — human decision"
                    if policy_hold
                    else f"no {rubric.gate_label(gate)} finding — nothing to address"
                )
            gated = rubric.gated_only(body, gate)
            body = body if rubric.has_unparsed_severity(body) else gated or body
            body = _with_upheld(svc, project, reads, number, packet, body)
        packet |= {
            "feedback": body,
            "state": str(review.get("state") or ""),
            "source": source,
            "review_id": review_id,
            "trigger_comment_id": None,
        }
        key = f"address_review:{repo_id}#{number}:review:{review_id}"
    elif source == "human":
        try:
            comment = (
                pulls.review_comment(gh, token, reads.repo, comment_id)
                if comment_kind == "review"
                else pulls.issue_comment(gh, token, reads.repo, comment_id)
            )
        except GitHubError as exc:
            if exc.status == 404:
                raise Rejected(f"comment {comment_id} does not exist") from None
            raise
        body = str(comment.get("body") or "").strip()
        if not body:
            raise Rejected("empty body — nothing to address")
        packet |= {
            "feedback": body,
            "state": "",
            "source": "human",
            "review_id": None,
            "trigger_comment_id": comment_id,
            "comment_kind": "review" if comment_kind == "review" else "issue",
        }
        key = f"address_review:{repo_id}#{number}:comment:{comment_id}"
    else:
        fields, identity = _mention(
            reads,
            number,
            review_id=review_id,
            comment_id=comment_id,
            inline=comment_kind == "review",
        )
        packet |= fields
        key = f"address_review:{repo_id}#{number}:mention:{identity}"
    return _job(
        project,
        reads,
        "address_review",
        key,
        f"{reads.repo}#{number}",
        packet,
        priority,
        spec=reads.pr_spec(pull),
        base=str((pull.get("base") or {}).get("ref") or ""),
    )


def _with_upheld(
    svc: Services, project: Project, reads: Reads, number: int, packet, body: str
) -> str:
    """Spec 045 FR-013: a bot round on a head whose arbitration upheld a
    finding forwards the upheld findings, the review's unruled findings (a
    later review of the head may add one; a SHOULD or NIT one the approval
    gate forwards stays) and the ruling; not the findings the ruling
    overruled."""
    head = str(packet["head_sha"]).lower()
    with svc.database().transaction() as conn:
        rulings = arbitration.rulings_at(
            conn, project.workspace_id, project.id, reads.repo, number, head
        )
    upheld = {fp: r for fp, r in rulings.items() if r.get("ruling") == "UPHOLD"}
    if not upheld:
        return body
    packet["arbitration_head"] = head
    # FR-016: the forwarded rulings by their evidence keys. A ruled text need
    # not re-parse to its own key (an untagged body, a clipped finding's
    # digest line), so a decline of this round is matched by these.
    packet["arbitration_upheld"] = sorted(upheld)
    rest = arbitration.unruled_text(body, rulings)
    return (
        "\n".join(
            [str(r.get("finding") or "").strip() for r in upheld.values()]
            + ([rest] if rest else [])
        )
        + "\n\n"
        + arbitration_outcome.ruling_note_from_rulings(head, rulings)
    )


# The inline anchor's location fields (the core's app.py `_dispatch` list).
# The packet keeps the location only; the untrusted diff hunk rides in the
# bounded context block (the core kept it off the durable job record too).
_ANCHOR_FIELDS = (
    "path",
    "line",
    "original_line",
    "start_line",
    "original_start_line",
    "side",
    "in_reply_to_id",
)
# The core bounded the payload's hunk at `task_packets.MAX_EVIDENCE_BYTES`.
_HUNK_LIMIT = mention_context._HUNK_LIMIT


def _anchor_value(value: Any) -> Any:
    """Keep only the shapes GitHub sends: an int line/id, a short string."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        return value[:1_000]
    return None


def _mention(
    reads: Reads,
    number: int,
    *,
    review_id: int | None,
    comment_id: int | None,
    inline: bool,
    instruction_override: str | None = None,
) -> tuple[dict[str, Any], str]:
    """A coder mention's packet fields and key identity, read back from
    GitHub by id (the webhook payload only named the surface): the review
    body (`review-<id>`), the inline comment (`inline-<id>`: conversation and
    inline ids are separate sequences, so the core's bare id could collide)
    or the conversation comment (the bare id, unchanged)."""
    gh, token = reads.svc.github, reads.token
    focus: dict[str, Any] | None = None
    extra: dict[str, Any] = {}
    try:
        if review_id is not None:
            found = pulls.review(gh, token, reads.repo, number, review_id)
        elif inline:
            found = pulls.review_comment(gh, token, reads.repo, comment_id)
        else:
            found = pulls.issue_comment(gh, token, reads.repo, comment_id)
    except GitHubError as exc:
        if exc.status == 404:
            what = f"review {review_id}" if review_id is not None else "comment"
            raise Rejected(f"{what} is not on PR #{number}") from None
        raise
    instruction = str(found.get("body") or "")
    author = str((found.get("user") or {}).get("login") or "")
    if author.endswith("[bot]"):
        raise Rejected("coder mentions by bots are ignored")
    if instruction_override is not None:
        parsed = comment_intake.scan(instruction)
        if parsed != (instruction_override, False):
            raise Rejected("validated PR coding source changed")
        instruction = instruction_override
    if review_id is not None:
        state = str(found.get("state") or "").lower()
        focus = {"review_id": review_id, "state": state}
        extra = {
            "state": state,
            "review_id": review_id,
            "trigger_comment_id": None,
            "comment_kind": "pull_request_review",
        }
        identity, context_id = f"review-{review_id}", f"review-{review_id}"
    elif inline:
        if not str(found.get("pull_request_url") or "").endswith(f"/pulls/{number}"):
            raise Rejected(f"review comment {comment_id} is not on PR #{number}")
        anchor = {name: _anchor_value(found.get(name)) for name in _ANCHOR_FIELDS}
        hunk = found.get("diff_hunk")
        focus = anchor | {
            "diff_hunk": hunk[:_HUNK_LIMIT] if isinstance(hunk, str) else ""
        }
        extra = {
            "state": "",
            "trigger_comment_id": comment_id,
            "comment_kind": "review",
            "anchor": anchor,
        }
        identity, context_id = f"inline-{comment_id}", comment_id
    else:
        extra = {"state": "", "trigger_comment_id": comment_id, "comment_kind": "issue"}
        identity, context_id = str(comment_id), comment_id
    conversation = threads.pr_conversation(gh, token, reads.repo, number)
    fields = {
        "feedback": instruction,
        "source": "mention",
        "mention_author": author,
        **extra,
        "mention_context": mention_context.build(
            instruction=instruction,
            author=author,
            comment_id=context_id,
            title=conversation["title"] if conversation else None,
            body=conversation["body"] if conversation else None,
            comments=conversation["comments"] if conversation else None,
            threads=threads.review_thread_details(gh, token, reads.repo, number),
            marker=rc.MARKER,
            completion_marker=rc.REVIEW_COMPLETION_MARKER,
            coder_login=reads.bots["coder"],
            fallback_window=MENTION_CONVERSATION_FALLBACK,
            max_bytes=MENTION_CONTEXT_MAX_BYTES,
            focus=focus,
        ),
    }
    return fields, identity


def build_apply_suggestion_job(
    svc: Services,
    project: Project,
    repo_id: int,
    number: int,
    comment_id: int,
    *,
    priority: str = "P2",
) -> JobRecord:
    reads = Reads(svc, project, repo_id)
    pull = _pr_target(reads, number)
    try:
        comment = pulls.review_comment(svc.github, reads.token, reads.repo, comment_id)
    except GitHubError as exc:
        if exc.status == 404:
            raise Rejected(f"review comment {comment_id} does not exist") from None
        raise
    if not str(comment.get("pull_request_url") or "").endswith(f"/pulls/{number}"):
        raise Rejected(f"review comment {comment_id} is not on PR #{number}")
    parsed = suggestions.parse(
        str(comment.get("body") or ""),
        path=str(comment.get("path") or ""),
        start_line=comment.get("start_line"),
        line=comment.get("line"),
        side=str(comment.get("side") or ""),
    )
    if parsed is None:
        raise Rejected("the comment carries no applicable head-side suggestion")
    packet = {
        "pr": number,
        "branch": str(pull["head"]["ref"]),
        "head_sha": rc.commit_oid(pull["head"].get("sha")),
        "comment_id": comment_id,
        "suggestion": {
            "path": parsed.path,
            "start_line": parsed.start_line,
            "line": parsed.line,
            "replacement": parsed.replacement,
        },
    }
    return _job(
        project,
        reads,
        "apply_suggestion",
        f"apply_suggestion:{repo_id}#{number}:{comment_id}",
        f"{reads.repo}#{number}",
        packet,
        priority,
        spec=reads.pr_spec(pull),
    )


def build_issue_comment_job(
    svc: Services,
    project: Project,
    repo_id: int,
    issue: int,
    comment_id: int,
    *,
    priority: str = "P2",
) -> JobRecord:
    reads = Reads(svc, project, repo_id)
    found = queries.issue(
        svc.apps,
        svc.github,
        reads.installation_id,
        reads.repo,
        issue,
        token=reads.token,
    )
    if not isinstance(found, dict):
        raise Rejected(f"issue #{issue} is unreadable")
    if "pull_request" in found:
        raise Rejected(f"#{issue} is a pull request, not an issue")
    labels = {str(label.get("name")) for label in found.get("labels") or []}
    if "needs-human" in labels:
        raise Rejected("already needs-human")
    try:
        comment = pulls.issue_comment(svc.github, reads.token, reads.repo, comment_id)
    except GitHubError as exc:
        if exc.status == 404:
            raise Rejected(f"comment {comment_id} does not exist") from None
        raise
    if not str(comment.get("issue_url") or "").endswith(f"/issues/{issue}"):
        raise Rejected(f"comment {comment_id} is not on issue #{issue}")
    return _job(
        project,
        reads,
        "address_issue_comment",
        f"address_issue_comment:{repo_id}#{issue}:{comment_id}",
        f"{reads.repo}#{issue}",
        {
            "issue": issue,
            "feedback": str(comment.get("body") or ""),
            "comment_id": comment_id,
            # Plane-only (spec 072): the settle's scope hand-off compares it.
            scope_handoff.BODY_DIGEST: scope_handoff.digest(found.get("body")),
        },
        priority,
        spec=implement.followup_spec(
            svc,
            reads.installation_id,
            reads.control,
            reads.repo,
            issue,
            control_repo_id=reads.project.control_repo_id,
            body=str(found.get("body") or ""),
        ),
    )
