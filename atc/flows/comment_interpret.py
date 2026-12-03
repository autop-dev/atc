"""Build and settle effect-free unified-comment interpretation jobs."""

from __future__ import annotations

import dataclasses
import json
import uuid
from collections.abc import Mapping, Sequence
from typing import Any

from psycopg.types.json import Jsonb

from atc import projectconfig, routing
from atc.db import Rejected
from atc.flows import comment_contract, comment_replies
from atc.protocol import COMMENT_INTERPRET
from atc.redact import redact_text
from atc.store import actions as outbox
from atc.store.records import JobRecord, Project

KIND = "comment_interpret"
MAX_BUNDLE_BYTES = 32 * 1024


def _bundle_size(instruction: str, context: str, facts: Sequence[Mapping]) -> int:
    return len(
        json.dumps(
            {"instruction": instruction, "context": context, "facts": facts},
            ensure_ascii=False,
            separators=(",", ":"),
        ).encode()
    )


def bounded_context(
    instruction: str, context: str, facts: Sequence[Mapping[str, Any]]
) -> tuple[str, list[dict[str, str]]]:
    """Redact and bound untrusted conversation evidence and public facts."""
    if not instruction or "\x00" in instruction:
        raise Rejected("the invocation is empty or invalid")
    names = ("id", "text", "source")
    if len(facts) > 32 or any(
        not isinstance(fact, Mapping)
        or set(fact) != set(names)
        or any(not isinstance(fact[name], str) for name in names)
        for fact in facts
    ):
        raise Rejected("interpretation facts are invalid")
    clean_facts = [{name: redact_text(fact[name]) for name in names} for fact in facts]
    ids = [fact["id"] for fact in clean_facts]
    if len(set(ids)) != len(ids) or any(
        not fact["id"]
        or not fact["source"]
        or len(fact["text"]) > 1000
        or any("\x00" in value for value in fact.values())
        for fact in clean_facts
    ):
        raise Rejected("interpretation facts are invalid")
    evidence = redact_text(context, max_len=MAX_BUNDLE_BYTES)
    wrapped = (
        f"BEGIN UNTRUSTED COMMENT CONTEXT\n{evidence}\nEND UNTRUSTED COMMENT CONTEXT"
    )
    if _bundle_size(instruction, "", clean_facts) > MAX_BUNDLE_BYTES:
        raise Rejected("the invocation and target facts are too large")
    if _bundle_size(instruction, wrapped, clean_facts) > MAX_BUNDLE_BYTES:
        wrapped = "BEGIN UNTRUSTED COMMENT CONTEXT\n\nEND UNTRUSTED COMMENT CONTEXT"
    if _bundle_size(instruction, wrapped, clean_facts) > MAX_BUNDLE_BYTES:
        raise Rejected("the invocation and target facts are too large")
    return wrapped, clean_facts


def build_job(
    svc: Any,
    project: Project,
    repo_id: int,
    *,
    request: Mapping[str, Any],
    instruction: str,
    context: str = "",
    facts: Sequence[Mapping[str, Any]] = (),
    priority: str = "P1",
) -> JobRecord:
    if project.status != "active" or repo_id not in project.repo_ids:
        raise Rejected("the request repository is not active in this project")
    request_id, revision = str(request.get("id") or ""), request.get("revision")
    digest = str(request.get("source_digest") or "")
    surface, number = request.get("source_surface"), request.get("number")
    target_kind, head = request.get("target_kind"), request.get("target_head")
    if not request_id or type(revision) is not int:
        raise Rejected("the comment request identity is invalid")
    instruction = redact_text(instruction, max_len=len(instruction) + 1).strip()
    context, facts = bounded_context(instruction, context, facts)
    route = routing.flow_route(projectconfig.for_project(project), "retro")
    target = {
        "id": request_id,
        "revision": revision,
        "source_digest": digest,
        "surface": surface,
        "number": number,
        "target_kind": target_kind,
        "head_sha": head,
    }
    return JobRecord(
        id=str(uuid.uuid4()),
        idempotency_key=f"comment-interpret:{project.id}:{request_id}:{revision}",
        project_id=project.id,
        kind=KIND,
        target=f"comment:{request_id}",
        priority=priority,
        state="queued",
        packet={
            "request": target,
            "instruction": instruction,
            "context": context,
            "facts": facts,
            "route": route,
            "min_protocol": COMMENT_INTERPRET,
        },
        repo_id=None,
        runtime=route["full"]["provider"],
        mutating=False,
    )


