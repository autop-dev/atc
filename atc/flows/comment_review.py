"""Dispatch validated unified review stages without legacy force resets."""

from __future__ import annotations

import dataclasses
from typing import Any

from atc import projectconfig
from atc.db import Conflict, Rejected
from atc.flows import comment_guard, comment_intake, followups, gates, intake_review
from atc.flows import review_context as rc
from atc.flows.review import Reads
from atc.github import pulls
from atc.services import Services
from atc.store import counters
from atc.store.comment_requests import CommentRequestStore
from atc.store.identity import valid_uuid
from atc.store.jobs import JobStore
from atc.store.records import JobRecord, Project

TARGET_QUESTION = (
    "Which open pull request should Autop review? Post a new self-contained "
    "`@autop review` comment on that pull request."
)
_TERMINAL = {
    "succeeded",
    "failed",
    "exhausted",
    "cancelled",
    "needs_human",
    "skipped",
}


@dataclasses.dataclass(frozen=True)
class ReviewTarget:
    number: int | None = None
    head: str | None = None
    question: str | None = None


def resolve_target(
    svc: Services,
    project: Project,
    repo_id: int,
    validated: comment_intake.ValidatedInvocation,
) -> ReviewTarget:
    """Return the guard-bound target or one focused issue-target question."""
    invocation, validation = validated.invocation, validated.validation
    if validation.source != invocation.source_identity:
        raise Rejected("validation belongs to a different comment source")
    if (
        validation.reason is None
        and "review" in validation.permitted_actions
        and validation.review_target
        and validation.target_head
    ):
        if (
            invocation.target_kind == "pr"
            and validation.review_target != invocation.number
        ):
            raise Rejected("review target does not match the source pull request")
        return ReviewTarget(validation.review_target, validation.target_head.lower())
    if (
        invocation.target_kind != "issue"
        or validation.reason != "policy_refused"
        or validation.review_target is not None
    ):
        raise Rejected("unified review is not authorized")

    reads = Reads(svc, project, repo_id)
    linked = pulls.native_links(svc.github, reads.token, reads.repo, invocation.number)
    if linked is None or not linked[2]:
        raise Rejected("review target policy is unavailable")
    candidates = {
        int(row["number"])
        for row in linked[1]
        if str(row.get("repo") or "").casefold() == reads.repo.casefold()
        and row.get("state") == "OPEN"
    }
    if len(candidates) != 1:
        return ReviewTarget(question=TARGET_QUESTION)
    raise Rejected("unified review is not authorized")


def _target_lock(
    conn: Any, workspace_id: str, project_id: str, repo_id: int, number: int
) -> None:
    key = f"comment-target:{workspace_id}:{project_id}:{repo_id}:pr:{number}"
    conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", (key,))


def _bound_request(
    conn: Any,
    project: Project,
    repo_id: int,
    request_id: str,
    ordinal: int,
    expected_revision: int,
    validated: comment_intake.ValidatedInvocation,
    target: ReviewTarget,
) -> None:
    invocation = validated.invocation
    if not valid_uuid(request_id):
        raise Rejected("comment request stage does not exist")
    row = conn.execute(
        """SELECT r.*, s.action, s.state AS step_state, s.job_id,
                  s.target_number AS step_target_number,
                  s.target_head AS step_target_head
           FROM comment_requests r
           JOIN comment_request_steps s
             ON s.workspace_id = r.workspace_id AND s.request_id = r.id
           WHERE r.workspace_id = %s AND r.project_id = %s AND r.repo_id = %s
             AND r.id = %s AND s.ordinal = %s
           FOR UPDATE OF r, s""",
        (project.workspace_id, project.id, repo_id, request_id, ordinal),
    ).fetchone()
    if row is None:
        raise Rejected("comment request stage does not exist")
    same_source = (
        row["source_surface"] == invocation.surface
        and int(row["source_id"]) == invocation.source_id
        and str(row["source_author"]).casefold() == invocation.author.casefold()
        and row["source_digest"] == invocation.digest
        and row["source_updated_at"] == invocation.updated_at
        and row["source_permalink"] == invocation.permalink
        and int(row["number"]) == invocation.number
        and row["target_kind"] == invocation.target_kind
    )
    if not same_source:
        raise Rejected("comment request source changed")
    if int(row["revision"]) != expected_revision:
        raise Conflict("comment request revision changed")
    if row["state"] not in ("ready", "running"):
        raise Conflict("comment request is not dispatchable")
    if (
        row["action"] != "review"
        or row["step_state"] != "pending"
        or row["step_target_number"] != target.number
        or str(row["step_target_head"] or "").lower() != target.head
        or str(row["target_head"] or "").lower() != target.head
        or row["job_id"] is not None
    ):
        raise Conflict("comment request review stage is not pending at this head")
    if row["template"] not in ("review", "code_review", "review_fix_review"):
        raise Rejected("comment request is not a review template")


def _existing_job_id(
    conn: Any, project: Project, repo_id: int, kind: str, target: ReviewTarget
) -> str | None:
    row = conn.execute(
        """SELECT j.id
           FROM jobs j
           LEFT JOIN review_posts p
             ON p.workspace_id = j.workspace_id AND p.job_id = j.id
           WHERE j.workspace_id = %s AND j.project_id = %s AND j.repo_id = %s
             AND j.kind = %s AND (j.packet->'pr'->>'number')::int = %s
             AND lower(j.packet->'pr'->>'head_sha') = %s
             AND (j.state <> ALL(%s) OR (j.state = 'succeeded' AND p.state = 'posted'))
           ORDER BY CASE WHEN j.state <> ALL(%s) THEN 0 ELSE 1 END, j.created_at DESC
           LIMIT 1""",
        (
            project.workspace_id,
            project.id,
            repo_id,
            kind,
            target.number,
            target.head,
            list(_TERMINAL),
            list(_TERMINAL),
        ),
    ).fetchone()
    return str(row["id"]) if row else None


