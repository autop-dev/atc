"""Attempt caps checked before a job is created — the core's pre-run gates.

Ported from dispatcher.py @48839d0: the `MAX_FIX_ATTEMPTS` gates of ci_fix
(11163), conflict_fix (11330) and epic_finalize (11462), address_review's
attempt cap and retry-progress gate (11700-11790, `review_retry_gate`),
address_issue_comment's cap (12575), pre_review's cap (core ed6add5, #403:
per PR head — a new head starts a fresh sequence, an unchanged head at the
cap hands off with `needs-human` instead of publishing the draft),
implement's timeout cap (13425,
`_implement_timeout_escalation_reason` 7722) and its unchanged-terminal cap
(core 1d78186, #518: `implement`'s `:unchanged` check), and the reviewer-bot round's
PR-review terminal hold (core c6248f2, #430). The counters are charged when a
runner claims the job (`outcomes.on_claim`, the core's "bump before the run")
and reset by the terminal report on progress.

A gate that stops a job still records it, in its terminal state, with the
core's note ("max CI-fix attempts — needs a human") and the plane actions of
the hand-off — the core's `jobs.start` + `jobs.finish` pair. The decision, the
job row and its actions commit in one transaction.
"""

from __future__ import annotations

import dataclasses
from typing import Any

from atc import projectconfig
from atc.flows import (
    arbitration,
    ci_rerun,
    implement_quota,
    pre_review_cap,
    provider_auth,
    review_retry,
    rubric,
    suppression,
    timeout_handoff,
)
from atc.flows import review_context as rc
from atc.flows.outcomes import (
    MAX_ISSUE_COMMENT_ATTEMPTS,
    Job,
    Plan,
    epic_key,
    last_failure,
    mark_consumed,
    review_key,
)
from atc.flows.outcomes_implement import IMPLEMENT_RECOVERY_MAX_SKIPS
from atc.store import counters
from atc.store.records import JobRecord

IMPLEMENT_TIMEOUT_MAX_ATTEMPTS = 2


@dataclasses.dataclass
class Stop:
    state: str
    note: str


def _with_last_failure(
    conn: Any, workspace_id: str, project_id: str, key: str, reason: str
) -> str:
    last, preserved = last_failure(conn, workspace_id, project_id, key)
    if last:
        reason += f"\n\nThe last attempt ended with:\n\n> {last}"
    if preserved:
        reason += f"\n\nUnpublished work from that attempt was pushed to `{preserved}`."
    return reason


def _job(record: JobRecord, workspace_id: str, repo: str, config: dict) -> Job:
    return Job(
        id=record.id,
        workspace_id=workspace_id,
        project_id=record.project_id,
        kind=record.kind,
        repo_id=record.repo_id,
        repo=repo,
        packet=dict(record.packet),
        config=config,
    )


