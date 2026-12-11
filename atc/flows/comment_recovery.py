"""Durable recovery and publication-boundary guards for unified comments."""

from __future__ import annotations

import datetime as dt
import hashlib
from collections.abc import Mapping
from typing import Any

from psycopg.types.json import Jsonb

from atc.db import Rejected
from atc.flows import (
    comment_coordinator,
    comment_guard,
    comment_intake,
    comment_observe,
    comment_replies,
    comment_review,
)
from atc.flows.review import Reads
from atc.github import pulls
from atc.github.client import GitHubError, GitHubUnavailable
from atc.store import WorkspaceStore
from atc.store import actions as outbox
from atc.store.comment_requests import CommentRequestStore

TERMINAL = frozenset({"succeeded", "refused", "failed", "superseded"})
FINAL = TERMINAL | {"blocked", "needs_clarification"}
UNKNOWN = frozenset({"policy_unavailable"})
UNAVAILABLE_REFUSAL_AFTER = dt.timedelta(minutes=30)
# Refusals that get no in-thread notice: see `_stop`.
_SILENT_REFUSALS = frozenset({"access_denied", "target_ineligible"})


class BoundaryRefused(Rejected):
    """A request-owned effect lost its live authority."""


def _source(request: Mapping[str, Any]) -> comment_guard.SourceIdentity:
    return comment_guard.SourceIdentity(
        surface=str(request["source_surface"]),
        id=int(request["source_id"]),
        author=str(request["source_author"]),
        digest=str(request["source_digest"]),
        updated_at=request["source_updated_at"],
        permalink=str(request["source_permalink"]),
        number=int(request["number"]),
        target_kind=str(request["target_kind"]),
    )


def _stop(
    store: CommentRequestStore,
    request_id: str,
    reason: str,
    superseded: bool,
    *,
    notify: bool = True,
) -> None:
    """Stop unfinished stages without rewriting completed evidence.

    A refusal is answered in-thread (FR-003, FR-010): the canonical refusal
    notice is planned with the stop, under the stopped revision, so a held or
    unsupported target never goes silent (2026-11-16: `@autop fix ci` on a
    `needs-human` release PR was refused durably and nobody could tell). Silent
    by design: an author without write access (never answer strangers, as the
    ambiguous-project refusal), a repository no App installation covers
    (nothing could post), and a superseded request (its source changed).
    `notify=False` is for a context refusal (project gone or paused, App
    uninstalled), where no publication can reach the thread either."""
    with store.db.transaction() as conn:
        row = store._row(conn, request_id, lock=True)
        if row["state"] in TERMINAL:
            return
        revision = int(row["revision"]) + 1
        conn.execute(
            "UPDATE comment_request_steps SET state = 'blocked', source_revision = %s, "
            "updated_at = CURRENT_TIMESTAMP WHERE workspace_id = %s AND request_id = %s "
            "AND state IN ('pending', 'running')",
            (revision, store.workspace_id, row["id"]),
        )
        state = "superseded" if superseded else "refused"
        conn.execute(
            "UPDATE comment_requests SET state = %s, reason = %s, revision = %s, "
            "next_check_at = NULL, updated_at = CURRENT_TIMESTAMP "
            "WHERE workspace_id = %s AND id = %s",
            (state, reason[:2000], revision, store.workspace_id, row["id"]),
        )
        conn.execute(
            "INSERT INTO audit_log (workspace_id, action, detail) VALUES (%s, %s, %s)",
            (
                store.workspace_id,
                "comment_request.invalidated",
                Jsonb(
                    {"request_id": str(row["id"]), "revision": revision, "state": state}
                ),
            ),
        )
        if state != "refused" or not notify or reason in _SILENT_REFUSALS:
            return
        stopped = {**row, "revision": revision, "state": state, "reason": reason}
        reply = comment_replies.refusal(stopped, reason)
        outbox.plan(
            conn,
            store.workspace_id,
            str(row["project_id"]),
            f"comment-request:{row['id']}",
            [
                outbox.Planned(
                    reply.kind,
                    reply.dedup,
                    repo_id=reply.repo_id,
                    number=reply.number,
                    payload={
                        **reply.payload,
                        "request_id": str(row["id"]),
                        "request_revision": revision,
                    },
                )
            ],
        )


