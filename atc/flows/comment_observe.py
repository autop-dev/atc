"""Project verified lifecycle evidence onto unified-comment stages (US11)."""

from __future__ import annotations

import dataclasses
import re
from collections.abc import Mapping
from typing import Any

from atc.store.comment_requests import CommentRequestStore

_SHA = re.compile(r"^[0-9a-f]{40}$")
_ACTIVE = frozenset({"queued", "leased", "reconciling"})
_REVIEW = frozenset({"pr_review"})
_CODE = frozenset(
    {
        "implement",
        "issue_mention",
        "address_review",
        "ci_fix",
        "conflict_fix",
        "pre_review",
    }
)
_TERMINAL_STAGES = frozenset({"succeeded", "failed", "blocked", "skipped"})


@dataclasses.dataclass(frozen=True)
class Observation:
    state: str
    job_id: str | None = None
    evidence: Mapping[str, Any] = dataclasses.field(default_factory=dict)
    reason: str | None = None


def _head(packet: Mapping[str, Any]) -> str:
    pr = packet.get("pr") if isinstance(packet.get("pr"), Mapping) else {}
    return str(pr.get("head_sha") or packet.get("head_sha") or "").lower()


def _source_matches(
    request: Mapping[str, Any], step: Mapping[str, Any], packet: Mapping[str, Any]
) -> bool:
    origin = packet.get("comment_request_origin")
    if (
        isinstance(origin, Mapping)
        and str(origin.get("request_id")) == str(request["id"])
        and origin.get("ordinal") == step["ordinal"]
    ):
        return True
    source = packet.get("comment_request_source")
    if isinstance(source, Mapping):
        return source.get("surface") == request["source_surface"] and str(
            source.get("id")
        ) == str(request["source_id"])
    legacy_surface = {
        "issue": "issue_comment",
        "review": "review_comment",
        "pull_request_review": "review_body",
    }.get(packet.get("comment_kind"))
    return legacy_surface == request["source_surface"] and str(
        packet.get("comment_id")
    ) == str(request["source_id"])


def _matches(
    request: Mapping[str, Any],
    step: Mapping[str, Any],
    job: Mapping[str, Any],
    repair_review_id: str | None,
) -> bool:
    packet = job.get("packet") if isinstance(job.get("packet"), Mapping) else {}
    action = step["action"]
    if action == "review":
        if job["kind"] not in _REVIEW:
            return False
    elif action == "code":
        repair = (
            job["kind"] == "address_review"
            and step.get("condition") == "findings"
            and repair_review_id is not None
            and packet.get("source") == "bot"
            and str(packet.get("review_id")) == repair_review_id
        )
        if job["kind"] not in _CODE or not (
            repair or _source_matches(request, step, packet)
        ):
            return False
    else:
        return False
    expected = str(step.get("target_head") or "").lower()
    return not expected or _head(packet) == expected


def _review_outcome(snapshot: Mapping[str, Any]) -> Observation:
    job, step, post = snapshot["job"], snapshot["step"], snapshot["post"]
    job_id = str(job["id"])
    if job["state"] in _ACTIVE:
        return Observation("pending", job_id)
    note = str(job.get("note") or "").casefold()
    if job["state"] == "needs_human" or "hold" in note or "blocked" in note:
        return Observation("blocked", job_id, reason="review lifecycle is on hold")
    if not post or post["state"] != "posted":
        return Observation("failed", job_id, reason="review was not posted")
    if post.get("policy_hold") is True:
        return Observation("blocked", job_id, reason="review has a policy hold")
    detail = post.get("detail") if isinstance(post.get("detail"), Mapping) else {}
    if detail.get("spec_defect_hold") is True:
        return Observation("blocked", job_id, reason="review has a spec-defect hold")
    head = str(step.get("target_head") or "").lower()
    if (
        int(post["pr_number"]) != int(step["target_number"])
        or str(post["head_sha"]).lower() != head
    ):
        return Observation("failed", job_id, reason="review is for a stale target")
    packet = job.get("packet") or {}
    if packet.get("review_coverage") or detail.get("review_coverage"):
        return Observation("failed", job_id, reason="review coverage is incomplete")
    if job["state"] != "succeeded":
        return Observation("failed", job_id, reason="review did not complete")
    verdict = post.get("verdict")
    if verdict not in {"APPROVE", "REQUEST_CHANGES"}:
        return Observation("failed", job_id, reason="review verdict is unavailable")
    outcome = "clean" if verdict == "APPROVE" else "findings"
    evidence = {
        "verified": True,
        "outcome": outcome,
        "head": head,
        "post": str(post["job_id"]),
    }
    github_ids = post.get("github_ids")
    if (
        isinstance(github_ids, list)
        and github_ids
        and not isinstance(github_ids[0], bool)
        and isinstance(github_ids[0], (int, str))
    ):
        evidence["review_id"] = str(github_ids[0])
    return Observation("succeeded", job_id, evidence)


