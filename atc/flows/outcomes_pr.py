"""The PR-review family's terminal tails: `address_review`, `pre_review`
and `pr_review` (split out of `outcomes`, which keeps the claim/settle entry
points, the shared `Job`/`Plan` types and the other flows' tails).

Ported from dispatcher.py @48839d0: address_review (11635), pre_review
(14933) and pr_review (16843) after their runs, with
`_request_obligatory_reviewers`. Like every settler these run inside the
terminal transaction and only plan plane actions (D44). pr_review also keeps
a partial review's coverage on the job (core 307aa9d) and plans the one
explanation of a no-verdict abort (core d209ab4, `review_abort`). Both review
tails apply the report to the reviewer runtime's health (core 3ad2da6,
`review_runtime`), and a turn-capped pr_review attaches its partial output as
non-verdict evidence (core 99ef7f8, `review_partial`).
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from psycopg.types.json import Jsonb

from atc.flows import (
    arbitration,
    arbitration_outcome,
    implement_quota,
    review_abort,
    review_infra,
    review_partial,
    review_rounds,
    review_runtime,
    review_wait,
)
from atc.flows import review_context as rc
from atc.flows.outcomes import (
    MARKER,
    Job,
    Plan,
    _key,
    _reported,
    _run,
    charged_key,
    finish_run,
    mark_consumed,
    review_key,
    trigger_of,
)
from atc.store import actions as outbox
from atc.store import counters
from atc.verdicts import PRE_REVIEW_HELD_NOTE


def address_review(conn, plan: Plan, job: Job, outcome, detail, charged):
    from atc.flows import review_completion as completion
    from atc.flows import review_retry

    run = _run(detail)
    if not run:
        return _reported(outcome, detail, job)
    ok = bool(run.get("ok"))
    handoff = ""
    key, _cap = review_key(job)
    bot = job.packet.get("source") == "bot"
    ws, pid = job.workspace_id, job.project_id
    if ok:
        completion_effect = detail.get("completion")
        completion_effect = (
            completion_effect if isinstance(completion_effect, Mapping) else {}
        )
        request_no_change = bool(job.packet.get("comment_request_source")) and (
            completion_effect.get("effect") == "reply" and not run.get("pushed")
        )
        if not request_no_change:
            counters.reset(conn, ws, pid, key)
        if bot:
            review_retry.clear(conn, job)
        if (
            job.packet.get("review_id")
            and job.packet.get("source") != "mention"
            and not job.packet.get("comment_request_source")
        ):
            # `claim_reviewer_feedback`: a consumed review never runs again.
            # A review-body mention's id is its identity, not reviewer
            # feedback (f10f526 `review_feedback`).
            mark_consumed(conn, job, int(job.packet["review_id"]))
        # ae8fb3d / 2b3bc73: a verified no-change reply answers its trigger
        # comment for good; intake drops a redelivery of that comment.
        completion.record_handled(conn, job, detail)
        reply = detail.get("completion")
        reply = reply if isinstance(reply, Mapping) else {}
        built = str(job.packet.get("head_sha") or "").lower()
        remote = detail.get("remote_head_after") or detail.get("remote_head_before")
        if (
            bot
            and reply.get("effect") == "reply"
            and str(remote or "").lower() == built
        ):
            # Spec 045 F045-1: the coder declined the reviewer's findings on
            # this head; arbitration decides instead of a person.
            handoff = _arbitrate(
                conn,
                plan,
                job,
                stage="pr_review",
                head=built,
                findings_md=str(job.packet.get("feedback") or ""),
                forwarded=_forwarded_rulings(job.packet, built),
                review_id=job.packet.get("review_id"),
                reply_id=str(reply.get("reply_id") or ""),
                reply_kind="review"
                if job.packet.get("comment_kind") == "review"
                else "issue",
            )
    trigger = trigger_of(job)
    if trigger:
        plan.add(
            "unreact",
            "unreact-eyes",
            comment_id=trigger[0],
            comment_kind=trigger[1],
            content="eyes",
        )
        plan.add(
            "reaction",
            "final-reaction",
            comment_id=trigger[0],
            comment_kind=trigger[1],
            content="hooray" if ok else "confused",
        )
    retry_terminal = False
    escalation = detail.get("escalation")
    # 0272b4b / e36f1fc: a missing, unreadable or foreign review checkout was
    # already repaired and retried once on the runner. It stays a charged
    # attempt the sweep replays (feedback not consumed), outside the
    # no-progress fingerprint and without the "will not retry" notice — the
    # core returned before both. The round cap bounds a persistent fault.
    preflight_retry = run.get("subtype") in review_retry.PREFLIGHT_RETRY_SUBTYPES
    if detail.get("needs_human") and isinstance(escalation, Mapping):
        # Two start failures consumed no review attempt (2e83b2d); a
        # proven-dirty worktree and a failed completion hand-off (66ffb7a) did,
        # as in the core, and keep their charge.
        if charged and run.get("subtype") in completion.START_FAILED_SUBTYPES:
            counters.refund(conn, ws, pid, key, int(charged))
        plan.escalate(
            "pr",
            str(escalation.get("policy_id") or completion.START_FAILED_POLICY),
            str(escalation.get("reason") or ""),
            designated_reviewer=True,
        )
        if detail.get("completion_handoff") and not ok:
            # 66ffb7a: one marker reply, posted by the plane (D31), after the
            # escalation; the feedback stays unconsumed.
            plan.add("comment", "completion-handoff", body=completion.HANDOFF_BODY)
        retry_terminal = True
    elif bot and not ok and not preflight_retry:
        terminal, reason, attempt = review_retry.record_failure(conn, job, run, detail)
        if terminal:
            plan.escalate(
                "pr",
                "review-response-no-progress",
                f"Autop stopped retrying this review after {attempt} attempts "
                f"without observable progress. Last failure: {reason}",
                designated_reviewer=True,
            )
            retry_terminal = True
    # f10f526: a review-body mention has no comment to react on, but its
    # failure still gets the marker notice in the PR conversation.
    mention = job.packet.get("source") == "mention"
    if not ok and not retry_terminal and not preflight_retry and (trigger or mention):
        failure = str(detail.get("failure_kind") or "agent error")
        plan.add(
            "comment",
            "attempt-failed",
            body=f"{MARKER}\nAutop attempt failed ({failure}) — see run log / "
            "will not retry.",
        )
    status = detail.get("status") if isinstance(detail.get("status"), Mapping) else {}
    state = "success" if ok else "failure"
    description = str(status.get("description") or ("addressed" if ok else "no change"))
    built = str(job.packet.get("head_sha") or "").lower()
    before = str(detail.get("remote_head_before") or "").lower()
    if detail.get("pushed") or not built or before in {"", built}:
        sha = str(detail.get("sha") or "")
        reported_oid = plan.status(
            "address_review", state, description, sha=sha, sha_field="sha"
        )
    else:
        reported_oid = ""
    # else spec 037 S1.7: the PR had left the built head before a run, failed
    # or successful, that pushed no change; the new head gets no revise
    # status, and the settle's `_resolve_claim_status` ends the built head's
    # pending with the note.
    pushed_sha = str(detail.get("pushed_sha") or "")
    pushed_oid = plan.status_oid(pushed_sha, "pushed_sha")
    if detail.get("pushed") and pushed_oid and pushed_oid != reported_oid:
        plan.status(
            "address_review",
            state,
            description,
            sha=pushed_oid,
            sha_field="pushed_sha",
        )
    if handoff:
        return "needs_human", handoff
    return finish_run(run, cap=job.cap, needs_human=retry_terminal)


def _forwarded_rulings(packet: Mapping[str, Any], head: str) -> list[str]:
    """The evidence keys of the upheld findings `pr_jobs._with_upheld` (or
    the pre-review builder's repair prompt) forwarded to this round on its
    head (FR-016)."""
    if str(packet.get("arbitration_head") or "").lower() != head:
        return []
    return [str(fp) for fp in packet.get("arbitration_upheld") or () if fp]


def _arbitrate(
    conn,
    plan: Plan,
    job: Job,
    *,
    stage: str,
    head: str,
    findings_md: str,
    forwarded: list[str] | None = None,
    **trigger,
) -> str:
    """Plan the arbitration of a decline, or hand it to a person: a second
    decline of ruled findings at this head (FR-016), or (F045-6) a dispute
    wider than `MAX_ARBITRATION_FINDINGS`. Returns the hand-off's note, ""
    otherwise. A decline of SHOULD/NIT feedback only declined no BLOCKING
    finding."""
    if not forwarded and not arbitration.findings_of(findings_md):
        return ""
    if arbitration_outcome.declined_again(
        conn,
        plan,
        job,
        stage=stage,
        head=head,
        findings_md=findings_md,
        forwarded=forwarded or (),
    ):
        return arbitration_outcome.DECLINED_AGAIN_NOTE
    if arbitration.too_many(findings_md):
        plan.escalate(
            "pr",
            arbitration.TOO_MANY_POLICY,
            arbitration.TOO_MANY_REASON,
            designated_reviewer=True,
        )
        return arbitration.TOO_MANY_NOTE
    arbitration.plan_trigger(
        plan, job, stage=stage, head=head, findings_md=findings_md, **trigger
    )
    return ""


PRE_REVIEW_RETRY_NOTE = "pre-review repair incomplete — retryable"
PRE_REVIEW_CHANGES_NOTE = "pre-review requested changes; still draft"
PRE_REVIEW_DECLINED_NOTE = "pre-review repair declined; still draft"
PRE_REVIEW_REPAIRED_NOTE = (
    "pre-review repair pushed; awaiting a fresh review of the new head"
)


def _capacity_run(block: Mapping[str, Any]) -> Mapping[str, Any] | None:
    """The reviewer run or the repair run that a provider refused for capacity."""
    fix = block.get("fix") if isinstance(block.get("fix"), Mapping) else {}
    for run in (block.get("run"), fix.get("run")):
        if isinstance(run, Mapping) and implement_quota.capacity_refusal(run):
            return run
    return None


def pre_review(conn, plan: Plan, job: Job, outcome, detail, charged):
    """C15: keep drafts in pre-review until their current head is approved."""
    posted = detail.get("posted") if isinstance(detail.get("posted"), Mapping) else {}
    block = (
        detail.get("pre_review")
        if isinstance(detail.get("pre_review"), Mapping)
        else {}
    )
    note = str(posted.get("note") or detail.get("note") or "")[:120]
    published = posted.get("state") == "posted" and "publish failed" not in note
    sha = str((job.packet.get("pr") or {}).get("head_sha") or "")
    # 3ad2da6: before the publish checks — the fault counts even when the
    # draft could not be published this time.
    unhealthy = review_runtime.settle(conn, job, outcome, detail)
    if charged and review_runtime.reviewer_never_ran(job.kind, outcome, detail):
        # C62: the reviewer runtime failed before a single turn (a provider
        # outage); like a lost lease (C47) it spends no attempt on this head.
        key = charged_key(job)
        if key is not None:
            counters.refund(conn, job.workspace_id, job.project_id, key, int(charged))
    elif charged and (capacity := _capacity_run(block)) is not None:
        # 2026-10-19: the reviewer or its repair was refused for capacity
        # mid-run (web#224). Nothing about this head was judged: refund the
        # attempt and hold the PR for the quota cooldown, as an implement is.
        key = charged_key(job)
        if key is not None:
            counters.refund(conn, job.workspace_id, job.project_id, key, int(charged))
        implement_quota.record(conn, job, capacity)
    if block.get("result") == "fix_retryable":
        return _pre_review_retry(conn, plan, job, block, sha, outcome)
    if not published:
        fix = block.get("fix") if isinstance(block.get("fix"), Mapping) else {}
        # Spec 017: only the poster's own changes-requested withhold of a
        # completed review (and repair) is a run that succeeded; every other
        # withhold, refusal or failed repair keeps today's `failed`.
        held = (
            outcome == "succeeded"
            and posted.get("state") == "withheld"
            and posted.get("note") == PRE_REVIEW_HELD_NOTE
            and (not fix or fix.get("ok") is True)
        )
        if fix.get("pushed_sha"):
            # FR-006: an unhealthy reviewer runtime keeps today's `failed`
            # retry, even for a completed repair with a valid push.
            return _pre_review_retry(
                conn,
                plan,
                job,
                block,
                sha,
                outcome if held and not unhealthy else "failed",
            )
        declined = fix.get("ok") is True and fix.get("declined") is True
        handoff = ""
        if declined:
            # C15: a decline is never approval; the next review of this head
            # judges it (control#10 looped to the cap without seeing it).
            from atc.flows import gates

            gates.record_pre_review_decline(conn, job, sha)
        if declined and not unhealthy:
            # Spec 045: not on a reviewer runtime that just faulted — the
            # arbiter runs on that route; the retried review judges instead.
            body = str(block.get("body") or "")
            handoff = _arbitrate(
                conn,
                plan,
                job,
                stage="pre_review",
                head=sha,
                findings_md=arbitration.blocking_text(body),
                forwarded=_forwarded_rulings(job.packet, sha.lower()),
                issue=job.packet.get("issue"),
            )
        if unhealthy:
            note = review_runtime.UNHEALTHY_NOTE
            plan.status("pre_review", "pending", note, sha=sha)
            return "failed", note
        if held:
            note = PRE_REVIEW_DECLINED_NOTE if declined else PRE_REVIEW_CHANGES_NOTE
        else:
            note = note or "pre-review withheld — still draft"
        plan.status("pre_review", "failure", note, sha=sha)
        if handoff:
            return "needs_human", handoff
        return ("succeeded" if held else "failed"), note
    unreviewed = block.get("unreviewed_oversized")
    if not (
        isinstance(unreviewed, list)
        and unreviewed
        and all(isinstance(path, str) and path for path in unreviewed)
    ):
        unreviewed = []
    if unreviewed:
        project = conn.execute(
            "SELECT slug FROM projects WHERE workspace_id = %s AND id = %s",
            (job.workspace_id, job.project_id),
        ).fetchone()
        project_name = str(project["slug"]) if project else str(job.project_id)
        for index, body in enumerate(
            rc.pre_review_coverage_comments(project_name, tuple(unreviewed))
        ):
            plan.add("comment", f"pre-review-coverage:{index}", body=body)
        suffix = f"{len(unreviewed)} file(s) not pre-reviewed (size)"
        room = rc.GITHUB_STATUS_DESCRIPTION_MAX_CHARS - len(suffix) - 2
        prefix = note[: max(0, room)]
        note = f"{prefix}; {suffix}" if prefix else suffix
    issue = job.packet.get("issue")
    if issue:
        plan.add(
            "card",
            "card",
            int(issue),
            to="Ready for Review",
            approved_head=sha,
            reviewed_pr=job.number,
            **{"from": ["In Progress"]},
        )
    obligatory_reviewers(plan, job, job.number)
    from atc.flows import gates

    gates.reset_pre_review(conn, job.workspace_id, job.project_id, job.repo, job.number)
    gates.record_pre_review_approval(conn, job, sha)
    plan.status("pre_review", "success", note, sha=sha)
    # An independent approval of this exact head supersedes an earlier
    # `implement` failure on it: a C9 blocked run's preserved draft, approved
    # once re-linked to an open issue, kept "implementation blocked" in the
    # rollup and held automerge (runner#15). C9 still never promotes the
    # draft by itself; only this approval does.
    plan.status(
        "implement", "success", IMPLEMENT_SUPERSEDED_NOTE, sha=sha, only_if_failing=True
    )
    return "succeeded", note


def _pre_review_retry(conn, plan: Plan, job: Job, block, sha: str, outcome):
    """23baf41 (#423) `retry_pre_review_fix`: a repair that exited cleanly
    (rc=0) without either terminal proof keeps the draft, posts no marker
    and keeps its charge, so the next sweep's stranded-draft pre-review
    spends the remaining ordinary attempt on this head (the per-head cap,
    ed6add5, still hands an exhausted head to a person). A verified partial
    push becomes the sequence's head *without* a reset: otherwise every
    incomplete partial push would buy a fresh reviewer-and-repair budget.
    The core's `retrying` job state is `failed` + a pending status here
    (D80's precedent) for incomplete or runner-failed retries only; `retro`
    reads it back by this note. A completed repair the runner reported
    `succeeded` with a valid pushed head ends `succeeded` with the repaired
    note and the same pending status: the run finished, the draft still
    waits for a review of its new head (spec 017)."""
    fix = block.get("fix") if isinstance(block.get("fix"), Mapping) else {}
    pushed = rc.commit_oid(fix.get("pushed_sha")).lower()
    incomplete = block.get("result") == "fix_retryable" or fix.get("ok") is not True
    # Only an incomplete repair pins its push as the sequence's head, so a
    # partial push never buys a fresh per-head budget. A completed repair is
    # a real moved head and ed6add5's release applies: pinning it handed the
    # never-reviewed head to a human as "unchanged" after two rounds (atc#34,
    # control C27; reintroduced by spec 017's FR-004 wording on atc#68, C46).
    if pushed and incomplete:
        key = _key("pre_review", job)
        evidence = counters.evidence(conn, job.workspace_id, job.project_id, key)
        counters.set_evidence(
            conn,
            job.workspace_id,
            job.project_id,
            key,
            {**evidence, "head": pushed},
        )
    if pushed:
        # C50: a pushed repair ends one review-and-repair round on this PR.
        from atc.flows import gates

        counters.bump(
            conn,
            job.workspace_id,
            job.project_id,
            gates.pre_review_rounds_key(job.repo, job.number),
        )
        gates.record_pre_review_blockers(conn, job, sha, block.get("body"))
    if outcome == "succeeded" and pushed and not incomplete:
        plan.status("pre_review", "pending", PRE_REVIEW_REPAIRED_NOTE, sha=sha)
        plan.add(
            "enqueue",
            "repaired-head",
            kind="pre_review",
            repo_id=job.repo_id,
            number=job.number,
            issue=job.packet.get("issue"),
        )
        return "succeeded", PRE_REVIEW_REPAIRED_NOTE
    plan.status("pre_review", "pending", PRE_REVIEW_RETRY_NOTE, sha=sha)
    return "failed", PRE_REVIEW_RETRY_NOTE


def pr_review(conn, plan: Plan, job: Job, outcome, detail, charged):
    """The core's pr_review job states around the verdict the plane posted
    in the report (D36): posted → succeeded with the note as the status; a
    failed computation or post → failed with a failure status; a hold →
    skipped with a *success* status ("verdict withheld"); every other
    no-verdict ending (unlabeled, moved head, closed) → skipped."""
    posted = detail.get("posted") if isinstance(detail.get("posted"), Mapping) else {}
    note = str(posted.get("note") or detail.get("note") or "")[:120]
    sha = str((job.packet.get("pr") or {}).get("head_sha") or "")
    state = str(posted.get("state") or "")
    if review_runtime.settle(conn, job, outcome, detail):
        # 3ad2da6: a shared runtime outage must not look like independent PR
        # verdict failures; the recovery requeues this review.
        note = review_runtime.UNHEALTHY_NOTE
        plan.status("pr_review", "pending", note, sha=sha)
        return "failed", note
    if state == "posted":
        _record_coverage(conn, job, posted.get("review_coverage"))
        if review_rounds.hand_off_verification(conn, plan, job):
            return "needs_human", review_rounds.VERIFICATION_HOLD
        if outcome == "failed":
            plan.status("pr_review", "failure", note, sha=sha)
            return "failed", note
        dependency = posted.get("waits_on")
        if type(dependency) is int:
            review_wait.park(
                conn,
                job.repo,
                job.number,
                dependency,
                sha,
                workspace_id=job.workspace_id,
                project_id=job.project_id,
                plan=plan,
            )
            return "succeeded", note
        # A partial review is posted as REQUEST_CHANGES; its status carries
        # the core's partial-review description (307aa9d).
        description = str(posted.get("description") or note)
        plan.status("pr_review", "success", description, sha=sha)
        if posted.get("verdict") == "APPROVE":
            # The final review's approval of this head supersedes an earlier
            # Autop failure on it — a pre-review failure before a forced
            # review (web#33), a C9 blocked implement (runner#15). Either kept
            # the rollup failing and held automerge on an approved PR. Only a
            # context failing now is re-posted (`only_if_failing`).
            for kind in SUPERSEDED_BY_APPROVAL:
                plan.status(
                    kind,
                    "success",
                    PRE_REVIEW_SUPERSEDED_NOTE,
                    sha=sha,
                    only_if_failing=True,
                )
        from atc import projectconfig

        if posted.get("verdict") in {None, "APPROVE"} and (
            job.packet.get("pr_class") == "promotion"
            or not rc.policy_restricted_files(
                job.packet.get("files") or [],
                projectconfig.parse(job.config)[0].automerge,
                job.repo,
            )
        ):
            # Restricted-path reviewers were already requested by the
            # verdict poster; do not send a second notification here. A
            # reconciled post may omit its verdict; the action verifies the
            # live review, rather than trusting the runner's original claim.
            obligatory_reviewers(plan, job, job.number, approved_head=sha)
        return "succeeded", note
    if outcome == "failed" or state == "failed":
        cause = review_infra.fault(outcome, detail) if state != "failed" else ""
        if cause:
            # The reviewer could not run: retry once, then `error`, never a
            # `failure` that reads like a code verdict (shop-web#344).
            return review_infra.settle(conn, plan, job, cause, sha, note, detail)
        if outcome == "failed":
            _attach_partial(conn, job, detail)
        plan.status("pr_review", "failure", note or "no verdict", sha=sha)
        if outcome == "failed" and state != "failed":
            _explain_abort(conn, job, detail)
        return "failed", note
    if state == "withheld" and note.startswith("on hold"):
        plan.status("pr_review", "success", note, sha=sha)
    return "skipped", note


def obligatory_reviewers(
    plan: Plan,
    job: Job,
    pr: int,
    *,
    base: str = "",
    approved_head: str = "",
    hold_issue: int | None = None,
) -> None:
    """C15: routine human requests follow automated approval, never a draft.

    Projects without automated final review still request their configured
    humans at ready. Restricted-path and escalation requests remain policy
    handoffs, independent of this routine sequence. An implement's
    publication passes its worked issue (`hold_issue`, spec 005 US2).
    """
    from atc import projectconfig, routing
    from atc.db import Rejected

    config = projectconfig.parse(job.config)[0]
    if not approved_head:
        try:
            routing.flow_route(config, "pr_review")
        except Rejected:
            pass
        else:
            return
    reviewers = config.reviewers_for(job.repo)
    if reviewers and not base.startswith("epic/"):
        plan.add(
            "reviewers",
            "reviewers",
            pr,
            reviewers=reviewers,
            skip_epic_base=True,
            approved_head=approved_head,
            **({"hold_issue": hold_issue} if hold_issue is not None else {}),
        )


PRE_REVIEW_SUPERSEDED_NOTE = "superseded by the final review's approval"
IMPLEMENT_SUPERSEDED_NOTE = "superseded by the pre-review approval of this head"
# Autop's own contexts an approval of the same head may supersede; CI checks
# and the review's own status are never touched.
SUPERSEDED_BY_APPROVAL = ("pre_review", "implement")


def _record_coverage(conn, job: Job, coverage: Any) -> None:
    """Keep a partial review's `review_coverage` on the job (the core's
    `jobs.update(review_coverage=…)`, 307aa9d) as a plane-only packet field,
    like `incident_count`: no schema change. The record was revalidated and
    bounded by `verdicts._Coverage`."""
    if not isinstance(coverage, Mapping):
        return
    conn.execute(
        "UPDATE jobs SET packet = jsonb_set(packet, '{review_coverage}', %s) "
        "WHERE workspace_id = %s AND id = %s",
        (Jsonb(dict(coverage)), job.workspace_id, job.id),
    )


def _attach_partial(conn, job: Job, detail: Mapping[str, Any]) -> None:
    """99ef7f8: a turn-capped reviewer's partial output, posted once as an
    explicitly non-verdict comment (Autop ATC, D31). Its own action group,
    planned in this epoch-checked transaction: a failed post never holds up
    the failure status, and the action marker reconciles a retry."""
    text = review_partial.output(detail)
    if not text or job.repo_id is None:
        return
    key = f"review-partial:{job.id}"
    outbox.plan(
        conn,
        job.workspace_id,
        job.project_id,
        key,
        [
            outbox.Planned(
                kind="comment",
                dedup=key,
                repo_id=job.repo_id,
                number=job.number,
                payload={"body": review_partial.pr_review_comment(text)},
            )
        ],
        job_id=job.id,
    )


def _explain_abort(conn, job: Job, detail: Mapping[str, Any]) -> None:
    """d209ab4: one explanation per (head, reason) for a deterministic abort.
    Its own action group, so a failed lookup or post never blocks the job's
    status; the dedup key makes a second abort on the same head a no-op."""
    payload = review_abort.plan(detail, job.packet)
    if payload is None or job.repo_id is None:
        return
    key = (
        f"review-abort:{job.repo_id}#{job.number}@{payload['sha']}:{payload['reason']}"
    )
    outbox.plan(
        conn,
        job.workspace_id,
        job.project_id,
        key,
        [
            outbox.Planned(
                kind="review_abort",
                dedup=key,
                repo_id=job.repo_id,
                number=job.number,
                payload=payload,
            )
        ],
        job_id=job.id,
    )
