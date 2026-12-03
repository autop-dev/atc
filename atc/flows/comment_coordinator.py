"""Reduce and dispatch bounded unified-comment role sequences (spec 074 US10)."""

from __future__ import annotations

import dataclasses
import re
from collections.abc import Mapping, Sequence
from typing import Any

from psycopg.types.json import Jsonb

from atc.db import Conflict, Rejected
from atc.flows import comment_issue, comment_pr, comment_review
from atc.store.comment_requests import CommentRequestStore
from atc.store.identity import valid_uuid
from atc.store.records import JobRecord, Project

_SHA = re.compile(r"^[0-9a-f]{40}$")
_STATES = {"pending", "running", "succeeded", "skipped", "blocked", "failed"}
_LAYOUTS = {
    "code": (("code", None),),
    "review": (("review", None),),
    "code_review": (("code", None), ("review", "published")),
    "review_fix_review": (
        ("review", None),
        ("code", "findings"),
        ("review", "repair_published"),
    ),
}


@dataclasses.dataclass(frozen=True)
class Decision:
    state: str
    dispatch: int | None = None
    changes: tuple[tuple[int, str, int | None, str | None], ...] = ()


@dataclasses.dataclass(frozen=True)
class Advance:
    state: str
    job: JobRecord | None = None
    ordinal: int | None = None


def stage_specs(
    template: str, target_kind: str, number: int, head: str | None
) -> tuple[dict[str, Any], ...]:
    try:
        layout = _LAYOUTS[template]
    except KeyError:
        raise Rejected("unsupported unified comment sequence") from None
    if template == "review_fix_review" and target_kind != "pr":
        raise Rejected("review repair sequence requires a pull request")
    if target_kind == "pr" and (not head or not _SHA.fullmatch(head.lower())):
        raise Rejected("pull request sequence requires a verified head")
    return tuple(
        {
            "ordinal": ordinal,
            "action": action,
            "condition": condition,
            "target_number": number,
            "target_head": head
            if (ordinal == 0 or template == "review_fix_review")
            and not (target_kind == "issue" and action == "code")
            else None,
        }
        for ordinal, (action, condition) in enumerate(layout)
    )


def _published(step: Mapping[str, Any]) -> tuple[int, str] | None:
    evidence = step.get("result_evidence") or {}
    if not isinstance(evidence, Mapping):
        return None
    number, head = evidence.get("number"), str(evidence.get("head") or "").lower()
    if (
        evidence.get("verified") is True
        and evidence.get("outcome") == "published"
        and type(number) is int
        and number > 0
        and _SHA.fullmatch(head)
    ):
        return number, head
    return None


def reduce(template: str, steps: Sequence[Mapping[str, Any]]) -> Decision:
    layout = _LAYOUTS.get(template)
    if (
        layout is None
        or len(steps) != len(layout)
        or any(
            int(step.get("ordinal", -1)) != ordinal
            or step.get("action") != action
            or step.get("condition") != condition
            for ordinal, (step, (action, condition)) in enumerate(
                zip(steps, layout, strict=True)
            )
        )
    ):
        raise Rejected("unsupported or malformed unified comment sequence")
    changes: list[tuple[int, str, int | None, str | None]] = []
    for ordinal, step in enumerate(steps):
        state = step["state"]
        if state not in _STATES:
            raise Rejected("unsupported or malformed unified comment sequence")
        if state in {"failed", "blocked"}:
            changes.extend(
                (later, "blocked", None, None)
                for later in range(ordinal + 1, len(steps))
                if steps[later]["state"] not in {"succeeded", "skipped", "blocked"}
            )
            return Decision(
                "blocked" if len(steps) > 1 else "failed", changes=tuple(changes)
            )
        if state == "running":
            return Decision("running")
        if state == "pending":
            return Decision("running", ordinal, tuple(changes))
        if state == "skipped":
            continue

        evidence = step.get("result_evidence") or {}
        if not isinstance(evidence, Mapping):
            raise Rejected("malformed unified comment evidence")
        if template == "code_review" and ordinal == 0:
            published = _published(step)
            if not published:
                changes.append((1, "blocked", None, None))
                return Decision("blocked", changes=tuple(changes))
            if steps[1]["state"] == "pending":
                changes.append((1, "pending", *published))
        elif template == "review_fix_review" and ordinal == 0:
            if evidence.get("verified") is not True:
                changes.extend(((1, "blocked", None, None), (2, "blocked", None, None)))
                return Decision("blocked", changes=tuple(changes))
            if evidence.get("outcome") == "clean":
                changes.extend(((1, "skipped", None, None), (2, "skipped", None, None)))
                return Decision("succeeded", changes=tuple(changes))
            if evidence.get("outcome") != "findings":
                changes.extend(((1, "blocked", None, None), (2, "blocked", None, None)))
                return Decision("blocked", changes=tuple(changes))
        elif template == "review_fix_review" and ordinal == 1:
            published = _published(step)
            if (
                not published
                or published[1] == str(step.get("target_head") or "").lower()
            ):
                changes.append((2, "blocked", None, None))
                return Decision("blocked", changes=tuple(changes))
            if steps[2]["state"] == "pending":
                changes.append((2, "pending", *published))
    return Decision("succeeded", changes=tuple(changes))