def _published(snapshot: Mapping[str, Any]) -> Observation:
    job, step, attempt = snapshot["job"], snapshot["step"], snapshot["attempt"]
    job_id = str(job["id"])
    if job["state"] in _ACTIVE:
        return Observation("pending", job_id)
    note = str(job.get("note") or "").casefold()
    if job["state"] == "needs_human" or "hold" in note or "blocked" in note:
        return Observation("blocked", job_id, reason="lifecycle work is on hold")
    if job["state"] != "succeeded" or not attempt or attempt["state"] != "succeeded":
        return Observation("failed", job_id, reason="lifecycle work did not complete")
    detail = (
        attempt.get("outcome") if isinstance(attempt.get("outcome"), Mapping) else {}
    )
    run = detail.get("run") if isinstance(detail.get("run"), Mapping) else {}
    if run.get("ok") is not True:
        return Observation("failed", job_id, reason="successful run is unverified")

    completion = (
        detail.get("completion")
        if isinstance(detail.get("completion"), Mapping)
        else {}
    )
    reported_number = completion.get("pr") if "pr" in completion else detail.get("pr")
    target_number = step.get("target_number")
    if (
        job["kind"] not in {"issue_mention", "implement"}
        and reported_number is not None
        and (
            type(reported_number) is not int
            or reported_number < 1
            or reported_number != target_number
        )
    ):
        return Observation("failed", job_id, reason="publication is for a stale target")
    if job["kind"] == "issue_mention" and completion.get("replied") is True:
        return Observation(
            "succeeded", job_id, {"verified": True, "outcome": "no_change"}
        )
    if completion.get("effect") == "reply":
        before = str(detail.get("remote_head_before") or "").lower()
        after = str(detail.get("remote_head_after") or "").lower()
        target = str(step.get("target_head") or "").lower()
        if _SHA.fullmatch(target) and before == after == target:
            return Observation(
                "succeeded",
                job_id,
                {"verified": True, "outcome": "no_change"},
            )

    number = reported_number
    number = number if type(number) is int and number > 0 else None
    if job["kind"] in {"issue_mention", "implement"}:
        head = str(detail.get("pushed_sha") or detail.get("head_sha") or "").lower()
        if run.get("pushed") is not True:
            head = ""
    else:
        before = str(detail.get("remote_head_before") or "").lower()
        head = str(detail.get("remote_head_after") or "").lower()
        final = str(detail.get("final_sha") or "").lower()
        target = str(step.get("target_head") or "").lower()
        if not _SHA.fullmatch(target) or before != target:
            return Observation(
                "failed", job_id, reason="publication is for a stale target"
            )
        if head == before or final != head:
            head = ""
        number = number or target_number
    if number and _SHA.fullmatch(head):
        return Observation(
            "succeeded",
            job_id,
            {
                "verified": True,
                "outcome": "published",
                "number": int(number),
                "head": head,
            },
        )
    return Observation("failed", job_id, reason="publication is unverified")


def _project(snapshot: Mapping[str, Any]) -> Observation:
    job = snapshot["job"]
    if job is None:
        return Observation("pending")
    if snapshot["step"]["action"] == "review":
        return _review_outcome(snapshot)
    return _published(snapshot)


def _job_snapshot(conn: Any, store: CommentRequestStore, request, step, job):
    attempt = conn.execute(
        "SELECT state, outcome FROM attempts WHERE workspace_id = %s "
        "AND job_id = %s ORDER BY ordinal DESC LIMIT 1",
        (store.workspace_id, job["id"]),
    ).fetchone()
    post = conn.execute(
        "SELECT * FROM review_posts WHERE workspace_id = %s AND job_id = %s",
        (store.workspace_id, job["id"]),
    ).fetchone()
    return {
        "request": request,
        "step": step,
        "job": dict(job),
        "attempt": dict(attempt) if attempt else None,
        "post": dict(post) if post else None,
    }


