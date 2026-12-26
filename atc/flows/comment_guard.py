"""Live authority, source and target guard for unified comments (spec 074)."""

from __future__ import annotations

import dataclasses
import datetime as dt
import hashlib
from collections.abc import Mapping
from typing import Any

from atc import projectconfig, routing
from atc.db import Rejected
from atc.flows import credential_recovery, human_followup_gate, implementation_hold
from atc.flows import review_context as rc
from atc.flows.outcomes import (
    MAX_HUMAN_REVIEW_ATTEMPTS,
    MAX_ISSUE_COMMENT_ATTEMPTS,
)
from atc.flows.review import Reads
from atc.github import issues, pulls, repo_auth
from atc.github import reads as github_reads
from atc.github.client import GitHubError
from atc.store import counters, incidents, intake
from atc.store.records import Project

TEMPLATES = {
    "code": ("code",),
    "review": ("review",),
    "explain": ("explain",),
    "code_review": ("code", "review"),
    "review_fix_review": ("review", "code"),
}
_HOLD_LABELS = {"blocked-on-question", "needs-human", "human-task"}


@dataclasses.dataclass(frozen=True)
class SourceIdentity:
    surface: str
    id: int
    author: str
    digest: str
    updated_at: dt.datetime | None
    permalink: str
    number: int
    target_kind: str


@dataclasses.dataclass(frozen=True)
class GuardResult:
    source: SourceIdentity
    permitted_actions: tuple[str, ...] = ()
    target_head: str | None = None
    review_target: int | None = None
    reason: str | None = None
    superseded: bool = False


@dataclasses.dataclass(frozen=True)
class _LinkedReviewTarget:
    target: tuple[int, str] | None = None
    reason: str | None = None
    superseded: bool = False


def _refused(
    source: SourceIdentity, reason: str, *, superseded: bool = False
) -> GuardResult:
    return GuardResult(source=source, reason=reason, superseded=superseded)


def _timestamp(value: Any) -> dt.datetime | None:
    try:
        parsed = dt.datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=dt.UTC)


def _source(reads: Reads, source: SourceIdentity) -> Mapping[str, Any]:
    if source.surface == "review_body":
        return pulls.review(
            reads.svc.github, reads.token, reads.repo, source.number, source.id
        )
    getters = {
        "issue_comment": (pulls.issue_comment, "issue_url", "issues"),
        "review_comment": (pulls.review_comment, "pull_request_url", "pulls"),
    }
    try:
        get, url_key, target = getters[source.surface]
    except KeyError:
        raise Rejected("unsupported source surface") from None
    found = get(reads.svc.github, reads.token, reads.repo, source.id)
    if not str(found.get(url_key) or "").endswith(f"/{target}/{source.number}"):
        raise Rejected("source target changed")
    return found


def _source_is_current(source: SourceIdentity, found: Mapping[str, Any]) -> bool:
    user = found.get("user") or {}
    body = str(found.get("body") or "")
    observed = _timestamp(
        found.get("updated_at") or found.get("submitted_at") or found.get("created_at")
    )
    return (
        str(user.get("login") or "").casefold() == source.author.casefold()
        and str(user.get("type") or "").casefold() != "bot"
        and not source.author.casefold().endswith("[bot]")
        and hashlib.sha256(body.encode()).hexdigest() == source.digest
        and (source.updated_at is None or observed == source.updated_at)
    )


def covered(conn: Any, repo_id: int) -> bool:
    """All three App installations cover the repository, so work can run."""
    return all(
        intake.covering_installation(conn, app, repo_id) is not None
        for app in ("atc", "coder", "reviewer")
    )


def _project_policy(reads: Reads, number: int) -> str | None:
    project, repo_id = reads.project, reads.repo_id
    with reads.svc.database().transaction() as conn:
        if not covered(conn, repo_id):
            return "target_ineligible"
        ws, project_id = project.workspace_id, project.id
        if incidents.held(conn, ws, project_id) or _target_record_hold(
            conn, reads, number
        ):
            return "policy_hold"
    return None


def _target_record_hold(conn: Any, reads: Reads, number: int) -> bool:
    project = reads.project
    return bool(
        human_followup_gate.holds(
            conn,
            project.workspace_id,
            project.id,
            f"{reads.repo}#{number}",
        )
        or credential_recovery.pending(
            conn,
            project.workspace_id,
            project.id,
            reads.repo,
            number,
        )
    )


