"""Dispatch a validated unified coding stage on a plain issue (spec 074 US7)."""

from __future__ import annotations

from typing import Any

from atc.db import Conflict, Rejected
from atc.flows import comment_intake, followups, issue_mention
from atc.flows.outcomes import MAX_ISSUE_COMMENT_ATTEMPTS
from atc.services import Services
from atc.store import counters
from atc.store.comment_requests import CommentRequestStore
from atc.store.identity import valid_uuid
from atc.store.records import JobRecord, Project


def _authorized_source(validated: comment_intake.ValidatedInvocation) -> None:
    invocation, validation = validated.invocation, validated.validation
    if validation.source != invocation.source_identity:
        raise Rejected("validation belongs to a different comment source")
    if (
        validation.reason is not None
        or "code" not in validation.permitted_actions
        or invocation.target_kind != "issue"
    ):
        raise Rejected("unified issue coding is not authorized")


def _target_lock(
    conn: Any, workspace_id: str, project_id: str, repo_id: int, number: int
) -> None:
    """Serialize request-owned creation for one workspace-scoped issue target."""
    key = f"comment-target:{workspace_id}:{project_id}:{repo_id}:issue:{number}"
    conn.execute(
        "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
        (key,),
    )


def _bound_request(
    conn: Any,
    project: Project,
    repo_id: int,
    request_id: str,
    ordinal: int,
    expected_revision: int,
    validated: comment_intake.ValidatedInvocation,
) -> dict[str, Any]:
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
        (
            project.workspace_id,
            project.id,
            repo_id,
            request_id,
            ordinal,
        ),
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
        and row["target_kind"] == "issue"
    )
    if not same_source:
        raise Rejected("comment request source changed")
    if int(row["revision"]) != expected_revision:
        raise Conflict("comment request revision changed")
    if row["state"] not in ("ready", "running"):
        raise Conflict("comment request is not dispatchable")
    if (
        row["action"] != "code"
        or row["step_state"] != "pending"
        or row["step_target_number"] != invocation.number
        or row["step_target_head"] is not None
    ):
        raise Conflict("comment request code stage is not pending")
    if row["job_id"] is not None:
        raise Conflict("comment request code stage is already linked")
    if row["template"] not in ("code", "code_review"):
        raise Rejected("comment request is not an issue coding template")
    return dict(row)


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
    """Create and transactionally link one normal-capped issue coding job."""
    invocation = validated.invocation
    _authorized_source(validated)
    if invocation.number < 1 or invocation.source_id < 1:
        raise Rejected("validated comment source is malformed")
    record = issue_mention._build_validated_job(
        svc,
        project,
        repo_id,
        invocation.number,
        invocation.source_id,
        author=invocation.author,
        body_digest=invocation.digest,
        instruction=invocation.instruction,
        priority=priority,
    )
    with svc.database().transaction() as conn:
        _target_lock(
            conn,
            project.workspace_id,
            project.id,
            repo_id,
            invocation.number,
        )
        request = _bound_request(
            conn,
            project,
            repo_id,
            request_id,
            ordinal,
            expected_revision,
            validated,
        )
        if request["template"] == "code_review" and record.packet.get("reply_only"):
            raise Rejected("a reply-only epic cannot produce a pull request to review")
        key = f"issuecomment:{record.target}"
        conn.execute(
            """INSERT INTO retry_state
                   (workspace_id, scope, state_key, attempts)
               VALUES (%s, %s, %s, 0)
               ON CONFLICT (workspace_id, scope, state_key) DO NOTHING""",
            (project.workspace_id, project.id, key),
        )
        if (
            counters.lock(conn, project.workspace_id, project.id, key)
            >= MAX_ISSUE_COMMENT_ATTEMPTS
        ):
            raise Rejected("max issue-comment rounds reached")
        created = followups.create_in(
            conn, svc, project, record, origin=(request_id, ordinal)
        )
        CommentRequestStore(svc.database(), project.workspace_id).link_job(
            conn,
            request_id,
            ordinal,
            expected_revision,
            created.id,
        )
        return created