def _preserve_terminal_and_caps(
    conn: Any,
    project: Project,
    repo: str,
    kind: str,
    target: ReviewTarget,
    *,
    rearm: bool = False,
) -> None:
    ws, pid = project.workspace_id, project.id
    if kind == "pr_review":
        key = f"prreview-terminal:{repo}#{target.number}"
        terminal = counters.evidence(conn, ws, pid, key)
        decision = intake_review.terminal_review_decision(terminal, str(target.head))
        if decision == "held":
            raise Rejected("pr_review needs-human on unchanged head")
        if decision == "rearm" and rearm:
            counters.reset(conn, ws, pid, key)
        return
    rounds = counters.lock(
        conn, ws, pid, gates.pre_review_rounds_key(repo, target.number)
    )
    limits = projectconfig.limits_of(project.config)
    if rounds >= limits["pre_review_rounds"]:
        raise Rejected("pre-review round cap reached")
    key = gates.pre_review_state_key(repo, target.number)
    attempts = counters.lock(conn, ws, pid, key)
    previous = str(counters.evidence(conn, ws, pid, key).get("head") or "").lower()
    if attempts >= limits["pre_review_attempts"] and (
        not previous or previous == target.head
    ):
        raise Rejected("pre-review attempts exhausted on unchanged head")


def dispatch(
    svc: Services,
    project: Project,
    repo_id: int,
    request_id: str,
    ordinal: int,
    expected_revision: int,
    validated: comment_intake.ValidatedInvocation,
    *,
    priority: str = "P1",
) -> JobRecord:
    """Link or create one ordinary current-head draft/ready review job."""
    target = resolve_target(svc, project, repo_id, validated)
    if target.question:
        raise Rejected(target.question)
    current_validation = comment_guard.validate(
        svc,
        project,
        repo_id,
        validated.invocation.source_identity,
        template="review",
        expected_head=target.head,
        expected_review_target=target.number,
    )
    validated = comment_intake.attach_validation(
        validated.invocation, current_validation
    )
    if resolve_target(svc, project, repo_id, validated) != target:
        raise Conflict("review target changed during dispatch authorization")
    reads = Reads(svc, project, repo_id)
    pull = reads.pull(int(target.number))
    head = rc.commit_oid((pull.get("head") or {}).get("sha")).lower()
    if pull.get("state") != "open" or head != target.head:
        raise Conflict("pull request head changed during review dispatch")
    if pulls.labels_of(pull).intersection(rc.HOLD_LABELS):
        raise Rejected("pull request is on hold")
    kind = "pre_review" if pull.get("draft") else "pr_review"
    store = CommentRequestStore(svc.database(), project.workspace_id)

    with svc.database().transaction() as conn:
        _target_lock(
            conn, project.workspace_id, project.id, repo_id, int(target.number)
        )
        _bound_request(
            conn,
            project,
            repo_id,
            request_id,
            ordinal,
            expected_revision,
            validated,
            target,
        )
        if kind == "pr_review":
            _preserve_terminal_and_caps(conn, project, reads.repo, kind, target)
        existing = _existing_job_id(conn, project, repo_id, kind, target)
        if existing:
            if kind == "pr_review":
                _preserve_terminal_and_caps(
                    conn, project, reads.repo, kind, target, rearm=True
                )
            store.link_job(conn, request_id, ordinal, expected_revision, existing)
        elif kind == "pre_review":
            _preserve_terminal_and_caps(conn, project, reads.repo, kind, target)
    if existing:
        return JobStore(svc.database(), project.workspace_id).get_job(existing)

    spec = {
        "kind": kind,
        "repo_id": repo_id,
        "number": target.number,
        "priority": priority,
    }
    if kind == "pre_review" and validated.invocation.target_kind == "issue":
        spec["issue"] = validated.invocation.number
    record = followups.build(svc, project, spec)
    if (
        str((record.packet.get("pr") or {}).get("head_sha") or "").lower()
        != target.head
    ):
        raise Conflict("pull request head changed during review build")
    current = reads.pull(int(target.number))
    current_head = rc.commit_oid((current.get("head") or {}).get("sha")).lower()
    current_kind = "pre_review" if current.get("draft") else "pr_review"
    if (
        current.get("state") != "open"
        or current_head != target.head
        or current_kind != kind
    ):
        raise Conflict("pull request lifecycle changed during review build")
    if pulls.labels_of(current).intersection(rc.HOLD_LABELS):
        raise Rejected("pull request is on hold")
    with svc.database().transaction() as conn:
        _target_lock(
            conn, project.workspace_id, project.id, repo_id, int(target.number)
        )
        _bound_request(
            conn,
            project,
            repo_id,
            request_id,
            ordinal,
            expected_revision,
            validated,
            target,
        )
        if kind == "pr_review":
            _preserve_terminal_and_caps(
                conn, project, reads.repo, kind, target, rearm=True
            )
        existing = _existing_job_id(conn, project, repo_id, kind, target)
        if existing:
            store.link_job(conn, request_id, ordinal, expected_revision, existing)
            created = None
        else:
            if kind == "pre_review":
                _preserve_terminal_and_caps(conn, project, reads.repo, kind, target)
            created = followups.create_in(
                conn, svc, project, record, origin=(request_id, ordinal)
            )
            store.link_job(conn, request_id, ordinal, expected_revision, created.id)
    return created or JobStore(svc.database(), project.workspace_id).get_job(existing)
