"""Create a job from a plane decision (an `enqueue` action, intake, the sweep).

One entry point over the phase-3 job builders, so every path that creates
work — the console, webhooks, the board sweep, an outcome's follow-up —
applies the same pre-dispatch gates and idempotency keys. A builder refusing
(`Rejected`: labels, holds, "already pre-reviewed this head", a paused
project) is a normal answer, returned as `None` with the reason.
"""

from __future__ import annotations

import dataclasses
import logging
from collections.abc import Mapping
from typing import Any

from atc.db import Rejected
from atc.flows import (
    arbitration,
    audit,
    authoring,
    autop_blocker,
    comment_interpret,
    epic,
    gates,
    human_followup_jobs,
    implement,
    implement_quota,
    issue_mention,
    pr_jobs,
    retro,
    review,
    scope_handoff,
    setup,
)
from atc.services import Services
from atc.store import WorkspaceStore
from atc.store.leases import LeaseStore
from atc.store.records import JobRecord

log = logging.getLogger("atc.followups")


def request_origin(job: JobRecord | Mapping[str, Any]) -> tuple[str, int] | None:
    """Read the bounded origin a descendant must inherit, if present."""
    packet = job.packet if isinstance(job, JobRecord) else job
    raw = packet.get("comment_request_origin")
    if not isinstance(raw, Mapping) or set(raw) != {"request_id", "ordinal"}:
        return None
    request_id, ordinal = raw.get("request_id"), raw.get("ordinal")
    if not isinstance(request_id, str) or type(ordinal) is not int:
        return None
    return request_id, ordinal


def target_purpose(job: JobRecord) -> tuple[str, str]:
    """Canonical lifecycle target and purpose for exact reuse decisions."""
    packet = job.packet
    pr = packet.get("pr") if isinstance(packet.get("pr"), Mapping) else {}
    head = str(pr.get("head_sha") or packet.get("head_sha") or "").lower()
    action = "review" if job.kind == "pr_review" else "code"
    source = packet.get("comment_request_source") or {}
    identity = ":".join(
        str(value or "")
        for value in (
            source.get("surface") if isinstance(source, Mapping) else "",
            source.get("id") if isinstance(source, Mapping) else "",
            packet.get("source"),
            packet.get("review_id"),
            packet.get("comment_id"),
        )
    )
    return job.target.casefold(), f"{action}:{head}:{identity}"


def _serialize_target(conn: Any, project, job: JobRecord) -> None:
    """Join ordinary and unified creation under the same scoped target lock."""
    _target, separator, number = job.target.rpartition("#")
    if job.repo_id is None or not separator or not number.isdigit():
        return
    target_kind = "issue" if job.kind in {"implement", "issue_mention"} else "pr"
    key = (
        f"comment-target:{project.workspace_id}:{project.id}:"
        f"{job.repo_id}:{target_kind}:{number}"
    )
    conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", (key,))