def check(
    conn: Any, record: JobRecord, workspace_id: str, repo: str, config: dict
) -> tuple[Stop | None, Plan]:
    """(stop, plan): `stop` is None when the job may be created; the plan
    holds the hand-off actions of a stop (flushed by the caller once the job
    row exists)."""
    job = _job(record, workspace_id, repo, config)
    plan = Plan(job, "gate")
    limits = projectconfig.limits_of(config)
    ws, pid = workspace_id, record.project_id
    kind = record.kind
    if provider_auth.held(conn, ws, pid, record.idempotency_key):
        # Spec 029 FR-018: the cap's hand-off holds the work until a person
        # removes `needs-human`, even before the label lands.
        return Stop("skipped", provider_auth.HOLD_NOTE), plan
    if kind == "ci_fix":
        head = str(record.packet.get("head_sha") or "")
        if ci_rerun.hold(conn, ws, pid, record.repo_id, job.number, head):
            # A rerun of this head is due: no agent until it has run (FR-019);
            # one already under way replays this failure once it ends.
            return Stop("skipped", ci_rerun.PENDING_NOTE), plan
        if (
            counters.get(conn, ws, pid, f"cifix:{repo}#{job.number}")
            >= limits["fix_attempts"]
        ):
            reason = _with_last_failure(
                conn,
                ws,
                pid,
                f"cifix:{repo}#{job.number}",
                f"CI-fix retry cap: Autop reached {limits['fix_attempts']} attempts "
                "without a green result. Automation has stopped; inspect the "
                "failing checks, resolve the underlying failure, and request a new "
                "run when the PR is ready.",
            )
            plan.escalate(
                "pr",
                "ci-fix-retry-cap",
                reason,
                designated_reviewer=True,
            )
            plan.status("ci_fix", "failure", "needs a human")
            return Stop("needs_human", "max CI-fix attempts — needs a human"), plan
    elif kind == "conflict_fix":
        key = f"conflictfix:{repo}#{job.number}"
        if counters.get(conn, ws, pid, key) >= limits["fix_attempts"]:
            reason = _with_last_failure(
                conn,
                ws,
                pid,
                key,
                f"Conflict-fix retry cap: Autop reached {limits['fix_attempts']} "
                "conflict-resolution attempts. Automation has stopped to avoid "
                "guessing at the merge; resolve the conflict manually and request a "
                "new run if further automation is needed.",
            )
            plan.escalate(
                "pr",
                "conflict-fix-retry-cap",
                reason,
                designated_reviewer=True,
            )
            return Stop("needs_human", "max conflict-fix attempts"), plan
    elif kind == "epic_finalize":
        if counters.get(conn, ws, pid, epic_key(job)) >= limits["fix_attempts"]:
            reason = (
                "Epic-finalize retry cap: Autop reached "
                f"{limits['fix_attempts']} attempts "
                "without a green finalizing PR. Automation has stopped; inspect the "
                "integration branch and its gates, then trigger a new finalize "
                "attempt once the problem is resolved."
            )
            reason = _with_last_failure(conn, ws, pid, epic_key(job), reason)
            plan.escalate("issue", "epic-finalize-retry-cap", reason)
            return Stop("needs_human", "max epic-finalize attempts"), plan
    elif kind == "address_review":
        return _address_review(conn, job, plan)
    elif kind == "address_issue_comment":
        key = f"issuecomment:{repo}#{job.number}"
        if counters.get(conn, ws, pid, key) >= MAX_ISSUE_COMMENT_ATTEMPTS:
            plan.escalate(
                "issue",
                "issue-comment-retry-cap",
                "Issue-comment retry cap: Autop reached "
                f"{MAX_ISSUE_COMMENT_ATTEMPTS} comment-response rounds without "
                "resolution. Automation has stopped; review the thread, make the "
                "needed decision, then remove the label and trigger a fresh run if "
                "appropriate.",
            )
            return Stop("needs_human", "max issue-comment rounds — needs a human"), plan
    elif kind == "pre_review":
        return _pre_review(conn, job, plan, limits)
    elif kind == arbitration.KIND:
        return arbitration.gate(conn, job, plan, record.idempotency_key)
    elif kind == "implement":
        if implement_quota.held(conn, job):
            return Stop("skipped", implement_quota.NOTE), plan
        if not record.packet.get("direct") and counters.get(
            conn, ws, pid, suppression.unchanged_key(repo, job.number)
        ) >= (IMPLEMENT_RECOVERY_MAX_SKIPS):
            # 1d78186 (#518): the backstop when the fingerprint gate cannot
            # hold a pick (no record, unreadable evidence). The core ended the
            # job locally before the agent, with no new escalation; only the
            # direct P0 webhook is exempt, as there.
            return Stop("needs_human", suppression.UNCHANGED_CAP_NOTE), plan
        attempt = int(record.packet.get("timeout_attempt") or 1) - 1
        if attempt >= IMPLEMENT_TIMEOUT_MAX_ATTEMPTS:
            durations = ", ".join(
                f"{int(d)}s" for d in record.packet.get("timeout_durations") or []
            )
            reason = (
                f"Autop stopped issue #{job.number} in {repo} after {attempt} "
                f"consecutive wall-clock timeouts ({durations})."
            )
            phase = str(record.packet.get("timeout_last_gate") or "")
            if phase:
                reason += f" Last observed phase: {phase}."
            plan.escalate("issue", "implement-timeout-cap", reason)
            return Stop("needs_human", "implement timeout cap — needs a human"), plan
    return None, plan


PRE_REVIEW_HEAD_CAP_NOTE = "pre-review attempts exhausted on unchanged head"


def pre_review_key(job: Job) -> str:
    return pre_review_state_key(job.repo, job.number)


