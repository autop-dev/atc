"""The plane half of `implement` after the run.

Ported from dispatcher.py @48839d0 `implement` (13329) from the publication
inspection to the end, `_finish_implement_run` (6478), the plane parts of
`_publish_implement_timeout` (6666) and `_post_implement_timeout_artifact`
(7842), the orphan hand-off (`file_orphan_implement_human_task` 4442,
`_record_orphan_implement_dependency` 4569), the reuse caps
(`_hand_off_stuck_implement_worktree` 2508, `_record_implement_recovery_decline`),
the worktree-setup cap (`_finish_implement_worktree_setup_failure`, core
26704e1, #396), the unchanged-terminal charge and suppression record
(`suppression.on_terminal`; core ca2c722 #509, 1d78186 #518), the
`publication_check_failed` hand-off (5e418e2 #417, b4c1b5d #421; also
`phase_stall`, a7a5bd3 #502), the
`publication_check_auth_failed` hold (fb0ed26 #439: card blocked, worktree
kept, no per-issue hand-off — the org incident is recorded by
`outcomes.settle` via `credentials`) and the `spec-ref-unresolvable`
escalation; `credential_invalid` never reaches here (`credentials`). The
runner reports what it did (D33, D39); this module decides the job state and
plans the plane actions:

* PR published: `Autop / implement` success "PR opened"; the `autop` label;
  the native issue link (control spec 007: critical, so a failed link skips
  the rest of the group); then ready + obligatory reviewers + card
  In Progress → Ready for Review.
  Protocol-9 local pre-review requires approval of the reported head. Legacy
  packets still enqueue the draft review, which can only publish an approved head.
  Each of those carries the worked issue (`hold_issue`): the outbox re-reads
  its live holds before acting (`implement_holds`, spec 005 US2) — never
  this reducer.
* Question / human-hold pause (`paused-on-question`): card In Progress →
  Blocked and job `needs_human` — a blocked hand-off with no publication
  action, even when the report names a PR (spec 005 US2, a deliberate
  correction of the core's `succeeded`; the label, the question and the
  blocker are the agent's). A held report is never read as a failed
  pre-review.
* Timeout / publication / worktree failures: the `implement-publication-recovery`
  escalation with the core's reason and preservation line, card → Blocked,
  job `needs_human`; a published timeout draft instead gets the runner's
  hand-off comment, the `implement-timeout-published` escalation and a
  hand-off record (`timeout_handoff`, core eef7e7b #482) that keeps the draft
  out of pre-review and lets the sweep retry its Blocked move. Every
  timeout also leaves the `implement-timeout-v1` artifact on the issue.
* Exact-SHA credential recovery (`packet.recover`, core 5885ecf, D78): the
  published draft settles as above; anything else is one
  `implement-worktree-recovery` hand-off, never a re-dispatch.
* Orphan residue (closed PR / foreign branch): one human task per project,
  a native blocked-by dependency, the dependency comment, card → Blocked.

Divergence (D44): the core turned a failed label/ready write into a
`publication_failed` job; here those writes are plane actions after the
report, so the job stays `succeeded` and the failed action is visible on the
job (the board sweep's Ready-for-Review backstop repairs a missed move, as in
the core).
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any

from atc import projectconfig, redact, routing
from atc.db import Rejected
from atc.flows import (
    credential_recovery,
    credentials,
    implement_holds,
    implement_quota,
    implementation_hold,
    suppression,
    timeout_handoff,
)
from atc.flows.outcomes import MARKER, Job, Plan, finish_run
from atc.store import counters

IMPLEMENT_TIMEOUT_MAX_ATTEMPTS = 2
IMPLEMENT_RECOVERY_MAX_SKIPS = 3
IMPLEMENT_UNAVAILABLE_MAX_SKIPS = 12
PRESERVE_SUBTYPES = frozenset(
    {
        "publication_failed",
        "publication_auth_failed",
        # 5e418e2 (#417): the runner could not read the remote (after bounded
        # retry) or pushed without exact proof (b4c1b5d, #421) — unproven,
        # not unpublished; the same hand-off, with its own preservation line.
        "publication_check_failed",
        "unpublished_work",
        "worktree_missing",
        "timeout",
        "gate_timeout",
        # a7a5bd3 (#502): the runner killed a silent shell phase and preserved
        # the work; the headline names the command and its last output. Not a
        # wall-clock timeout: no timeout artifact and no timeout-cap charge.
        "phase_stall",
    }
)
# D94 item 1: every run subtype this tail (or `outcomes.settle` before it)
# decides on its own. An unpublished ending with any other subtype — the
# agent's generic `error_during_execution`, `error_max_turns`,
# `spawn_failed`, `agent_start_failed`, `invocation_fault`, `input_limit`,
# `completion_missing`, `unknown`, or none — falls through to plain
# `finish_run` and leaves the card pickable; those are "unclassified".
CLASSIFIED_SUBTYPES = PRESERVE_SUBTYPES | {
    "publication_check_auth_failed",  # fb0ed26: the org incident's hold
    "paused-on-question",
    "completed_no_pr",
    "spec_unresolvable",
    "cancelled",
    # Settled by `credentials.settle_invalid` before this tail; listed so a
    # future path that lets it through never charges a credential outage.
    "credential_invalid",
    "implementation_blocked",
    "pre_review_failed",
    # Settled by `provider_auth.settle` before this tail (spec 029 US4).
    "provider_auth_fault",
}
HELD_SUBTYPES = frozenset({"implementation_blocked", "paused-on-question"})
UNCLASSIFIED_MAX_FAILURES = 3
UNCLASSIFIED_POLICY = "implement-unclassified-failure-cap"


def spec_refusal_reason(packet: Mapping[str, Any], run: Mapping[str, Any]) -> str:
    """Keep the plane's validation cause, or the runner's staging refusal."""
    for value in (packet.get("spec_error"), run.get("result"), run.get("headline")):
        if isinstance(value, str) and value.strip():
            return redact.redact_text(value.strip(), max_len=1000)
    return (
        "The issue or spec context could not be read or validated; "
        "no detailed cause was reported."
    )


def _key(job: Job) -> str:
    return f"impl:{job.repo}#{job.number}"


def settle(
    conn: Any, plan: Plan, job: Job, outcome: str, detail: dict[str, Any]
) -> tuple[str, str | None]:
    state, note = _settle(conn, plan, job, outcome, detail)
    # The core charged and recorded an unchanged terminal inside
    # `_finish_implement_run`, before `_finish_run` (ca2c722, 1d78186).
    run = detail.get("run") if isinstance(detail.get("run"), Mapping) else {}
    suppression.on_terminal(conn, job, state, note, run, detail)
    if (
        state == "failed"
        and not detail.get("pr")
        and implement_quota.record(conn, job, run)
    ):
        counters.reset(
            conn, job.workspace_id, job.project_id, f"{_key(job)}:unclassified"
        )
        return state, note
    return _unclassified(conn, plan, job, detail, run, state, note)


def _settle(
    conn: Any, plan: Plan, job: Job, outcome: str, detail: dict[str, Any]
) -> tuple[str, str | None]:
    issue = job.number
    run = detail.get("run") if isinstance(detail.get("run"), Mapping) else {}
    approval = detail.get("pre_review")
    approval = approval if isinstance(approval, Mapping) else {}
    held = run.get("subtype") in HELD_SUBTYPES
    if run.get("subtype") == "pre_review_failed" or (
        not held
        and job.packet.get("pre_review")
        and detail.get("pr")
        and (
            approval.get("verdict") != "APPROVE"
            or not approval.get("head_sha")
            or approval.get("head_sha") != detail.get("head_sha")
        )
    ):
        why = (
            "Pre-review must approve the final commit before a PR is published. "
            + str(run.get("result") or "Approval evidence is missing.")
        )
        plan.escalate("issue", "implement-pre-review-failed", why)
        plan.add(
            "card", "card-blocked", issue, to="Blocked", **{"from": ["In Progress"]}
        )
        return "needs_human", "pre-review did not approve publication"
    if isinstance(job.packet.get("recover"), Mapping):
        return _recovery(plan, job, outcome, detail, run)
    if not run:
        return _refusal(conn, plan, job, detail)
    subtype = str(run.get("subtype") or "")
    if subtype not in {"timeout", "gate_timeout"}:
        # eef7e7b: a completed non-timeout run ends the timeout sequence and
        # its draft hand-off record (`_clear_implement_timeout_sequence`).
        timeout_handoff.clear(conn, job)
    if subtype != "spec_unresolvable":
        # An agent outcome means the worktree was handed out: the setup
        # failure sequence ends here (the core resets right after `_worktree`).
        _reset_worktree_missing(conn, job)
    branch = str(detail.get("branch") or job.packet.get("branch") or "")
    if subtype == "spec_unresolvable":
        reason = spec_refusal_reason(job.packet, run)
        plan.escalate(
            "issue",
            "spec-ref-unresolvable",
            "Autop stopped before implementation because the issue or spec "
            f"context could not be read or validated.\n\nReason: {reason}\n\n"
            "Fix the reported cause. If the spec packet changes, commit and push "
            "the repair to the control repo and update the issue's `Spec:` pin. "
            "Then remove `needs-human` and return the card to Todo.",
        )
        plan.add(
            "card", "card-blocked", issue, to="Blocked", **{"from": ["In Progress"]}
        )
        return "needs_human", f"spec ref unresolvable: {reason}"[:120]
    pr = int(detail["pr"]) if str(detail.get("pr") or "").isdigit() else None
    ok = bool(run.get("ok"))
    if subtype == "implementation_blocked":
        if run.get("result") == implementation_hold.UNKNOWN:
            # Spec 026 US1: unreadable holds are not visible on the issue, so
            # hand the ending off with its cause before the card leaves (the
            # sweep then skips the needs-human card as a freeform blocker).
            reason = _unverified_reason(conn, job, run)
            plan.escalate("issue", implement_holds.UNVERIFIED_POLICY, reason)
        plan.add(
            "card", "card-blocked", issue, to="Blocked", **{"from": ["In Progress"]}
        )
        plan.status(
            "implement",
            "failure",
            "implementation blocked",
            sha=str(detail.get("head_sha") or ""),
            sha_field="head_sha",
            number=pr or issue,
        )
        return "needs_human", str(run.get("result") or "implementation blocked")[:120]
    if subtype in {"timeout", "gate_timeout"}:
        _timeout_artifact(plan, job, run, detail, branch)
    if subtype == "paused-on-question":
        # Spec 005 US2: a confirmed hold is a blocked hand-off whatever else
        # the report carries (a PR, a failed run) — never a publication.
        plan.add(
            "card", "card-blocked", issue, to="Blocked", **{"from": ["In Progress"]}
        )
        return "needs_human", str(run.get("result") or "paused on a hold")[:120]
    if ok and pr:
        _published(plan, job, pr, detail)
        return finish_run(run, cap=job.cap)
    timeout_report = detail.get("timeout_publication")
    if (
        subtype == "timeout"
        and isinstance(timeout_report, Mapping)
        and timeout_report.get("state") == "published"
        and pr
    ):
        return _timeout_published(conn, plan, job, run, timeout_report, pr, branch)
    if not ok and subtype == "publication_check_auth_failed":
        # fb0ed26 `_finish_implement_run`: retain the worktree and block the
        # card, but no needs-human label or comment on each issue an org-wide
        # auth outage touches; the one incident is the operator's hand-off.
        plan.add(
            "card", "card-blocked", issue, to="Blocked", **{"from": ["In Progress"]}
        )
        return finish_run(run, cap=job.cap)
    if not ok and subtype in PRESERVE_SUBTYPES:
        _publication_recovery(plan, job, run, detail, branch)
        return finish_run(run, cap=job.cap, needs_human=True)
    return finish_run(run, cap=job.cap)


def _unverified_reason(conn: Any, job: Job, run: Mapping[str, Any]) -> str:
    """`unverified_reason` naming the settled attempt's runner (its redacted
    name in the workspace, else the id) and the redacted recorded cause. A headline
    that only repeats the sentinel (the runner's own gate) is no cause."""
    row = conn.execute(
        "SELECT a.runner_id, r.name FROM attempts a LEFT JOIN runners r "
        "ON r.workspace_id = a.workspace_id AND r.id::text = a.runner_id "
        "WHERE a.workspace_id = %s AND a.job_id = %s "
        "ORDER BY a.ordinal DESC LIMIT 1",
        (job.workspace_id, job.id),
    ).fetchone()
    headline = str(run.get("headline") or "")
    if headline.strip().rstrip(".").lower() == implementation_hold.UNKNOWN:
        headline = ""
    cause = redact.redact_text(headline, max_len=500)[:500]
    runner = (row["name"] or str(row["runner_id"])) if row else "unknown"
    return implement_holds.unverified_reason(
        job.number,
        runner=redact.redact_text(runner, max_len=200),
        cause=cause,
        plane=run.get("hold_verification") == "plane",
    )


# ── unclassified unpublished endings (D94 item 1) ────────────────────────────


def _unclassified(
    conn: Any,
    plan: Plan,
    job: Job,
    detail: Mapping[str, Any],
    run: Mapping[str, Any],
    state: str,
    note: str | None,
) -> tuple[str, str | None]:
    """Bound the one implement ending with no stop condition (D94 item 1, a
    new Autop semantic; the core has the same hole, D76).

    Unclassified = a report with a `run` block, not an exact-SHA recovery
    (`packet.recover` hands off on its own), no PR (neither `detail.pr` nor
    `run.pr`), no credential cause, a subtype outside `CLASSIFIED_SUBTYPES`,
    and a settled `failed` or `exhausted` (a turn-capped run already had its
    one bounded resume on the runner, so its re-pick is the same hole). Such
    an ending charges `impl:{repo}#{n}:unclassified`; at
    `UNCLASSIFIED_MAX_FAILURES` consecutive ones: one `needs-human` hand-off
    and card → Blocked, as the other implement hand-offs.

    Any other report with a run (published, or a classified ending) resets
    the sequence. A runless report is neutral: a bare crash is the D76
    `:unhandled` sequence's (charging both would double-count one event),
    and a pre-agent refusal (clone, worktree setup, reuse decline, orphan)
    has its own counter or hand-off — neither resets this one either, so an
    alternation with a generic failure still reaches a cap."""
    if not run or isinstance(job.packet.get("recover"), Mapping):
        return state, note
    ws, pid = job.workspace_id, job.project_id
    key = f"{_key(job)}:unclassified"
    published = str(detail.get("pr") or "").isdigit() or bool(
        str(run.get("pr") or "").strip()
    )
    if (
        published
        or state not in {"failed", "exhausted"}
        or credentials.cause(detail)[0]
        or str(run.get("subtype") or "") in CLASSIFIED_SUBTYPES
    ):
        counters.reset(conn, ws, pid, key)
        return state, note
    attempt = counters.bump(conn, ws, pid, key)
    if attempt < UNCLASSIFIED_MAX_FAILURES:
        return state, note
    # Reset with the planned hand-off in this transaction (as the D76 caps):
    # the outbox lands the label, so a later failure starts a new sequence.
    counters.reset(conn, ws, pid, key)
    last = redact.redact_text(
        str(
            run.get("headline")
            or run.get("result")
            or detail.get("note")
            or "the runner reported no reason"
        ),
        max_len=500,
    )[:500]
    plan.escalate(
        "issue",
        UNCLASSIFIED_POLICY,
        f"Autop stopped issue #{job.number} after {attempt} consecutive implement "
        "runs ended without a pull request and without a recognised failure "
        f"cause. Last runner note: {last}\n\nInspect the runner log and the "
        "branch, fix the underlying problem, then remove the needs-human label "
        "and return the card to Todo.",
    )
    plan.add(
        "card", "card-blocked", job.number, to="Blocked", **{"from": ["In Progress"]}
    )
    return "needs_human", "unclassified implement failure cap — needs a human"


# ── exact-SHA credential recovery (core 5885ecf, D78) ────────────────────────


def _recovery(
    plan: Plan,
    job: Job,
    outcome: str,
    detail: Mapping[str, Any],
    run: Mapping[str, Any],
) -> tuple[str, str | None]:
    """A no-agent recovery ends in exactly two ways: its kept commit is
    published with a draft PR (the normal publication settle, which also
    clears `publication-check-auth-failed` on the proven push, D77), or one
    `implement-worktree-recovery` hand-off. A refused credential never gets
    here (`credentials.settle_invalid` keeps the recovery pending), and no
    ending re-dispatches: the record closes in `credential_recovery.observe`."""
    pr = int(detail["pr"]) if str(detail.get("pr") or "").isdigit() else None
    if run.get("subtype") in HELD_SUBTYPES:
        plan.add(
            "card",
            "card-blocked",
            job.number,
            to="Blocked",
            **{"from": ["Blocked", "In Progress"]},
        )
        return "needs_human", str(run.get("result") or "implementation blocked")[:120]
    if outcome == "succeeded" and run.get("ok") and pr:
        # A publication-auth ending left the card Blocked; the ordinary moves
        # below start from In Progress.
        plan.add(
            "card",
            "card-unblocked",
            job.number,
            to="In Progress",
            **{"from": ["Blocked"]},
        )
        _published(plan, job, pr, detail)
        return finish_run(run, cap=job.cap)
    why = str(
        detail.get("reason")
        or detail.get("note")
        or run.get("headline")
        or run.get("result")
        or detail.get("error")
        or "the runner reported no reason"
    )
    return credential_recovery.hand_off(plan, job, why)


# ── published PR ─────────────────────────────────────────────────────────────


def _published(plan: Plan, job: Job, pr: int, detail: Mapping[str, Any]) -> None:
    plan.status(
        "implement",
        "success",
        "PR opened",
        sha=str(detail.get("head_sha") or ""),
        sha_field="head_sha",
        number=pr,
    )
    plan.add("label", "label", pr, labels=["autop"])
    plan.add("link_issue_pr", "link", pr, issue=job.number)
    config = projectconfig.parse(job.config)[0]
    try:
        routing.flow_route(config, "pre_review")
        pre_review = True
    except Rejected:
        pre_review = False
    if pre_review and not job.packet.get("pre_review"):
        # The pre-review publishes the draft and moves the card itself.
        plan.add(
            "enqueue",
            "pre_review",
            pr,
            kind="pre_review",
            repo_id=job.repo_id,
            number=pr,
            issue=job.number,
            hold_issue=job.number,
            priority=str(job.packet.get("priority") or "P1"),
        )
        return
    plan.add(
        "ready",
        "ready",
        pr,
        issue=job.number,
        hold_issue=job.number,
        **(
            {"approved_head": detail["pre_review"]["head_sha"]}
            if job.packet.get("pre_review")
            else {}
        ),
    )
    from atc.flows.outcomes_pr import obligatory_reviewers

    obligatory_reviewers(plan, job, pr, hold_issue=job.number)
    plan.add(
        "card",
        "card-ready",
        job.number,
        to="Ready for Review",
        hold_issue=job.number,
        **(
            {"approved_head": detail["pre_review"]["head_sha"], "reviewed_pr": pr}
            if job.packet.get("pre_review")
            else {"pr": pr}
        ),
        **{"from": ["In Progress"]},
    )


# ── timeouts ─────────────────────────────────────────────────────────────────


def _timeout_artifact(
    plan: Plan, job: Job, run: Mapping[str, Any], detail: Mapping[str, Any], branch: str
) -> None:
    """`_post_implement_timeout_artifact`: the machine-readable timeout record
    on the issue (the next attempt's context and the human's evidence)."""
    wall = run.get("subtype") == "timeout"
    attempt = int(job.packet.get("timeout_attempt") or 1)
    elapsed = int(run.get("elapsed_seconds") or run.get("timeout_seconds") or 0)
    gate = str(run.get("last_gate") or "")
    pushed = bool(run.get("pushed"))
    record = {
        "attempt": attempt,
        "branch": branch,
        "elapsed_seconds": elapsed,
        "last_gate": gate,
        "pushed": pushed,
        "timeout_type": "wall_clock" if wall else "pytest_gate",
    }
    note = ""
    report = detail.get("timeout_publication")
    state = (
        str((report or {}).get("state") or "") if isinstance(report, Mapping) else ""
    )
    if wall and not pushed:
        note = {
            "nothing": " The timeout watchdog found nothing safely publishable as a "
            "draft PR.",
            "refused": " The timeout watchdog declined to publish a draft PR because "
            "the branch already has a pull request it must not touch.",
            "failed": " The timeout watchdog could not publish a draft PR; the runner "
            "log holds the failing step.",
        }.get(state, "")
    name = "wall-clock timeout" if wall else "pytest gate timeout"
    body = (
        f"{MARKER}\n<!-- autop:implement-timeout-v1 "
        f"{json.dumps(record, sort_keys=True, separators=(',', ':'))} -->\n"
        f"Autop recorded {name} attempt {attempt} on `{branch}` after {elapsed}s. "
        f"Last gate: `{gate or 'no recognized repository gate'}`. Observed pushed "
        f"commits: {'yes' if pushed else 'no'}. A retry must continue this branch "
        f"rather than start from scratch.{note}"
    )
    plan.add("comment", "timeout-artifact", job.number, body=body)


def _timeout_published(
    conn: Any,
    plan: Plan,
    job: Job,
    run: Mapping[str, Any],
    report: Mapping[str, Any],
    pr: int,
    branch: str,
) -> tuple[str, str]:
    issue = job.number
    # eef7e7b (#482): the hand-off record first, in this transaction, so a
    # failed card move below is retried by the sweep and the draft never
    # enters generic pre-review.
    recorded = timeout_handoff.record(conn, job, pr, branch)
    if report.get("comment"):
        plan.add("comment", "timeout-publication", pr, body=str(report["comment"]))
    escalation = (
        report.get("escalation")
        if isinstance(report.get("escalation"), Mapping)
        else {}
    )
    plan.escalate(
        "issue",
        str(escalation.get("policy_id") or "implement-timeout-published"),
        str(
            escalation.get("reason")
            or f"Wall-clock timeout publication opened PR #{pr}."
        ),
        number=issue,
    )
    if recorded:
        # After the escalation in group order (a failed `needs-human` skips
        # it); the executor re-verifies the hand-off live before moving, and
        # a Ready for Review card (a racing backstop) is a source state too.
        plan.add(
            "card",
            "card-blocked",
            issue,
            to="Blocked",
            timeout_handoff={"pr": pr, "branch": branch},
            **{"from": list(timeout_handoff.REPAIR_FROM)},
        )
    return finish_run(run, cap=job.cap, needs_human=True)


# ── publication recovery ─────────────────────────────────────────────────────


def _publication_recovery(
    plan: Plan, job: Job, run: Mapping[str, Any], detail: Mapping[str, Any], branch: str
) -> None:
    """`_finish_implement_run`'s hand-off for unpublished or unprovable work."""
    saved = str(detail.get("preserved_branch") or "")
    if run.get("subtype") == "worktree_missing":
        preservation = "The worktree is unavailable; no new recovery push was possible."
    elif run.get("subtype") == "publication_check_failed":
        # The core's `_finish_implement_run` (5e418e2): the runner retains
        # the worktree and never preserves over an unreadable remote.
        preservation = (
            "Remote publication could not be verified; inspect the retained "
            "worktree. No recovery push was attempted."
        )
    elif saved:
        preservation = f"Unverified work was pushed to recovery branch `{saved}`."
    else:
        preservation = "The recovery push failed; inspect the retained worktree."
    headline = str(run.get("headline") or run.get("result") or "")
    plan.escalate(
        "issue",
        "implement-publication-recovery",
        f"Implement recovery required for `{branch}`.\n\nFailure: {headline}\n\n"
        f"{preservation}\n\nInspect the branch and failure, run the repository "
        "gates, then republish or return the card to Todo when ready to resume.",
    )
    plan.add(
        "card", "card-blocked", job.number, to="Blocked", **{"from": ["In Progress"]}
    )


# ── refusals before any agent ran ────────────────────────────────────────────


def _refusal(
    conn: Any, plan: Plan, job: Job, detail: dict[str, Any]
) -> tuple[str, str | None]:
    note = str(detail.get("note") or detail.get("reason") or "")[:120]
    if detail.get("setup") == "worktree_missing":
        return _worktree_missing(conn, plan, job, detail, note)
    if "orphan" in detail or "decline" in detail:
        # Both are decided on a worktree the runner handed out.
        _reset_worktree_missing(conn, job)
    orphan = detail.get("orphan")
    if orphan == "unknown":
        # A failed branch/PR query before any agent ran. Plain `failed` here
        # had no bound: the card stayed In Progress and every sweep started
        # a fresh job that failed the same way (C24). Count it with the
        # other transient reuse refusals and hand off at their cap.
        return _decline(conn, plan, job, {**detail, "transient": True}, note)
    if orphan in {"closed_pr", "foreign", "diverged"}:
        branch = str(detail.get("branch") or job.packet.get("branch") or "")
        reason = (
            f"Autop found orphan branch {branch} before starting another implement "
            "run. It will not overwrite that work with a new session; inspect or "
            "publish the branch, then return the card to Todo if another run is "
            "appropriate."
        )
        plan.add(
            "orphan_task",
            "orphan-task",
            job.number,
            branch=branch,
            kind=orphan,
            reason=reason,
        )
        plan.add(
            "card",
            "card-blocked",
            job.number,
            to="Blocked",
            **{"from": ["In Progress"]},
        )
        return "needs_human", reason[:120]
    if "decline" in detail:
        return _decline(conn, plan, job, detail, note)
    return "failed", note


def _reset_worktree_missing(conn: Any, job: Job) -> None:
    counters.reset(
        conn, job.workspace_id, job.project_id, f"{_key(job)}:worktree-missing"
    )


def _worktree_missing(
    conn: Any, plan: Plan, job: Job, detail: dict[str, Any], note: str
) -> tuple[str, str | None]:
    """`_finish_implement_worktree_setup_failure` (core 26704e1, #396).

    `prepare_worktree` is already the only safe recreation path (it prunes a
    stale registration, 3c06dbd). If git still cannot hand a tree back, the
    failure is a bounded sequence instead of a fresh start on every sweep; at
    the recovery cap one `implement-worktree-recovery` hand-off, as the
    core's reuse caps. Independent of the timeout and reuse-decline counters:
    only a healthy handout clears it."""
    ws, pid = job.workspace_id, job.project_id
    key = f"{_key(job)}:worktree-missing"
    attempt = counters.bump(conn, ws, pid, key)
    if attempt < IMPLEMENT_RECOVERY_MAX_SKIPS:
        return "failed", note
    branch = str(detail.get("branch") or job.packet.get("branch") or "")
    counters.reset(conn, ws, pid, key)
    plan.escalate(
        "issue",
        "implement-worktree-recovery",
        f"Autop stopped issue #{job.number} after {attempt} consecutive "
        f"missing-worktree setup failures for `{branch}`. The runner could not "
        f"recreate its checkout: {str(detail.get('note') or '')[:500]}",
    )
    return "needs_human", "implement worktree setup cap — needs a human"


def _decline(
    conn: Any, plan: Plan, job: Job, detail: dict[str, Any], note: str
) -> tuple[str, str | None]:
    """The reuse caps: transient unavailability on a loose counter (12),
    unsafe-recovery declines on a tight one (3); at the cap one
    `implement-worktree-recovery` hand-off and `needs_human`."""
    ws, pid = job.workspace_id, job.project_id
    branch = str(job.packet.get("branch") or "")
    if detail.get("transient"):
        key, cap = f"{_key(job)}:reuse-unavailable", IMPLEMENT_UNAVAILABLE_MAX_SKIPS
        skips = counters.bump(conn, ws, pid, key)
        reason = (
            f"Autop stopped issue #{job.number} after {skips} consecutive dispatches "
            f"found {branch} unavailable: a reservation another job holds, or a "
            "PR/remote lookup that keeps failing. Check the worktree, the runner's "
            "GitHub access, and jobs still holding it."
        )
        final = "implement worktree stayed unavailable — needs a human"
    else:
        key, cap = f"{_key(job)}:recovery-skips", IMPLEMENT_RECOVERY_MAX_SKIPS
        skips = counters.bump(conn, ws, pid, key)
        reason = (
            f"Autop stopped issue #{job.number} after {skips} consecutive "
            f"safe-recovery declines for {branch}. Recovery causes: "
            f"attempt {skips}: {detail.get('decline') or 'unknown'}"
        )
        final = "implement worktree recovery cap — needs a human"
    if skips < cap:
        return "skipped", note
    counters.reset(conn, ws, pid, key)
    plan.escalate("issue", "implement-worktree-recovery", reason)
    return "needs_human", final
