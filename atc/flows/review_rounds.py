"""Bounded exceptions to the automatic Reviewer round cap (atc#9).

The cap normally stops before building another ``pr_review`` job.  Two
receiver-proven transitions get one real review past it:

* the Coder pushed once in answer to the last allowed request-changes review;
* the merge pass asked GitHub to cleanly merge the base into an approved head.

The first exception is available only at exactly the configured cap. Its
blocking verdict hands off at settlement and cannot trigger another repair.
The second is tied to the merge pass's workspace-scoped record and to the
resulting commit's exact two parents, so a
conflict-fix push or an unrelated Coder commit cannot inherit the approval.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from contextlib import contextmanager
from typing import Any

from atc.flows import review_context as rc
from atc.github import pulls
from atc.github.client import GitHubError
from atc.store import counters

LAST_FIX = "last-review-fix"
CLEAN_BASE_MERGE = "clean-base-merge"
VERIFICATION_HOLD = "review rounds exhausted — needs a human"


def is_verification_feedback(
    conn, workspace_id: str, project_id: str, repo_id: int, number: int, body: str
) -> bool:
    """Fence trusted Reviewer feedback even before its post has settled.

    The plane's job marker binds the feedback to the durable verification
    boundary. A later forced review has its own job and remains independent.
    """
    if "<!-- autop-verdict job=" not in body:
        return False
    return (
        conn.execute(
            "SELECT 1 FROM jobs WHERE workspace_id = %s AND project_id = %s "
            "AND repo_id = %s AND packet->'pr'->>'number' = %s AND kind = 'pr_review' "
            "AND packet->>'review_round_exception' = %s "
            "AND substring(%s from "
            "'<!-- autop-verdict job=([0-9a-f-]{36}) -->[[:space:]]*$') = id::text "
            "LIMIT 1",
            (workspace_id, project_id, repo_id, str(number), LAST_FIX, body),
        ).fetchone()
        is not None
    )


def hand_off_verification(conn, plan, job) -> bool:
    """Settle a blocking final verification using the plane's saved verdict."""
    if job.packet.get("review_round_exception") != LAST_FIX:
        return False
    posted = conn.execute(
        "SELECT verdict, detail FROM review_posts "
        "WHERE workspace_id = %s AND job_id = %s AND state = 'posted'",
        (job.workspace_id, job.id),
    ).fetchone()
    if posted is None or posted["verdict"] != "REQUEST_CHANGES":
        return False
    detail = posted["detail"] or {}
    if detail.get("superseded") or detail.get("waits_on"):
        return False
    sha = job.packet["pr"]["head_sha"]
    continuity = job.packet.get("continuity") or {}
    counters.set_evidence(
        conn,
        job.workspace_id,
        job.project_id,
        f"prreview-terminal:{job.repo}#{job.number}",
        {
            "head": sha,
            "base_ref": continuity.get("base_ref"),
            "merge_base": continuity.get("merge_base"),
        },
    )
    plan.escalate(
        "pr",
        "pr-review-round-cap",
        "PR-review round policy: the bounded verification still requests changes. "
        "Automation will not start another repair; inspect the existing review "
        "thread and request a deliberate re-review when a human has resolved "
        "the loop.",
        designated_reviewer=True,
    )
    plan.status("pr_review", "failure", VERIFICATION_HOLD, sha=sha)
    return True


def base_update_key(repo: str, number: int) -> str:
    return f"review-base-update:{repo}#{int(number)}"


def record_base_update(
    database,
    workspace_id: str,
    project_id: str,
    repo: str,
    number: int,
    *,
    before: str,
    base_ref: str,
    base_sha: str,
) -> None:
    """Remember one update-branch request accepted by GitHub.

    GitHub answers the request before it publishes the resulting synchronize
    event.  The record is written immediately after that answer and is useful
    only with the exact parent proof checked by :func:`cap_exception`.
    """
    with pending_base_update(
        database,
        workspace_id,
        project_id,
        repo,
        number,
        before=before,
        base_ref=base_ref,
        base_sha=base_sha,
    ):
        pass


def _lock_base_update(conn, workspace_id: str, project_id: str, repo: str, number: int):
    key = f"{workspace_id}:{project_id}:{base_update_key(repo, number)}"
    conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", (key,))