def pre_review_state_key(repo: str, number: int) -> str:
    return f"pre_review:{repo}#{number}"


def pre_review_rounds_key(repo: str, number: int) -> str:
    """C50: completed review-and-repair rounds on one PR, across heads."""
    return f"pre_review_rounds:{repo}#{number}"


def record_pre_review_blockers(conn: Any, job: Job, head: str, body: Any) -> None:
    """Keep one counted round's bounded findings with its reviewed head."""
    if not isinstance(body, str):
        return
    blockers = rubric.blocking_only(body)
    head = rc.commit_oid(head).lower()
    if not blockers or not head:
        return
    counters.set_evidence(
        conn,
        job.workspace_id,
        job.project_id,
        pre_review_rounds_key(job.repo, job.number),
        {"blockers": pre_review_cap.clip(blockers), "head": head},
    )


def pre_review_prior_blockers(
    conn: Any, workspace_id: str, project_id: str, repo: str, number: int
) -> tuple[str, str]:
    """Return a complete stored round record, or no prior findings."""
    evidence = counters.evidence(
        conn, workspace_id, project_id, pre_review_rounds_key(repo, number)
    )
    blockers, head = evidence.get("blockers"), evidence.get("head")
    if not isinstance(blockers, str) or not blockers:
        return "", ""
    if not isinstance(head, str) or not head:
        return "", ""
    return blockers, head


def reset_pre_review(
    conn: Any, workspace_id: str, project_id: str, repo: str, number: int
) -> None:
    """A person vouching for the draft (or an approval) starts both bounded
    sequences afresh: the per-head attempts and the per-PR rounds."""
    counters.reset(conn, workspace_id, project_id, pre_review_state_key(repo, number))
    counters.reset(conn, workspace_id, project_id, pre_review_rounds_key(repo, number))


PRE_REVIEW_APPROVED_HEAD_NOTE = "pre-review already approved this head"


def record_pre_review_approval(conn: Any, job: Job, head: str) -> None:
    """After `reset_pre_review` on an approval: remember the approved head so
    a later pre-review built for the same head is skipped at creation
    instead of re-reviewing a PR that is already ready (atc#123). A new head,
    a person's `needs-human` removal or a later approval clears or replaces
    the mark (every one resets the row)."""
    head = rc.commit_oid(head).lower()
    if head:
        key = pre_review_key(job)
        counters.set_evidence(
            conn, job.workspace_id, job.project_id, key, {"approved": head}
        )


def pre_review_approved_head(
    conn: Any, workspace_id: str, project_id: str, repo: str, number: int
) -> str:
    key = pre_review_state_key(repo, number)
    return str(
        counters.evidence(conn, workspace_id, project_id, key).get("approved") or ""
    )


def record_pre_review_readied(conn: Any, job: Job, head: str) -> None:
    """After `reset_pre_review` at the round cap's hand-off (spec 040): mark
    the head handed to review so a stale stranded-draft pick or a webhook
    build of the same head is skipped instead of commenting again. A new
    head's claim (`record_pre_review_head`), a person's `needs-human`
    removal or a later approval rewrites or deletes the row, so the mark
    never outlives its head."""
    head = rc.commit_oid(head).lower()
    if head:
        key = pre_review_key(job)
        counters.set_evidence(
            conn, job.workspace_id, job.project_id, key, {"readied": head}
        )


def pre_review_readied_head(
    conn: Any, workspace_id: str, project_id: str, repo: str, number: int
) -> str:
    key = pre_review_state_key(repo, number)
    return str(
        counters.evidence(conn, workspace_id, project_id, key).get("readied") or ""
    )


def record_pre_review_decline(conn: Any, job: Job, head: str) -> None:
    """A repair that declined every blocker without a push leaves this head
    unchanged: mark it so the next pre-review of the same head carries the
    decline to the reviewer (`review_context.pre_review_decline_block`). The
    claim's `record_pre_review_head` rewrites the evidence, and a moved head
    resets the row, so the mark never outlives its head or its next build."""
    head = rc.commit_oid(head).lower()
    if not head:
        return
    ws, pid = job.workspace_id, job.project_id
    key = pre_review_key(job)
    evidence = counters.evidence(conn, ws, pid, key)
    counters.set_evidence(conn, ws, pid, key, {**evidence, "declined": head})