def _validation(
    svc: Any,
    project: Any,
    request: Mapping[str, Any],
    step=None,
    *,
    enforce_action: bool = True,
    notice_only: bool = False,
):
    if step is None and request.get("steps"):
        step = request["steps"][-1]
    expected_head = (
        str((step or {}).get("target_head") or request.get("target_head") or "") or None
    )
    if (step or {}).get("state") == "succeeded" and (step or {}).get(
        "action"
    ) == "code":
        publication = comment_coordinator._published(step)
        if publication is not None:
            expected_head = publication[1]
    action = (step or {}).get("action") or request.get("template")
    if request["target_kind"] == "issue" and (
        action == "code" or (action == "code_review" and not request.get("steps"))
    ):
        # An issue coding stage has no dependency on a linked review head.
        expected_head = None
    expected_target = (
        (step or {}).get("target_number")
        if (step or {}).get("action") == "review" and expected_head is not None
        else None
    )
    return comment_guard.validate(
        svc,
        project,
        int(request["repo_id"]),
        _source(request),
        template=(
            str((step or {}).get("action") or request.get("template") or "") or None
        )
        if enforce_action
        else None,
        expected_head=expected_head,
        expected_review_target=expected_target,
        notice_only=notice_only,
    )


def _invocation(svc: Any, project: Any, request: Mapping[str, Any]):
    """Reconstruct the instruction from the live source; it is never trusted from state."""
    reads = Reads(svc, project, int(request["repo_id"]))
    source = _source(request)
    if source.surface == "review_body":
        found = pulls.review(
            svc.github, reads.token, reads.repo, source.number, source.id
        )
    elif source.surface == "review_comment":
        found = pulls.review_comment(svc.github, reads.token, reads.repo, source.id)
    else:
        found = pulls.issue_comment(svc.github, reads.token, reads.repo, source.id)
    body = str(found.get("body") or "")
    try:
        observed = dt.datetime.fromisoformat(
            str(
                found.get("updated_at")
                or found.get("submitted_at")
                or found.get("created_at")
            )
        )
    except (TypeError, ValueError):
        raise BoundaryRefused("comment request source changed") from None
    if not observed.tzinfo:
        observed = observed.replace(tzinfo=dt.UTC)
    user = found.get("user") or {}
    if (
        hashlib.sha256(body.encode()).hexdigest() != source.digest
        or observed != source.updated_at
        or str(user.get("login") or "").casefold() != source.author.casefold()
    ):
        raise BoundaryRefused("comment request source changed")
    instruction = comment_intake.scan(body)
    if instruction is None or instruction[1]:
        raise BoundaryRefused("comment request source changed")
    return comment_intake.Invocation(
        surface=request["source_surface"],
        source_id=int(request["source_id"]),
        author=request["source_author"],
        digest=request["source_digest"],
        updated_at=request["source_updated_at"],
        permalink=request["source_permalink"],
        number=int(request["number"]),
        target_kind=request["target_kind"],
        instruction=instruction[0],
        template=request.get("template"),
        mixed_handles=False,
    )