def _apply(
    conn: Any,
    project: Project,
    repo_id: int,
    request_id: str,
    expected_revision: int,
    source: Any,
) -> tuple[Decision, int]:
    if not valid_uuid(request_id):
        raise Rejected("comment request does not exist")
    row = conn.execute(
        "SELECT * FROM comment_requests WHERE workspace_id = %s AND project_id = %s "
        "AND repo_id = %s AND id = %s FOR UPDATE",
        (project.workspace_id, project.id, repo_id, request_id),
    ).fetchone()
    if row is None:
        raise Rejected("comment request does not exist")
    bound = (
        row["source_surface"],
        int(row["source_id"]),
        str(row["source_author"]).casefold(),
        row["source_digest"],
        row["source_updated_at"],
        row["source_permalink"],
        int(row["number"]),
        row["target_kind"],
    )
    expected = (
        source.surface,
        source.id,
        source.author.casefold(),
        source.digest,
        source.updated_at,
        source.permalink,
        source.number,
        source.target_kind,
    )
    if bound != expected:
        raise Rejected("comment request source changed")
    if int(row["revision"]) != expected_revision or row["state"] not in {
        "ready",
        "running",
    }:
        raise Conflict("comment request revision or state changed")
    steps = conn.execute(
        "SELECT * FROM comment_request_steps WHERE workspace_id = %s "
        "AND request_id = %s ORDER BY ordinal",
        (project.workspace_id, request_id),
    ).fetchall()
    decision = reduce(str(row["template"] or ""), steps)
    revision = expected_revision + 1
    for ordinal, state, number, head in decision.changes:
        conn.execute(
            "UPDATE comment_request_steps SET state = %s, "
            "target_number = COALESCE(%s, target_number), target_head = COALESCE(%s, target_head), "
            "source_revision = %s, updated_at = CURRENT_TIMESTAMP "
            "WHERE workspace_id = %s AND request_id = %s AND ordinal = %s",
            (state, number, head, revision, project.workspace_id, request_id, ordinal),
        )
    conn.execute(
        "UPDATE comment_requests SET state = %s, revision = %s, "
        "target_head = COALESCE(%s, target_head), updated_at = CURRENT_TIMESTAMP "
        "WHERE workspace_id = %s AND id = %s",
        (
            decision.state,
            revision,
            next(
                (change[3] for change in reversed(decision.changes) if change[3]), None
            ),
            project.workspace_id,
            request_id,
        ),
    )
    conn.execute(
        "INSERT INTO audit_log (workspace_id, action, detail) VALUES (%s, %s, %s)",
        (
            project.workspace_id,
            "comment_request.advanced",
            Jsonb(
                {
                    "request_id": request_id,
                    "revision": revision,
                    "state": decision.state,
                }
            ),
        ),
    )
    return decision, revision