def pre_review_declined_head(
    conn: Any, workspace_id: str, project_id: str, repo: str, number: int
) -> str:
    key = pre_review_state_key(repo, number)
    return str(
        counters.evidence(conn, workspace_id, project_id, key).get("declined") or ""
    )


def _pre_review(
    conn: Any, job: Job, plan: Plan, limits: dict[str, int] | None = None
) -> tuple[Stop | None, Plan]:
    """ed6add5 (#403): the cap is per observed PR head. A new commit can make
    earlier repairs obsolete, so a head that moved since the sequence's
    recorded one releases the cap; an unchanged draft must not buy another
    identical reviewer + repair run, so it hands off to a human and stays a
    draft (`needs-human` is the one exception to "never trap a draft"). A
    head that cannot be read is not evidence of movement. The builder read
    `head_sha` live; the sequence's head is in the counter's evidence
    (`record_pre_review_head`, at claim).

    The per-PR round cap (C50, narrowed by spec 040) is not a human hold:
    it hands the draft to review (`pre_review_cap.plan_handoff`: comment,
    ready, card, reviewers), resets both counters and marks the head
    readied, and the job ends `skipped`. The cap approves nothing (C15)."""
    if limits is None:
        limits = projectconfig.limits_of(job.config)
    ws, pid = job.workspace_id, job.project_id
    if implement_quota.held(conn, job):
        # 2026-10-19: the last review or repair of this PR was refused for
        # provider capacity; wait out the cooldown before spending a claim.
        return Stop("skipped", implement_quota.NOTE), plan
    # eef7e7b (#482): a verified timeout-draft hand-off outranks the cap's
    # publication escape hatch. The builder read it live; a record that
    # landed after that read (or an unreadable one) holds as well.
    handoffs = timeout_handoff.load(conn, ws, pid)
    if timeout_handoff.for_pr(handoffs, job.repo, job.number) is not None:
        seen = job.packet.get("timeout_handoff")
        if seen == "unknown":
            return Stop("skipped", timeout_handoff.UNKNOWN_NOTE), plan
        if seen != "released":
            return Stop("skipped", timeout_handoff.HELD_NOTE), plan
    head = str((job.packet.get("pr") or {}).get("head_sha") or "").lower()
    if head and pre_review_approved_head(conn, ws, pid, job.repo, job.number) == head:
        # atc#123: the sweep's stranded-draft pick reads a snapshot taken
        # before this head's approval settled. The approver's key release
        # and this record commit together, so a pick that got past the
        # idempotency key always sees the approval here.
        return Stop("skipped", PRE_REVIEW_APPROVED_HEAD_NOTE), plan
    if head and pre_review_readied_head(conn, ws, pid, job.repo, job.number) == head:
        # Spec 040: the round cap already handed this head to review; a pick
        # that read the draft flag before the promotion settled (or after a
        # skipped `ready`) must not comment or request again.
        return Stop("skipped", pre_review_cap.ALREADY_HANDED_NOTE), plan
    if head and arbitration.live_for_head(conn, ws, pid, job.repo_id, job.number, head):
        # Spec 045 FR-006: the ruling decides this head's dispute; a review
        # built meanwhile would judge the decline without it.
        return Stop("skipped", arbitration.PRE_REVIEW_PENDING_NOTE), plan
    rounds = counters.get(conn, ws, pid, pre_review_rounds_key(job.repo, job.number))
    if rounds >= limits["pre_review_rounds"]:
        # C50 (narrowed, spec 040): every round moved the head, so the
        # per-head cap never held; the configured number of productive rounds
        # is a judgment call for a human reviewer, so the draft goes to review
        # with its findings.
        # Without a head the readied mark could not stop a second hand-off:
        # plan nothing and let the next sweep read it again (ed6add5).
        if not head:
            return Stop("skipped", pre_review_cap.UNREADABLE_HEAD_NOTE), plan
        blockers, _ = pre_review_prior_blockers(conn, ws, pid, job.repo, job.number)
        pre_review_cap.plan_handoff(plan, job, rounds, blockers=blockers)
        reset_pre_review(conn, ws, pid, job.repo, job.number)
        record_pre_review_readied(conn, job, head)
        return Stop("skipped", pre_review_cap.HANDOFF_NOTE), plan
    key = pre_review_key(job)
    if counters.get(conn, ws, pid, key) < limits["pre_review_attempts"]:
        return None, plan
    previous = str(counters.evidence(conn, ws, pid, key).get("head") or "")
    if head and previous and head != previous:
        counters.reset(conn, ws, pid, key)
        return None, plan
    last, _ = last_failure(conn, ws, pid, key)
    message = (
        f"Autop stopped pre-reviewing after {limits['pre_review_attempts']} failed "
        "attempts without a reviewer verdict. Fix the underlying failure, then "
        "remove the needs-human label to retry pre-review."
        if last
        else f"Autop stopped pre-reviewing after {limits['pre_review_attempts']} "
        "attempts without a new PR head. Push a new commit, then remove the "
        "needs-human label to resume."
    )
    reason = _with_last_failure(
        conn,
        ws,
        pid,
        key,
        message,
    )
    plan.escalate(
        "pr",
        "pre-review-head-attempt-cap",
        reason,
        designated_reviewer=True,
    )
    return Stop("needs_human", PRE_REVIEW_HEAD_CAP_NOTE), plan