def _parent_hold(reads: Reads, number: int) -> bool:
    with reads.svc.database().transaction() as conn:
        rows = conn.execute(
            "SELECT full_name FROM github_repos WHERE id = ANY(%s)",
            ([*reads.project.repo_ids, reads.project.control_repo_id],),
        ).fetchall()
    names = {str(row["full_name"]).casefold() for row in rows}
    relations = repo_auth.relationship_token(
        reads.svc,
        reads.installation_id,
        [*reads.project.repo_ids, reads.project.control_repo_id],
    )
    parent = github_reads.root_epic(
        reads.svc.github,
        reads.token_for_repo,
        reads.repo,
        number,
        strict=True,
        within=names,
        relations=relations,
    )
    return bool(parent and _HOLD_LABELS.intersection(parent["labels"]))


def _route_enabled(project: Project, action: str) -> bool:
    flow = "implement" if action == "code" else "pr_review"
    try:
        routing.flow_route(projectconfig.for_project(project), flow)
    except Rejected:
        return False
    return True


def _linked_review_target(
    reads: Reads,
    issue: int,
    *,
    expected_head: str | None,
    expected_review_target: int | None,
) -> _LinkedReviewTarget:
    binding_expected = expected_head is not None or expected_review_target is not None
    linked = pulls.native_links(reads.svc.github, reads.token, reads.repo, issue)
    if linked is None:
        return _LinkedReviewTarget(reason="policy_unavailable")
    _node, rows, complete = linked
    same_repo = [
        row
        for row in rows
        if str(row.get("repo") or "").casefold() == reads.repo.casefold()
    ]
    if any(not str(row.get("state") or "").strip() for row in same_repo):
        return _LinkedReviewTarget(reason="policy_unavailable")
    candidates = [int(row["number"]) for row in same_repo if row.get("state") == "OPEN"]
    if not complete:
        return _LinkedReviewTarget(reason="policy_unavailable")
    if len(candidates) != 1:
        return _LinkedReviewTarget(
            reason="target_changed" if binding_expected else None,
            superseded=binding_expected,
        )
    number = candidates[0]
    if expected_review_target is not None and number != expected_review_target:
        return _LinkedReviewTarget(reason="target_changed", superseded=True)
    pull = pulls.pull(reads.svc.github, reads.token, reads.repo, number)
    pull_state = str(pull.get("state") or "").strip()
    if not pull_state:
        return _LinkedReviewTarget(reason="policy_unavailable")
    if pull_state.casefold() != "open":
        return _LinkedReviewTarget(
            reason="target_changed" if binding_expected else None,
            superseded=binding_expected,
        )
    head = rc.commit_oid((pull.get("head") or {}).get("sha")).lower()
    if not head or not str((pull.get("head") or {}).get("ref") or "").strip():
        return _LinkedReviewTarget(reason="policy_unavailable")
    if expected_head and head != expected_head.lower():
        return _LinkedReviewTarget(reason="target_head_changed", superseded=True)
    reviews = pulls.reviews(reads.svc.github, reads.token, reads.repo, number)
    with reads.svc.database().transaction() as conn:
        record_hold = _target_record_hold(conn, reads, number)
    if (
        pulls.labels_of(pull).intersection(rc.HOLD_LABELS)
        or rc.reviewer_review_count(reviews, reads.bots["reviewer"])
        >= projectconfig.limits_of(reads.project.config)["reviewer_rounds"]
        or record_hold
    ):
        return _LinkedReviewTarget(
            reason="policy_refused" if binding_expected else None
        )
    return _LinkedReviewTarget(target=(number, head))