def build(svc: Services, project, spec: Mapping[str, Any]) -> JobRecord:
    """The job a spec describes (raises `Rejected` when a gate refuses)."""
    kind = str(spec["kind"])
    repo_id = int(spec["repo_id"]) if spec.get("repo_id") is not None else None
    priority = str(spec.get("priority") or "P1")
    number = int(spec.get("number") or 0)
    if kind == "implement":
        return implement.build_job(
            svc,
            project,
            repo_id,
            number,
            priority,
            base=spec.get("base"),
            epic=spec.get("epic"),
            direct=bool(spec.get("direct")),
        )
    if kind == "pr_review":
        return review.build_pr_review_job(
            svc,
            project,
            repo_id,
            number,
            forced=bool(spec.get("forced")),
            operator_note=str(spec.get("note") or ""),
            priority=priority,
            arbitration_head=str(spec.get("arbitration_head") or ""),
            terminal_rearm=bool(spec.get("terminal_rearm")),
            round_cap_previous_head=str(spec.get("round_cap_previous_head") or ""),
            round_cap_expected_head=str(spec.get("round_cap_expected_head") or ""),
        )
    if kind == "pre_review":
        return review.build_pre_review_job(
            svc,
            project,
            repo_id,
            number,
            issue=spec.get("issue"),
            priority=priority,
            operator_note=str(spec.get("note") or ""),
            vouched=bool(spec.get("vouched")),
        )
    if kind == "ci_fix":
        return pr_jobs.build_ci_fix_job(
            svc, project, repo_id, number, priority=priority
        )
    if kind == "conflict_fix":
        return pr_jobs.build_conflict_fix_job(
            svc, project, repo_id, number, priority=priority
        )
    if kind == "address_review":
        return pr_jobs.build_address_review_job(
            svc,
            project,
            repo_id,
            number,
            review_id=spec.get("review_id"),
            comment_id=spec.get("comment_id"),
            comment_kind=str(spec.get("comment_kind") or "issue"),
            # Absent: a review id is reviewer feedback, a comment id the
            # conversation mention. "mention" with a review id is a
            # review-body mention (f10f526).
            source=spec.get("source") or None,
            priority=priority,
        )
    if kind == "apply_suggestion":
        return pr_jobs.build_apply_suggestion_job(
            svc, project, repo_id, number, int(spec["comment_id"]), priority=priority
        )
    if kind == "address_issue_comment":
        return pr_jobs.build_issue_comment_job(
            svc, project, repo_id, number, int(spec["comment_id"]), priority=priority
        )
    if kind == scope_handoff.KIND:
        return scope_handoff.build_job(
            svc,
            project,
            repo_id,
            number,
            int(spec["comment_id"]),
            str(spec["body_digest"]),
            priority=priority,
        )
    if kind == "issue_mention":
        return issue_mention.build_job(
            svc, project, repo_id, number, int(spec["comment_id"]), priority=priority
        )
    if kind == "epic_finalize":
        return epic.build_epic_finalize_job(
            svc,
            project,
            repo_id,
            number,
            branch=spec.get("branch"),
            priority=priority,
            epic_repo_id=spec.get("epic_repo_id"),
            releases=int(spec.get("releases") or 1),
            release_repos=spec.get("release_repos") or (),
            release_order=spec.get("release_order") or (),
        )
    if kind == "retro":
        return retro.build_retro_job(svc, project)
    if kind == "project_audit":
        return audit.build_job(
            svc, project, trigger=str(spec.get("trigger") or "manual")
        )
    if kind == comment_interpret.KIND:
        return comment_interpret.build_job(
            svc,
            project,
            repo_id,
            request=spec["request"],
            instruction=str(spec["instruction"]),
            context=str(spec.get("context") or ""),
            facts=spec.get("facts") or (),
            priority=priority,
        )
    if kind == human_followup_jobs.KIND:
        return human_followup_jobs.build_job(
            svc,
            project,
            epic_repo=str(spec["epic_repo"]),
            number=number,
            branch=str(spec["branch"]),
            releases=spec.get("releases") or (),
        )
    if kind in (authoring.KIND, setup.KIND):
        # Only `authoring.send_message` / `queue_turn` create a turn: under
        # the session lock, recorded on the session (FR-012). A turn queued
        # here would leave the session without its job and never settle it.
        raise Rejected(
            f"a {kind.removesuffix('_turn')} turn is queued from its session"
        )
    if kind == arbitration.KIND:
        # Not in `_REPLACE_TERMINAL`: one job per finding set per head (F045-3).
        return arbitration.build_job(
            svc,
            project,
            repo_id,
            number,
            head_sha=str(spec["head_sha"]),
            stage=str(spec["stage"]),
            findings=str(spec.get("findings") or ""),
            issue=spec.get("issue"),
            review_id=spec.get("review_id"),
            reply_id=spec.get("reply_id"),
            reply_kind=spec.get("reply_kind"),
            priority=priority,
        )
    raise Rejected(f"unknown job kind {kind!r}")


# Kinds whose logical key is reused after the previous job ended (a new round
# on the same PR or issue, a project's next audit); retro keeps its one-per-day key. `issue_mention`
# is keyed by its comment and deliberately absent: a finished mention's
# redelivery never runs again (the core's `issuemention:` dedup), and neither
# is `epic_human_followups`: one analysis per release set, ever (spec 023).
_REPLACE_TERMINAL = frozenset(
    {
        "implement",
        "pr_review",
        "pre_review",
        "ci_fix",
        "conflict_fix",
        "address_review",
        "apply_suggestion",
        "address_issue_comment",
        "epic_finalize",
        "project_audit",
        # A retry of the same person message after its turn ended (S3.6).
        "authoring_turn",
        "setup_turn",
    }
)