def record_pre_review_head(conn: Any, job: Job, *, before_charge: bool) -> None:
    """The claim's half of the per-head sequence (ed6add5): before the charge,
    a head that moved since the recorded one resets the counter (a fresh
    bounded sequence); after it, the claimed head becomes the sequence's.
    A reset of the counter row (a verdict, a no-output round) also clears it."""
    ws, pid = job.workspace_id, job.project_id
    key = pre_review_key(job)
    head = rc.commit_oid((job.packet.get("pr") or {}).get("head_sha")).lower()
    if not head:
        return
    if before_charge:
        previous = str(counters.evidence(conn, ws, pid, key).get("head") or "")
        if previous and previous != head:
            counters.reset(conn, ws, pid, key)
    else:
        counters.set_evidence(conn, ws, pid, key, {"head": head})


def _address_review(conn: Any, job: Job, plan: Plan) -> tuple[Stop | None, Plan]:
    """Automated reviews share the terminal hold; Reviewer-App rounds also
    use the retry-progress gate. A trusted mention bypasses the attempt cap."""
    source = job.packet.get("source")
    if source in ("bot", "external"):
        head = str(job.packet.get("head_sha") or "")
        if _review_terminal_holds(conn, job, head):
            return Stop("skipped", "needs-human on unchanged review head"), plan
    if source == "bot":
        status, record = review_retry.gate(conn, job, head, [])
        if status == "terminal":
            return Stop("needs_human", "unchanged review failure — needs a human"), plan
        if status == "backoff":
            return Stop("skipped", "review retry backing off"), plan
    key, cap = review_key(job)
    attempts = counters.get(conn, job.workspace_id, job.project_id, key)
    if source != "mention" and attempts >= cap:
        record = review_retry.last(conn, job)
        reason = str(record.get("failure_reason") or "") or "retry attempt cap reached"
        plan.escalate(
            "pr",
            "review-response-retry-cap",
            f"Autop stopped retrying this review after {attempts} attempts without "
            f"observable progress. Last failure: {reason}",
            designated_reviewer=True,
        )
        plan.status("address_review", "failure", "needs a human")
        return Stop("needs_human", "max review rounds — needs a human"), plan
    return None, plan


def _review_terminal_holds(conn: Any, job: Job, head: str) -> bool:
    """The head-scoped PR-review terminal tuple at the job gate (core
    c6248f2, #430, #336): every path that builds an automated-reviewer round
    passes here. The builder read `head` live; an empty one cannot prove a new
    head, so it holds. A held round consumes its review, as the core's
    `claim_reviewer_feedback`, so a replay never runs it; a moved head re-arms
    the tuple in this transaction."""
    ws, pid = job.workspace_id, job.project_id
    key = f"prreview-terminal:{job.repo}#{job.number}"
    terminal = counters.evidence(conn, ws, pid, key)
    if not terminal:
        return False
    if head and head != terminal.get("head"):
        counters.reset(conn, ws, pid, key)
        return False
    if job.packet.get("review_id"):
        mark_consumed(conn, job, int(job.packet["review_id"]))
    return True