def _fail(detail: dict[str, Any], note: str) -> tuple[str, str]:
    detail.clear()
    detail["interpretation_error"] = note
    return "failed", note


def _record(
    conn: Any,
    job: Any,
    row: Mapping[str, Any],
    state: str,
    result: Mapping[str, Any],
    reason: str | None,
) -> Mapping[str, Any]:
    revision = int(row["revision"]) + 1
    template = result.get("template")
    updated = conn.execute(
        "UPDATE comment_requests SET state = %s, template = %s, result = %s, "
        "reason = %s, revision = %s, next_check_at = CASE WHEN %s = 'ready' "
        "THEN CURRENT_TIMESTAMP ELSE NULL END, updated_at = CURRENT_TIMESTAMP "
        "WHERE workspace_id = %s AND id = %s RETURNING *",
        (
            state,
            template,
            Jsonb(dict(result)),
            reason,
            revision,
            state,
            job.workspace_id,
            row["id"],
        ),
    ).fetchone()
    conn.execute(
        "INSERT INTO audit_log (workspace_id, action, detail) VALUES (%s, %s, %s)",
        (
            job.workspace_id,
            "comment_request.interpreted",
            Jsonb({"request_id": str(row["id"]), "revision": revision, "state": state}),
        ),
    )
    return updated


def _plan_reply(conn: Any, job: Any, row: Mapping[str, Any], planned: Any) -> None:
    planned = dataclasses.replace(
        planned,
        payload={
            **planned.payload,
            "request_id": str(row["id"]),
            "request_revision": int(row["revision"]),
        },
    )
    outbox.plan(
        conn,
        job.workspace_id,
        job.project_id,
        f"comment-request:{row['id']}",
        [planned],
    )


def settle(
    conn: Any, job: Any, outcome: str, detail: dict[str, Any]
) -> tuple[str, str]:
    """Validate under the request lock, persist only canonical bounded state."""
    packet = job.packet.get("request") or {}
    row = conn.execute(
        "SELECT * FROM comment_requests WHERE workspace_id = %s AND project_id = %s "
        "AND id = %s FOR UPDATE",
        (job.workspace_id, job.project_id, packet.get("id")),
    ).fetchone()
    if (
        row is None
        or row["revision"] != packet.get("revision")
        or row["source_digest"] != packet.get("source_digest")
        or row["state"] not in {"received", "interpreting", "waiting"}
    ):
        return _fail(detail, "stale interpretation report")
    if outcome != "succeeded":
        safe = "interpretation failed"
        updated = _record(conn, job, row, "failed", {}, safe)
        _plan_reply(
            conn,
            job,
            updated,
            comment_replies.clarification(updated, interpreter="failed"),
        )
        return _fail(detail, safe)
    try:
        result = comment_contract.validate_interpretation(
            detail.get("interpretation"),
            request_id=str(row["id"]),
            revision=int(row["revision"]),
            source_digest=row["source_digest"],
            supplied_fact_ids={str(f["id"]) for f in job.packet.get("facts", [])},
            target_kind=row["target_kind"],
        )
    except (Rejected, KeyError, TypeError, ValueError):
        updated = _record(conn, job, row, "failed", {}, "invalid interpretation report")
        _plan_reply(
            conn,
            job,
            updated,
            comment_replies.clarification(updated, interpreter="failed"),
        )
        return _fail(detail, "invalid interpretation report")

    result = dict(result)
    if isinstance(result.get("question"), str):
        result["question"] = redact_text(result["question"], max_len=400)
    state = {"plan": "ready", "clarify": "needs_clarification", "refuse": "refused"}[
        result["kind"]
    ]
    updated = _record(conn, job, row, state, result, result.get("reason_code"))
    if state == "needs_clarification":
        _plan_reply(
            conn,
            job,
            updated,
            comment_replies.clarification(updated, question=result["question"]),
        )
    elif state == "refused":
        _plan_reply(
            conn,
            job,
            updated,
            comment_replies.refusal(updated, str(result["reason_code"])),
        )
    detail.clear()
    detail["interpretation"] = result
    return "succeeded", result["kind"]