def _snapshot(conn: Any, store: CommentRequestStore, request_id: str, ordinal: int):
    request, step = store.stage(conn, request_id, ordinal, lock=True)
    if step["job_id"] is None:
        return {"request": request, "step": step, "job": None}
    job = conn.execute(
        "SELECT * FROM jobs WHERE workspace_id = %s AND project_id = %s "
        "AND repo_id = %s AND id = %s",
        (store.workspace_id, request["project_id"], request["repo_id"], step["job_id"]),
    ).fetchone()
    return (
        _job_snapshot(conn, store, request, step, job)
        if job
        else {
            "request": request,
            "step": step,
            "job": None,
        }
    )


def _repair_review_id(conn: Any, store: CommentRequestStore, request, step):
    if step.get("action") != "code" or step.get("condition") != "findings":
        return None
    previous = conn.execute(
        "SELECT action, state, target_number, target_head, result_evidence "
        "FROM comment_request_steps WHERE workspace_id = %s AND request_id = %s "
        "AND ordinal = %s",
        (store.workspace_id, request["id"], int(step["ordinal"]) - 1),
    ).fetchone()
    if previous is None:
        return None
    evidence = previous.get("result_evidence") or {}
    if not (
        previous["action"] == "review"
        and previous["state"] == "succeeded"
        and previous["target_number"] == step.get("target_number")
        and str(previous.get("target_head") or "").lower()
        == str(step.get("target_head") or "").lower()
        and evidence.get("verified") is True
        and evidence.get("outcome") == "findings"
        and evidence.get("review_id")
    ):
        return None
    return str(evidence["review_id"])


def observe(store: CommentRequestStore, request_id: str, ordinal: int) -> Observation:
    """Link one exact lifecycle candidate and persist only verified outcomes."""
    with store.db.transaction() as conn:
        snapshot = _snapshot(conn, store, request_id, ordinal)
        request, step = snapshot["request"], snapshot["step"]
        if step["state"] in _TERMINAL_STAGES:
            evidence = step.get("result_evidence") or {}
            return Observation(
                step["state"], str(step["job_id"]) if step["job_id"] else None, evidence
            )

        if snapshot["job"] is None:
            repo = conn.execute(
                "SELECT full_name FROM github_repos WHERE id = %s",
                (request["repo_id"],),
            ).fetchone()
            target = f"{repo['full_name']}#{step['target_number']}"
            candidates = store.target_jobs(
                conn, str(request["project_id"]), int(request["repo_id"]), target
            )
            active = store.active_target_jobs(
                conn, str(request["project_id"]), int(request["repo_id"]), target
            )
            terminal = store.terminal_target_jobs(
                conn, str(request["project_id"]), int(request["repo_id"]), target
            )
            candidate_ids = {str(job["id"]) for job in candidates}
            candidates += tuple(
                job for job in active + terminal if str(job["id"]) not in candidate_ids
            )
            repair_review_id = _repair_review_id(conn, store, request, step)
            matching = [
                job
                for job in candidates
                if _matches(request, step, job, repair_review_id)
            ]
            conflicting = step["action"] == "code" and any(
                job["state"] in _ACTIVE
                and job.get("mutating") is not False
                and job["kind"] in _CODE
                and job not in matching
                for job in active
            )
            if not matching:
                return Observation(
                    "busy" if conflicting else "pending",
                    reason="different lifecycle instruction is active"
                    if conflicting
                    else None,
                )
            rank = {"succeeded": 0, "pending": 1, "blocked": 2, "failed": 3}
            projected = [
                (_project(_job_snapshot(conn, store, request, step, job)), job)
                for job in matching
            ]
            projected.sort(key=lambda item: rank[item[0].state])
            if conflicting and projected[0][0].state == "failed":
                return Observation(
                    "busy", reason="different lifecycle instruction is active"
                )
            matching = [item[1] for item in projected]
            store.link_job(
                conn,
                request_id,
                ordinal,
                int(request["revision"]),
                str(matching[0]["id"]),
            )
            snapshot = _snapshot(conn, store, request_id, ordinal)

        result = _project(snapshot)
        if result.state in {"succeeded", "failed", "blocked"}:
            evidence = dict(result.evidence)
            if not evidence:
                evidence = {"verified": False, "outcome": result.state}
            store.record_evidence(
                conn,
                request_id,
                ordinal,
                int(snapshot["request"]["revision"]),
                result.state,
                evidence,
                evidence_ref=(
                    f"review:{result.job_id}"
                    if snapshot["step"]["action"] == "review"
                    else f"job:{result.job_id}"
                ),
            )
        return result