@contextmanager
def pending_base_update(
    database,
    workspace_id: str,
    project_id: str,
    repo: str,
    number: int,
    *,
    before: str,
    base_ref: str,
    base_sha: str,
):
    """Fence one accepted update request until its provenance is durable.

    A synchronize webhook may arrive before GitHub answers ``update-branch``.
    Its cap check takes the same transaction lock and therefore waits until
    the accepted request and its evidence have committed.
    """
    before = rc.commit_oid(before).lower()
    base_sha = rc.commit_oid(base_sha).lower()
    if not before or not base_ref or not base_sha:
        yield
        return
    with database.transaction() as conn:
        _lock_base_update(conn, workspace_id, project_id, repo, number)
        yield
        counters.set_evidence(
            conn,
            workspace_id,
            project_id,
            base_update_key(repo, number),
            {"before": before, "base_ref": base_ref, "base_sha": base_sha},
        )


def _latest_review(
    reviews: Iterable[Mapping[str, Any]], reviewer_bot: str
) -> tuple[str, str] | None:
    """The newest trusted verdict as ``(state, reviewed commit)``.

    REST review order is chronological.  ``commit_id`` is GitHub-owned; the
    receiver-owned continuity marker is a fallback for older fixtures and
    imported review shapes.
    """
    wanted = rc.login_key(reviewer_bot)
    latest = None
    for review in reviews:
        if not isinstance(review, Mapping):
            continue
        user = review.get("user") or {}
        if (
            not isinstance(user, Mapping)
            or rc.login_key(str(user.get("login") or "")) != wanted
        ):
            continue
        state = str(review.get("state") or "").upper()
        if state not in rc.REVIEW_VERDICT_STATES:
            continue
        body = review.get("body")
        commit = rc.commit_oid(str(review.get("commit_id") or "")).lower()
        if not commit and isinstance(body, str):
            commit = rc.reviewed_commit_from_body(body).lower()
        latest = (state, commit)
    return latest


def _base_update(database, workspace_id: str, project_id: str, repo: str, number: int):
    with database.transaction() as conn:
        _lock_base_update(conn, workspace_id, project_id, repo, number)
        return counters.evidence(
            conn, workspace_id, project_id, base_update_key(repo, number)
        )


def cap_exception(
    *,
    database,
    github,
    token: str,
    workspace_id: str,
    project_id: str,
    repo: str,
    number: int,
    reviews: Iterable[Mapping[str, Any]],
    reviewer_bot: str,
    count: int,
    cap: int,
    previous_head: str,
    expected_head: str,
    current_head: str,
    pull: Mapping[str, Any],
) -> str | None:
    """Return the one bounded cap exception proven for this synchronization."""
    previous = rc.commit_oid(previous_head).lower()
    expected = rc.commit_oid(expected_head).lower()
    current = rc.commit_oid(current_head).lower()
    if not previous or not expected or current != expected or previous == current:
        return None
    latest = _latest_review(reviews, reviewer_bot)
    if latest is None or latest[1] != previous:
        return None
    state, _reviewed = latest
    if state == "CHANGES_REQUESTED" and count == cap:
        return LAST_FIX
    if state != "APPROVED":
        return None

    base = pull.get("base") or {}
    if not isinstance(base, Mapping):
        return None
    base_ref = str(base.get("ref") or "")
    evidence = _base_update(database, workspace_id, project_id, repo, number)
    recorded_base = rc.commit_oid(str(evidence.get("base_sha") or "")).lower()
    if (
        evidence.get("before") != previous
        or evidence.get("base_ref") != base_ref
        or not recorded_base
    ):
        return None
    try:
        commit = pulls.commit(github, token, repo, current)
    except GitHubError:
        return None
    parents = commit.get("parents") if isinstance(commit, Mapping) else None
    if not isinstance(parents, list):
        return None
    parent_shas = [
        rc.commit_oid(str(parent.get("sha") or "")).lower()
        for parent in parents
        if isinstance(parent, Mapping)
    ]
    if parent_shas != [previous, recorded_base]:
        return None
    return CLEAN_BASE_MERGE