def validate(
    svc: Any,
    project: Project,
    repo_id: int,
    source: SourceIdentity,
    *,
    template: str | None = None,
    expected_head: str | None = None,
    expected_review_target: int | None = None,
    notice_only: bool = False,
) -> GuardResult:
    """Re-read authority; a timeout notice needs no target policy or work grant."""
    if template is not None and template not in TEMPLATES:
        return _refused(source, "unsupported_request")
    if template == "review_fix_review" and source.target_kind != "pr":
        return _refused(source, "unsupported_request")
    try:
        reads = Reads(svc, project, repo_id)
        if reason := _project_policy(reads, source.number):
            return _refused(source, reason)
        if not github_reads.has_write_access(
            svc.github, reads.token, reads.repo, source.author, strict=True
        ):
            return _refused(source, "access_denied")
        try:
            found_source = _source(reads, source)
        except GitHubError as exc:
            if exc.status == 404:
                return _refused(source, "source_unavailable", superseded=True)
            raise
        if not _source_is_current(source, found_source):
            return _refused(source, "source_changed", superseded=True)
        if notice_only:
            # Only the canonical policy-unavailable refusal uses this path.
            # Source identity, write access and project coverage still apply;
            # no work capability is granted when target policy is unreadable.
            return GuardResult(source=source)

        target = issues.issue(svc.github, reads.token, reads.repo, source.number)
        is_pr = "pull_request" in target
        if (source.target_kind == "pr") != is_pr or target.get("state") != "open":
            return _refused(source, "target_changed", superseded=True)
        held = implementation_hold.check(
            svc.github, reads.token_for_repo, reads.repo, source.number
        )
        if held == implementation_hold.UNKNOWN:
            return _refused(source, "policy_unavailable")
        if held:
            # Direct role mentions deliberately remain available on a PR held
            # by `needs-human` (D94). Keep that case distinguishable for the
            # refusal reply without changing the unified request decision or
            # the guard's existing short-circuit read order.
            direct_needs_human_pr = (
                source.target_kind == "pr"
                and held == f"needs-human hold on issue #{source.number}"
            )
            return _refused(
                source,
                (
                    "policy_hold_needs_human_pr"
                    if direct_needs_human_pr
                    else "policy_hold"
                ),
            )
        if not is_pr and _parent_hold(reads, source.number):
            return _refused(source, "policy_hold")

        actions = ["explain"]
        review_target, head = None, None
        if is_pr:
            pull = pulls.pull(svc.github, reads.token, reads.repo, source.number)
            if str(pull.get("state") or "").casefold() != "open":
                return _refused(source, "target_changed", superseded=True)
            head = rc.commit_oid((pull.get("head") or {}).get("sha")).lower()
            if not head or not str((pull.get("head") or {}).get("ref") or "").strip():
                return _refused(source, "policy_unavailable")
            if expected_head and head != expected_head.lower():
                return _refused(source, "target_head_changed", superseded=True)
            head_repo = str(
                ((pull.get("head") or {}).get("repo") or {}).get("full_name") or ""
            )
            if (
                _route_enabled(project, "code")
                and head_repo.casefold() == reads.repo.casefold()
                and not pulls.default_head(pull)
            ):
                with svc.database().transaction() as conn:
                    repair_attempts = counters.get(
                        conn,
                        project.workspace_id,
                        project.id,
                        f"review-human:{reads.repo}#{source.number}",
                    )
                if repair_attempts < MAX_HUMAN_REVIEW_ATTEMPTS:
                    actions.append("code")
            if _route_enabled(project, "review"):
                reviews = pulls.reviews(
                    svc.github, reads.token, reads.repo, source.number
                )
                if (
                    rc.reviewer_review_count(reviews, reads.bots["reviewer"])
                    < projectconfig.limits_of(project.config)["reviewer_rounds"]
                ):
                    actions.append("review")
                    review_target = source.number
        else:
            with svc.database().transaction() as conn:
                attempts = counters.get(
                    conn,
                    project.workspace_id,
                    project.id,
                    f"issuecomment:{reads.repo}#{source.number}",
                )
            if (
                _route_enabled(project, "code")
                and attempts < MAX_ISSUE_COMMENT_ATTEMPTS
            ):
                actions.append("code")
            review_enabled = _route_enabled(project, "review")
            binding_expected = (
                expected_head is not None or expected_review_target is not None
            )
            if review_enabled or binding_expected:
                linked = _linked_review_target(
                    reads,
                    source.number,
                    expected_head=expected_head,
                    expected_review_target=expected_review_target,
                )
                if linked.reason:
                    return _refused(source, linked.reason, superseded=linked.superseded)
                if linked.target is not None and review_enabled:
                    review_target, head = linked.target
                    actions.append("review")

        permitted = tuple(
            action for action in ("code", "review", "explain") if action in actions
        )
        required = (
            ("code",)
            if template == "code_review" and source.target_kind == "issue"
            else TEMPLATES.get(template, ())
        )
        if required and any(action not in permitted for action in required):
            return _refused(source, "policy_refused")
        return GuardResult(
            source=source,
            permitted_actions=permitted,
            target_head=head,
            review_target=review_target,
        )
    except github_reads.HiddenParent:
        return _refused(source, "source_unavailable", superseded=True)
    except GitHubError:
        return _refused(source, "policy_unavailable")
    except (Rejected, TypeError, ValueError):
        return _refused(source, "policy_unavailable")