def authorize_request(
    svc: Any,
    workspace_id: str,
    request_id: str,
    *,
    revision: int | None = None,
    ordinal: int | None = None,
    reply: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    store = CommentRequestStore(svc.database(), workspace_id)
    request = store.get(request_id)
    refusal_notice = False
    if (
        request["state"] == "refused"
        and revision == int(request["revision"])
        and reply is not None
    ):
        # Refusal ends work authority, but its canonical notice still needs to
        # pass the same live publication checks as every other request reply.
        planned = comment_replies.refusal(request, str(request.get("reason") or ""))
        refusal_notice = all(
            reply.get(key) == value for key, value in planned.payload.items()
        )
    if request["state"] == "superseded" or (
        request["state"] == "refused" and not refusal_notice
    ):
        raise BoundaryRefused("comment request is no longer authorized")
    if revision is not None and int(request["revision"]) != revision:
        raise BoundaryRefused("comment request revision changed")
    project = WorkspaceStore(svc.database(), workspace_id).project(
        str(request["project_id"])
    )
    step = next(
        (
            s
            for s in request["steps"]
            if s["ordinal"] == ordinal
            or (ordinal is None and s["state"] in {"pending", "running"})
        ),
        request["steps"][-1] if request["steps"] else None,
    )
    completed = False
    if step is not None and step["job_id"] is not None:
        # Settlement bookkeeping can run before recovery observes the result.
        # Read its verified publication without advancing the request revision.
        with store.db.transaction() as conn:
            snapshot = comment_observe._snapshot(
                conn, store, request_id, int(step["ordinal"])
            )
        observed = comment_observe._project(snapshot)
        completed = observed.state == "succeeded"
        if completed and observed.evidence.get("outcome") == "published":
            step = {**step, "target_head": observed.evidence["head"]}
    result = _validation(
        svc,
        project,
        request,
        step,
        enforce_action=False,
        notice_only=refusal_notice and request.get("reason") == "policy_unavailable",
    )
    if result.reason in UNKNOWN:
        raise GitHubUnavailable(503, "comment request authority")
    # The canonical refusal notice reports exactly the live refusal: it may
    # publish while that same reason still holds (or none does any more), and
    # is refused once the context moved to a different one (access revoked,
    # source edited), as every other request reply.
    reported = refusal_notice and result.reason == str(request.get("reason") or "")
    if result.reason and not reported:
        # A completed effect is immutable. Refuse new bookkeeping writes, but
        # let recovery decide remaining stages from their own current authority.
        if not (ordinal is not None and completed):
            _stop(store, request_id, result.reason, result.superseded)
        raise BoundaryRefused("comment request authority changed")
    return request


def authorize_job(svc: Any, workspace_id: str, job_id: str) -> None:
    """Guard only descendants owned by a request, never merely reused work."""
    with svc.database().transaction() as conn:
        row = conn.execute(
            "SELECT packet FROM jobs WHERE workspace_id = %s AND id = %s",
            (workspace_id, job_id),
        ).fetchone()
    origin = (row or {}).get("packet", {}).get("comment_request_origin")
    if not isinstance(origin, Mapping) or not isinstance(origin.get("request_id"), str):
        return
    if type(origin.get("ordinal")) is not int:
        raise BoundaryRefused("comment request origin is invalid")
    with svc.database().transaction() as conn:
        linked = conn.execute(
            "SELECT 1 FROM comment_request_steps s JOIN comment_requests r "
            "ON r.workspace_id = s.workspace_id AND r.id = s.request_id "
            "JOIN jobs j ON j.workspace_id = s.workspace_id "
            "WHERE s.workspace_id = %s AND s.request_id = %s AND s.ordinal = %s "
            "AND j.id = %s AND j.project_id = r.project_id AND j.repo_id = r.repo_id",
            (workspace_id, origin["request_id"], origin["ordinal"], job_id),
        ).fetchone()
    if linked is None:
        raise BoundaryRefused("comment request job link changed")
    authorize_request(
        svc, workspace_id, origin["request_id"], ordinal=origin["ordinal"]
    )


def guard_action(svc: Any, action: Any) -> None:
    if action.job_id:
        authorize_job(svc, action.workspace_id, action.job_id)
    request_id = action.payload.get("request_id")
    revision = action.payload.get("request_revision")
    if action.kind == "comment_advance" or not isinstance(request_id, str):
        return
    authorize_request(
        svc,
        action.workspace_id,
        request_id,
        revision=revision if type(revision) is int else None,
        reply=action.payload if action.kind == "comment_once" else None,
    )


def refuse_advance(svc: Any, action: Any, reason: str) -> dict[str, Any]:
    """Persist a permanent context refusal before settling an advance."""
    request_id, expected = (
        action.payload.get("request_id"),
        action.payload.get("revision"),
    )
    if not isinstance(request_id, str) or type(expected) is not int:
        raise Rejected("comment advance identity is invalid")
    store = CommentRequestStore(svc.database(), action.workspace_id)
    request = store.get(request_id)
    if int(request["revision"]) != expected or request["state"] in FINAL:
        return {"state": "stale"}
    _stop(store, request_id, reason, False, notify=False)
    return {"state": "refused"}


def recover_due(svc: Any, limit: int = 20) -> int:
    """Plan a bounded revision-keyed advance for eligible due requests."""
    with svc.database().transaction() as conn:
        rows = conn.execute(
            """SELECT r.* FROM comment_requests r
               JOIN projects p ON p.workspace_id = r.workspace_id AND p.id = r.project_id
               WHERE r.next_check_at <= CURRENT_TIMESTAMP
                 AND r.state NOT IN
                     ('succeeded', 'refused', 'failed', 'superseded', 'needs_clarification')
                 AND p.status = 'active'
               ORDER BY r.next_check_at, r.id FOR UPDATE OF r SKIP LOCKED LIMIT %s""",
            (max(1, min(limit, 100)),),
        ).fetchall()
        for row in rows:
            revision = int(row["revision"])
            outbox.plan(
                conn,
                str(row["workspace_id"]),
                str(row["project_id"]),
                f"comment-request:{row['id']}",
                [
                    outbox.Planned(
                        "comment_advance",
                        f"comment-advance:{row['id']}:{revision}",
                        repo_id=int(row["repo_id"]),
                        number=int(row["number"]),
                        payload={"request_id": str(row["id"]), "revision": revision},
                    )
                ],
            )
            conn.execute(
                "UPDATE comment_requests SET next_check_at = "
                "CURRENT_TIMESTAMP + INTERVAL '30 seconds' "
                "WHERE workspace_id = %s AND id = %s",
                (row["workspace_id"], row["id"]),
            )
    return len(rows)


def wake(conn: Any, workspace_id: str, job_id: str) -> None:
    conn.execute(
        """UPDATE comment_requests r SET next_check_at = CURRENT_TIMESTAMP
           FROM comment_request_steps s
           WHERE s.workspace_id = %s AND s.job_id = %s
             AND r.workspace_id = s.workspace_id AND r.id = s.request_id
             AND r.state NOT IN ('succeeded', 'refused', 'failed', 'superseded')""",
        (workspace_id, job_id),
    )


def _next(conn: Any, action: Any, request: Mapping[str, Any]) -> None:
    final = request["state"] in FINAL
    conn.execute(
        "UPDATE comment_requests SET next_check_at = CASE WHEN %s THEN NULL "
        "ELSE CURRENT_TIMESTAMP + INTERVAL '30 seconds' END "
        "WHERE workspace_id = %s AND id = %s",
        (final, action.workspace_id, request["id"]),
    )
    if not final:
        return
    reply = (
        comment_replies.clarification(request, question=request["reason"])
        if request["state"] == "needs_clarification"
        else comment_replies.summary(request)
    )
    outbox.plan(
        conn,
        action.workspace_id,
        action.project_id,
        f"comment-request:{request['id']}",
        [
            outbox.Planned(
                reply.kind,
                reply.dedup,
                repo_id=reply.repo_id,
                number=reply.number,
                payload={
                    **reply.payload,
                    "request_id": str(request["id"]),
                    "request_revision": int(request["revision"]),
                },
            )
        ],
    )


def _clarify_target(svc, action, store, project, request, validation) -> bool:
    if (
        request["target_kind"] != "issue"
        or request["template"] != "review"
        or validation.reason != "policy_refused"
        or request.get("target_head")
    ):
        return False
    validated = comment_intake.attach_validation(
        _invocation(svc, project, request), validation
    )
    try:
        target = comment_review.resolve_target(
            svc, project, int(request["repo_id"]), validated
        )
    except Rejected:
        return False
    if not target.question:
        return False
    with store.db.transaction() as conn:
        clarified = store.transition(
            conn,
            str(request["id"]),
            int(request["revision"]),
            (("received", "ready", "running"), "needs_clarification"),
        )
        conn.execute(
            "UPDATE comment_requests SET reason = %s WHERE workspace_id = %s AND id = %s",
            (target.question, store.workspace_id, request["id"]),
        )
        _next(conn, action, {**clarified, "reason": target.question})
    return True


def advance(svc: Any, action: Any) -> dict[str, Any]:
    request_id, expected = (
        action.payload.get("request_id"),
        action.payload.get("revision"),
    )
    if not isinstance(request_id, str) or type(expected) is not int:
        raise Rejected("comment advance identity is invalid")
    store = CommentRequestStore(svc.database(), action.workspace_id)
    request = store.get(request_id)
    if int(request["revision"]) != expected or request["state"] in FINAL:
        # `_stop` already planned a refusal atomically; superseded requests
        # are intentionally silent. A stale advance must not add a summary.
        if request["state"] not in {"refused", "superseded"}:
            with svc.database().transaction() as conn:
                _next(conn, action, request)
        return {"state": "stale"}
    project = WorkspaceStore(svc.database(), action.workspace_id).project(
        str(request["project_id"])
    )
    linked = next(
        (s for s in request["steps"] if s["state"] == "pending" and s["job_id"]),
        None,
    )
    if linked is not None:
        # Dispatch committed its job/link but crashed before marking it running.
        with store.db.transaction() as conn:
            request = store.transition(
                conn,
                request_id,
                int(request["revision"]),
                (("ready", "running"), "running"),
                (int(linked["ordinal"]), ("pending",), "running"),
            )
    running = next((s for s in request["steps"] if s["state"] == "running"), None)
    if running is not None:
        observed = comment_observe.observe(store, request_id, int(running["ordinal"]))
        if observed.state in {"pending", "busy"}:
            with svc.database().transaction() as conn:
                store.transition(
                    conn,
                    request_id,
                    int(request["revision"]),
                    (("running", "waiting"), "running"),
                )
                conn.execute(
                    "UPDATE comment_requests SET next_check_at = "
                    "CURRENT_TIMESTAMP + INTERVAL '30 seconds' "
                    "WHERE workspace_id = %s AND id = %s",
                    (action.workspace_id, request_id),
                )
            return {"state": observed.state}
        request = store.get(request_id)
    if (
        request["steps"]
        and comment_coordinator.reduce(request["template"], request["steps"]).changes
    ):
        # Bind verified predecessor publication before checking the next target.
        with store.db.transaction() as conn:
            comment_coordinator._apply(
                conn,
                project,
                int(request["repo_id"]),
                request_id,
                int(request["revision"]),
                _source(request),
            )
        request = store.get(request_id)
        if request["state"] in FINAL:
            with store.db.transaction() as conn:
                _next(conn, action, request)
            return {"state": request["state"]}
    step = next((s for s in request["steps"] if s["state"] == "pending"), None)
    validation = _validation(svc, project, request, step)
    if validation.reason in UNKNOWN:
        with store.db.transaction() as conn:
            unavailable_expired = bool(
                conn.execute(
                    "SELECT CURRENT_TIMESTAMP - created_at >= %s AS expired "
                    "FROM comment_requests WHERE workspace_id = %s AND id = %s",
                    (UNAVAILABLE_REFUSAL_AFTER, store.workspace_id, request_id),
                ).fetchone()["expired"]
            )
        if unavailable_expired:
            _stop(store, request_id, "policy_unavailable", False)
            return {"state": "refused"}
        raise GitHubUnavailable(503, "comment request recovery")
    if validation.reason:
        if _clarify_target(svc, action, store, project, request, validation):
            return {"state": "needs_clarification"}
        _stop(store, request_id, validation.reason, validation.superseded)
        return {"state": "superseded" if validation.superseded else "refused"}
    try:
        invocation = _invocation(svc, project, request)
    except BoundaryRefused:
        _stop(store, request_id, "source_changed", True)
        return {"state": "superseded"}
    except GitHubError as exc:
        if exc.status == 404:
            _stop(store, request_id, "source_unavailable", True)
            return {"state": "superseded"}
        raise GitHubUnavailable(exc.status, "comment request recovery") from None
    activated = comment_intake.activate(
        svc,
        project,
        int(request["repo_id"]),
        request,
        comment_intake.attach_validation(invocation, validation),
    )
    if activated.state in {"waiting", "succeeded"}:
        return {
            "state": activated.state,
            "job_id": activated.job_id,
        }
    request = store.get(request_id)
    result = comment_coordinator.advance(
        svc,
        project,
        int(request["repo_id"]),
        request_id,
        int(request["revision"]),
        comment_intake.attach_validation(invocation, validation),
    )
    current = store.get(request_id)
    with svc.database().transaction() as conn:
        _next(conn, action, current)
    return {"state": result.state, "job_id": result.job.id if result.job else None}