def _record_refusal(
    conn: Any,
    project: Project,
    repo_id: int,
    request_id: str,
    ordinal: int,
    expected_revision: int,
    refusal: Rejected,
) -> str:
    row = conn.execute(
        "SELECT * FROM comment_requests WHERE workspace_id = %s AND project_id = %s "
        "AND repo_id = %s AND id = %s FOR UPDATE",
        (project.workspace_id, project.id, repo_id, request_id),
    ).fetchone()
    if (
        row is None
        or int(row["revision"]) != expected_revision
        or row["state"] != "running"
    ):
        raise Conflict("comment request revision or state changed")
    steps = conn.execute(
        "SELECT * FROM comment_request_steps WHERE workspace_id = %s "
        "AND request_id = %s ORDER BY ordinal FOR UPDATE",
        (project.workspace_id, request_id),
    ).fetchall()
    if (
        ordinal >= len(steps)
        or int(steps[ordinal]["ordinal"]) != ordinal
        or steps[ordinal]["state"] != "pending"
        or steps[ordinal]["job_id"] is not None
        or any(step["state"] != "pending" for step in steps[ordinal + 1 :])
    ):
        raise Conflict("comment request dispatch stage changed")

    revision = expected_revision + 1
    reason = str(refusal)[:2000]
    conn.execute(
        "UPDATE comment_request_steps SET state = 'failed', result_evidence = %s, "
        "source_revision = %s, updated_at = CURRENT_TIMESTAMP "
        "WHERE workspace_id = %s AND request_id = %s AND ordinal = %s",
        (
            Jsonb({"verified": False, "outcome": "refused", "reason": reason}),
            revision,
            project.workspace_id,
            request_id,
            ordinal,
        ),
    )
    conn.execute(
        "UPDATE comment_request_steps SET state = 'blocked', source_revision = %s, "
        "updated_at = CURRENT_TIMESTAMP WHERE workspace_id = %s AND request_id = %s "
        "AND ordinal > %s",
        (revision, project.workspace_id, request_id, ordinal),
    )
    state = "blocked" if len(steps) > 1 else "refused"
    conn.execute(
        "UPDATE comment_requests SET state = %s, reason = %s, revision = %s, "
        "updated_at = CURRENT_TIMESTAMP WHERE workspace_id = %s AND id = %s",
        (state, reason, revision, project.workspace_id, request_id),
    )
    conn.execute(
        "INSERT INTO audit_log (workspace_id, action, detail) VALUES (%s, %s, %s)",
        (
            project.workspace_id,
            "comment_request.dispatch_refused",
            Jsonb(
                {
                    "request_id": request_id,
                    "revision": revision,
                    "ordinal": ordinal,
                    "state": state,
                }
            ),
        ),
    )
    return state


def advance(
    svc: Any,
    project: Project,
    repo_id: int,
    request_id: str,
    expected_revision: int,
    validated: Any,
    *,
    priority: str = "P1",
) -> Advance:
    store = CommentRequestStore(svc.database(), project.workspace_id)
    with svc.database().transaction() as conn:
        decision, revision = _apply(
            conn,
            project,
            repo_id,
            request_id,
            expected_revision,
            validated.invocation.source_identity,
        )
    if decision.dispatch is None:
        return Advance(decision.state)
    request = store.get(request_id)
    step = request["steps"][decision.dispatch]
    args = (svc, project, repo_id, request_id, decision.dispatch, revision, validated)
    try:
        if step["action"] == "review":
            job = comment_review.dispatch(*args, priority=priority)
        elif validated.invocation.target_kind == "issue":
            job = comment_issue.dispatch(*args, priority=priority)
        else:
            job = comment_pr.dispatch(*args, priority=priority)
    except Rejected as refusal:
        with svc.database().transaction() as conn:
            state = _record_refusal(
                conn,
                project,
                repo_id,
                request_id,
                decision.dispatch,
                revision,
                refusal,
            )
        return Advance(state, ordinal=decision.dispatch)
    linked = store.get(request_id)
    with svc.database().transaction() as conn:
        store.transition(
            conn,
            request_id,
            int(linked["revision"]),
            (("ready", "running"), "running"),
            (decision.dispatch, ("pending",), "running"),
        )
    return Advance("running", job, decision.dispatch)