def enqueue(
    svc: Services,
    workspace_id: str,
    project_id: str,
    spec: Mapping[str, Any],
    *,
    origin: tuple[str, int] | None = None,
) -> str | None:
    """Create (or return the live) job for `spec`; None when a gate refused."""
    project = WorkspaceStore(svc.database(), workspace_id).project(project_id)
    try:
        job = build(svc, project, spec)
        return create(svc, project, job, origin=origin).id
    except Rejected as exc:  # a builder, or `audit.guard` at insertion
        log.info("follow-up %s refused: %s", spec.get("kind"), exc)
        return None


def create(
    svc: Services,
    project,
    job: JobRecord,
    *,
    origin: tuple[str, int] | None = None,
) -> JobRecord:
    """Create a built job behind the attempt-cap gates (`gates.check`), in one
    transaction with the gate's hand-off when it stops the job."""
    with svc.database().transaction() as conn:
        return create_in(conn, svc, project, job, origin=origin)


def _repo(conn: Any, job: JobRecord) -> str:
    if job.repo_id is None:
        return ""
    return conn.execute(
        "SELECT full_name FROM github_repos WHERE id = %s", (job.repo_id,)
    ).fetchone()["full_name"]


def create_in(
    conn: Any,
    svc: Services,
    project,
    job: JobRecord,
    *,
    origin: tuple[str, int] | None = None,
) -> JobRecord:
    """`create` inside the caller's transaction (webhook intake commits the
    delivery's dedup row, its jobs and their gates together)."""
    store = LeaseStore(svc.database(), project.workspace_id)
    _serialize_target(conn, project, job)
    _target_repo, separator, target_number = job.target.rpartition("#")
    if (
        separator
        and target_number.isdigit()
        and autop_blocker.parked(
            conn,
            project.workspace_id,
            project.id,
            _repo(conn, job),
            int(target_number),
            job.kind,
        )
    ):
        raise Rejected(f"{job.kind} target is parked on an Autop blocker")
    if origin is not None:
        request_id, ordinal = origin
        if not isinstance(request_id, str) or type(ordinal) is not int:
            raise Rejected("comment request origin revision is invalid")
        job = dataclasses.replace(
            job,
            packet={
                **job.packet,
                "comment_request_origin": {
                    "request_id": request_id,
                    "ordinal": ordinal,
                },
            },
        )
    replace = job.kind in _REPLACE_TERMINAL
    if job.kind == audit.KIND:  # serialized; raises Rejected: auto once
        audit.guard(conn, project, str(job.packet.get("trigger") or "manual"))
    if job.kind == arbitration.KIND:  # raises Rejected: every finding ruled
        job = arbitration.revalidate(conn, project.workspace_id, _repo(conn, job), job)
    live = conn.execute(
        "SELECT id FROM jobs WHERE workspace_id = %s AND idempotency_key = %s "
        "AND state NOT IN ('succeeded', 'failed', 'exhausted', 'cancelled', "
        "'needs_human', 'skipped')",
        (project.workspace_id, job.idempotency_key),
    ).fetchone()
    if live is None:
        stop, plan = gates.check(
            conn,
            job,
            project.workspace_id,
            _repo(conn, job),
            dict(project.config or {}),
        )
        if stop is not None:
            if job.kind == "implement" and (
                "unchanged" in stop.note or stop.note == implement_quota.NOTE
            ):
                # 1d78186 (#518): an identical unchanged incident refreshes
                # the one terminal row and counts it (`incident_count`)
                # instead of adding a row per sweep.
                same = store.coalesce_terminal_in(
                    conn, job.idempotency_key, stop.state, stop.note
                )
                if same is not None:
                    return same
            job = dataclasses.replace(job, state=stop.state, note=stop.note)
            created = store.create_job_in(conn, job, replace_terminal=replace)
            plan.flush(conn)
            return created
    return store.create_job_in(conn, job, replace_terminal=replace)
