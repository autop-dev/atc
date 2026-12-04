"""The plane half of every flow: what happens at claim and at the terminal
report (phase 4, D44).

Ported from dispatcher.py @48839d0 — the parts of each flow that were
bookkeeping or GitHub side effects around the agent run: `_finish_run`
(10954), the attempt counters (`_bump_attempts` / `_reset_attempts`), the
commit statuses and reactions (gh_status.py), the escalations
(`escalate_needs_human` with the core's policy ids), `publish_pr_for_review`,
`_request_obligatory_reviewers`, the card moves, and the per-flow tails of
ci_fix (11157), conflict_fix (11321), epic_finalize (11445), address_review
(11635), address_issue_comment (12562), apply_suggestion (15324), pre_review
(14933) and pr_review (16843). Implement's tail is `outcomes_implement`;
the PR-review family's (address_review, pre_review, pr_review) is
`outcomes_pr`.

Both entry points run *inside* the store transaction that makes the decision
and do no network I/O:

* `on_claim` — in the claim transaction: charge the attempt counters the core
  bumped "before the run", and plan the start-of-run projections (pending
  statuses, the `eyes` reaction).
* `settle` — in the terminal transaction, after the lease/epoch check: map
  the report to the job's terminal state the way `_finish_run` did, move the
  counters, and plan the plane actions. GitHub work happens afterwards in
  `atc.actions`, authored as Autop ATC (D31); every step is in the job's own
  action group so it runs in the core's order.

Customer-visible texts are the core's with "Autopilot" → "Autop" and the
marker `<!-- autop -->` (D35).
"""

from __future__ import annotations

import dataclasses
import re
from collections.abc import Mapping
from typing import Any

from atc import projectconfig
from atc.flows import ci_rerun
from atc.flows import review_context as rc
from atc.projectconfig import policy
from atc.redact import redact_text
from atc.store import actions as outbox
from atc.store import counters
from atc.store.runners import add_ready_repo

MARKER = "<!-- autop -->"
# These are the defaults; projects override them through `limits`.
MAX_FIX_ATTEMPTS = policy.LIMIT_DEFAULTS["fix_attempts"]
MAX_REVIEW_ATTEMPTS = policy.LIMIT_DEFAULTS["review_attempts"]
MAX_HUMAN_REVIEW_ATTEMPTS = 5
MAX_ISSUE_COMMENT_ATTEMPTS = 5
MAX_PRE_REVIEW_ATTEMPTS = policy.LIMIT_DEFAULTS["pre_review_attempts"]
# Control C50: review-and-repair rounds on one draft across heads. Each new
# head released the per-head cap, so a reviewer finding a fresh edge case
# every round looped unbounded (runner#29: 16 commits, runner#44: 14+).
MAX_PRE_REVIEW_ROUNDS = policy.LIMIT_DEFAULTS["pre_review_rounds"]
MAX_QUESTION_RESUMES = 3
REVIEW_RETRY_BACKOFF_SECONDS = 300
REVIEW_RETRY_MAX_BACKOFF_SECONDS = 3600
TERMINAL_JOB_STATES = frozenset(
    {"succeeded", "failed", "exhausted", "cancelled", "needs_human", "skipped"}
)


@dataclasses.dataclass
class Job:
    """The job row the transaction holds, with the repo's name resolved."""

    id: str
    workspace_id: str
    project_id: str
    kind: str
    repo_id: int | None
    repo: str
    packet: dict[str, Any]
    config: dict[str, Any]

    @property
    def number(self) -> int:
        """The PR or issue the job is about."""
        p = self.packet
        if isinstance(p.get("pr"), Mapping):
            return int(p["pr"].get("number") or 0)
        for key in ("pr", "issue"):
            value = p.get(key)
            if isinstance(value, Mapping):
                value = value.get("number")
            if value:
                return int(value)
        return 0

    @property
    def issue_repo_id(self) -> int | None:
        """The repository of the issue the job is about: the epic's own for a
        release in another repository (spec 012), else the job's."""
        epic_repo_id = self.packet.get("epic_repo_id")
        if self.kind == "epic_finalize" and isinstance(epic_repo_id, int):
            return epic_repo_id
        return self.repo_id

    @property
    def releases_apart(self) -> bool:
        """A release PR that must not close (or natively link) the epic: one
        in another repository than the epic's, or one of several releases
        (spec 012) — a native link is a closing reference, so the first merge
        would end a multi-repository release early."""
        return self.issue_repo_id != self.repo_id or self.packet.get("closes") is False

    @property
    def cap(self) -> int:
        full = ((self.packet.get("route") or {}).get("full")) or {}
        return int(full.get("max_turns") or 0)


class Plan:
    """The actions one decision implies, in order, under the job's group."""

    def __init__(self, job: Job, step: str):
        self.job = job
        self.step = step
        self.items: list[outbox.Planned] = []
        self.status_rejections: list[str] = []

    def status_oid(self, value: Any, field: str) -> str:
        """Validate one runner-reported status target without normalising it."""
        raw = value if isinstance(value, str) else ""
        oid = rc.commit_oid(raw)
        if raw and oid != raw:
            note = f"status sha rejected: {field}"
            if note not in self.status_rejections:
                self.status_rejections.append(note)
            return ""
        return oid

    def settle_note(self, note: str | None) -> str | None:
        rejected = "; ".join(self.status_rejections)
        if not rejected:
            return note
        room = 120 - len(rejected) - 2
        prefix = (note or "")[: max(0, room)]
        return f"{prefix}; {rejected}" if prefix else rejected[:120]

    def add(
        self,
        action: str,
        name: str,
        number: int | None = None,
        /,
        *,
        at_repo: int | None = None,
        **payload: Any,
    ):
        """`at_repo`: the repository of `number` when it is not the job's
        (an epic's card or escalation for a release elsewhere, spec 012)."""
        self.items.append(
            outbox.Planned(
                kind=action,
                dedup=f"job:{self.job.id}:{self.step}:{name}",
                repo_id=self.job.repo_id if at_repo is None else at_repo,
                number=self.job.number if number is None else number,
                payload=payload,
            )
        )

    def status(
        self,
        kind: str,
        state: str,
        description: str,
        *,
        sha: str = "",
        sha_field: str = "sha",
        number: int | None = None,
        only_if_failing: bool = False,
        rerun_fence: dict[str, Any] | None = None,
        claim_attempt: str = "",
        claim_head: str = "",
        claim_covered: list[str] | None = None,
        rerun_fenced: dict[str, str] | None = None,
    ):
        # No sha: the executor reports on the PR's current head. A rejected
        # sha follows that same path, but its value never enters the outbox.
        extra: dict[str, Any] = {"only_if_failing": True} if only_if_failing else {}
        status_sha = self.status_oid(sha, sha_field)
        if not sha or status_sha:
            extra["sha"] = status_sha
        if rerun_fence is not None:
            extra["rerun_fence"] = rerun_fence  # `ci_rerun.status_fence`
        if claim_attempt:
            extra["claim_attempt"] = claim_attempt  # records the head it hit
        if claim_head:
            extra["claim_head"] = claim_head  # posts on the head that one hit
        if claim_covered:
            extra["claim_covered"] = claim_covered  # ...unless one of these
        if rerun_fenced:
            extra["rerun_fenced"] = rerun_fenced  # posted when the fence holds
        self.add(
            "status",
            f"status:{kind}:{state}:{len(self.items)}",
            number,
            kind=kind,
            state=state,
            description=(description or "")[:140],
            **extra,
        )
        return status_sha

    def escalate(
        self,
        entity: str,
        policy_id: str,
        reason: str,
        *,
        number: int | None = None,
        designated_reviewer: bool = False,
    ):
        self.add(
            "escalate",
            f"escalate:{policy_id}",
            number,
            # The job's own issue lives where `issue_repo_id` says.
            at_repo=(
                self.job.issue_repo_id if entity == "issue" and number is None else None
            ),
            entity=entity,
            policy_id=policy_id,
            reason=reason,
            designated_reviewer=designated_reviewer and entity == "pr",
        )

    def flush(self, conn: Any) -> int:
        if not self.items:
            return 0
        return outbox.plan(
            conn,
            self.job.workspace_id,
            self.job.project_id,
            f"job:{self.job.id}",
            self.items,
            job_id=self.job.id,
        )


# ── _finish_run ──────────────────────────────────────────────────────────────


def finish_run(
    run: Mapping[str, Any], *, cap: int, needs_human: bool = False
) -> tuple[str, str]:
    """dispatcher.py `_finish_run` on the runner's wire outcome: (state, note)."""
    if run.get("subtype") == "cancelled":
        return "cancelled", "cancelled by operator"
    if run.get("ok"):
        return "succeeded", str(run.get("result") or "")[:120]
    landed = []
    if run.get("pushed"):
        landed.append("pushed")
    if run.get("pr"):
        landed.append(f"PR #{run['pr']} open")
    if run.get("subtype") == "error_max_turns":
        note = f"hit {cap}-turn cap after {int(run.get('turns') or 0)} turns"
        if landed:
            note += "; " + "; ".join(landed)
        return ("needs_human" if needs_human else "exhausted"), note[:120]
    note = str(run.get("result") or "")
    if landed:
        note = "; ".join(landed) + (f" — {note}" if note else "")
    if needs_human:
        return "needs_human", f"needs a human — {note}"[:120]
    return "failed", note[:120]


def _run(detail: Mapping[str, Any]) -> dict[str, Any]:
    run = detail.get("run")
    return dict(run) if isinstance(run, Mapping) else {}


def _reported(outcome: str, detail: Mapping[str, Any], job: Job) -> tuple[str, str]:
    """A report without a run (a refusal before any agent started)."""
    note = str(detail.get("note") or detail.get("reason") or detail.get("error") or "")
    return ("succeeded" if outcome == "succeeded" else "failed"), note[:120]


# ── counter keys ─────────────────────────────────────────────────────────────


def _key(prefix: str, job: Job) -> str:
    return f"{prefix}:{job.repo}#{job.number}"


def epic_key(job: Job) -> str:
    from atc.flows import epic

    return epic.counter_key(job.repo, job.packet, job.number)


def consumed_key(repo: str, pr: int, review_id: int) -> str:
    return f"review-consumed:{repo}#{pr}:{review_id}"


def mark_consumed(conn: Any, job: Job, review_id: int) -> None:
    counters.set_evidence(
        conn,
        job.workspace_id,
        job.project_id,
        consumed_key(job.repo, job.number, review_id),
        {"consumed": True},
    )


def review_key(job: Job) -> tuple[str, int]:
    """(counter key, cap) of an address_review round (bot vs human/mention)."""
    if job.packet.get("source") == "bot":
        return _key("review", job), projectconfig.limits_of(job.config)[
            "review_attempts"
        ]
    return _key("review-human", job), MAX_HUMAN_REVIEW_ATTEMPTS


# ── claim ────────────────────────────────────────────────────────────────────


_CLAIM_CHARGES = {
    "ci_fix": "cifix",
    "conflict_fix": "conflictfix",
    "epic_finalize": "epicfinal",
    "address_issue_comment": "issuecomment",
    # f10f526: charged to the issue-comment counter, never stopped by its cap.
    "issue_mention": "issuecomment",
    "pre_review": "pre_review",
}

# The kinds whose claim posts a "working…" pending their settle must resolve.
CLAIM_STATUS_KINDS = frozenset({"ci_fix", "address_review"})
CLAIM_RERUN_LIVE = "a CI rerun sequence is live on this head"


def charged_key(job: Job) -> str | None:
    """The counter `on_claim` charges for this kind (None: none)."""
    if job.kind == "address_review":
        return review_key(job)[0]
    if job.kind == "epic_finalize":
        return epic_key(job)
    prefix = _CLAIM_CHARGES.get(job.kind)
    return _key(prefix, job) if prefix else None


def on_claim(conn: Any, job: Job, attempt_id: str) -> dict[str, Any]:
    """Charge counters and plan start-of-run projections. Returns what to
    remember on the claim event (the charged attempt, for a later refund)."""
    ws, pid = job.workspace_id, job.project_id
    plan = Plan(job, f"claim:{attempt_id}")
    remember: dict[str, Any] = {}
    kind = job.kind
    key = charged_key(job)
    if kind == "pre_review":
        from atc.flows import gates

        gates.record_pre_review_head(conn, job, before_charge=True)
    elif kind == "issue_mention":
        from atc.flows import issue_mention

        issue_mention.on_claim(conn, job)
    elif kind in ("authoring_turn", "setup_turn"):
        from atc.flows import authoring

        authoring.on_claim(conn, job)  # the session is `turn_running`
    if key is not None:
        remember["charged"] = counters.bump(conn, ws, pid, key)
    if kind == "pre_review":
        gates.record_pre_review_head(conn, job, before_charge=False)
    # Spec 037 FR-001: the claim's pending names the head the job was built
    # for, never the PR's current one (a legacy packet without a head keeps
    # the current head). FR-002: the claim event records that sha; a legacy
    # one is known only when the executor reads the head, which records it.
    built = str(job.packet.get("head_sha") or "")
    landed = {"claim_attempt": "" if built else attempt_id}
    if kind in CLAIM_STATUS_KINDS and built:
        remember["status_sha"] = built
    if kind == "ci_fix":
        plan.status("ci_fix", "pending", "working…", sha=built, **landed)
    elif kind == "pre_review":
        plan.status(
            "pre_review",
            "pending",
            "pre-reviewing…",
            sha=str((job.packet.get("pr") or {}).get("head_sha") or ""),
        )
    elif kind == "pr_review":
        plan.status(
            "pr_review",
            "pending",
            "reviewing…",
            sha=str((job.packet.get("pr") or {}).get("head_sha") or ""),
        )
    elif kind == "address_review":
        _eyes(plan, job)
        plan.status("address_review", "pending", "working…", sha=built, **landed)
    elif kind == "issue_mention":
        _eyes(plan, job)
    elif kind == "apply_suggestion":
        plan.add(
            "reaction",
            "eyes",
            comment_id=int(job.packet.get("comment_id") or 0),
            comment_kind="review",
            content="eyes",
        )
    plan.flush(conn)
    return remember


def trigger_of(job: Job) -> tuple[int, str] | None:
    """The comment an address_review round reacts on (the core reacted on the
    trigger comment; a formal review has none)."""
    comment = job.packet.get("trigger_comment_id")
    if comment:
        kind = "review" if job.packet.get("comment_kind") == "review" else "issue"
        return int(comment), kind
    return None


def _eyes(plan: Plan, job: Job) -> None:
    trigger = trigger_of(job)
    if trigger:
        plan.add(
            "reaction",
            "eyes",
            comment_id=trigger[0],
            comment_kind=trigger[1],
            content="eyes",
        )


# ── settle ───────────────────────────────────────────────────────────────────


def settle(
    conn: Any,
    job: Job,
    attempt_id: str,
    outcome: str,
    detail: Mapping[str, Any],
    job_state: str,
    *,
    charged: int | None = None,
) -> tuple[str, str | None]:
    """The job's final state and note for a terminal report. `job_state` is
    the protocol's answer (`LeaseStore.finish`); a requeue is left alone —
    the job is not over — unless it is a provider login fault or a turn."""
    from atc.flows import autop_blocker, credential_recovery, credentials, provider_auth

    recovering = job.kind == "implement" and isinstance(
        job.packet.get("recover"), Mapping
    )
    # A recovery runs no agent (D78): only a job run can be a login fault.
    fault = None if recovering else provider_auth.fault(detail)
    if job_state == "queued" and outcome == "failed" and fault is not None:
        # A retryable login fault is still the runner's, not the work's: it
        # is settled here, never left to the lease's own retry (FR-014).
        job_state = "failed"
    if job.kind in ("authoring_turn", "setup_turn"):
        # Every ending of a turn settles its session, a lease retry too
        # (S3.6, FR-019).
        return _turn_ending(
            conn, job, attempt_id, outcome, detail, job_state, fault, charged
        )
    if job_state not in TERMINAL_JOB_STATES:
        return job_state, None
    plan = Plan(job, f"settle:{attempt_id}")
    if job_state == "cancelled" or detail.get("cancelled"):
        # An abandon reaches here only for the claim's status (spec 037
        # S1.3); it never handed a recovery off.
        if recovering and outcome != "abandoned":
            # An operator stopped the exact-SHA recovery: a human decides
            # next, never a fresh agent (core 5885ecf, D78).
            credential_recovery.hand_off(plan, job, "cancelled by the operator")
            credential_recovery.handed_off(
                conn, job.workspace_id, job.project_id, job.repo, job.number
            )
        _resolve_claim_status(
            conn, plan, job, attempt_id, "cancelled", "cancelled by operator", detail
        )
        note = plan.settle_note("cancelled by operator")
        plan.flush(conn)
        return "cancelled", note
    if outcome == "abandoned":
        # Only an abandon that used the last attempt reaches here.
        state, note = _abandons_exhausted(plan, job, detail)
        provider_auth.clear(conn, job)  # FR-018: a non-fault ending
        _resolve_claim_status(conn, plan, job, attempt_id, state, note, detail)
        note = plan.settle_note(note)
        plan.flush(conn)
        return state, note
    if fault is not None:
        # Spec 029 US4: the runner's login, not the work — no charge, no
        # verdict, no card move; the same work waits for a working runner.
        fault = provider_auth.attributed(conn, job.workspace_id, attempt_id, fault)
        state, note = provider_auth.settle(conn, plan, job, detail, charged, fault)
        if job.kind == "implement":
            credential_recovery.observe(conn, job, attempt_id, detail, "", state)
        if state in TERMINAL_JOB_STATES:
            _resolve_claim_status(conn, plan, job, attempt_id, state, note, detail)
        note = plan.settle_note(note)
        plan.flush(conn)
        return state, note
    handler = SETTLERS.get(job.kind)
    which, text = credentials.cause(detail)
    if which == credentials.CREDENTIAL_INVALID:
        # f597b8d: before any flow tail — no charge, no hand-off, no card move.
        state, note = credentials.settle_invalid(conn, plan, job, text, charged)
    elif autop_blocker.classify(job, detail):
        state, note = autop_blocker.park(conn, plan, job, detail, charged)
    elif handler is None:
        state, note = job_state, None
    else:
        if which == credentials.AUTH_FAILED:
            credentials.record(conn, job, which, text)  # fb0ed26: one per org
        # The interpreter must scrub its complete terminal report before the
        # lease store persists it; established flow settlers retain a copy.
        handled = detail if job.kind == "comment_interpret" else dict(detail)
        state, note = handler(conn, plan, job, outcome, handled, charged)
        credentials.clear_on_proof(conn, job, detail)
    if job.kind == "implement":
        # The exact-SHA recovery record follows every implement ending.
        credential_recovery.observe(conn, job, attempt_id, detail, which, state)
    provider_auth.clear(conn, job)  # spec 029 FR-018: faults are consecutive
    if state in TERMINAL_JOB_STATES and state != "cancelled":
        state, note = _unhandled(conn, plan, job, outcome, detail, state, note)
    if state in TERMINAL_JOB_STATES:
        _resolve_claim_status(conn, plan, job, attempt_id, state, note, detail)
    note = plan.settle_note(note)
    plan.flush(conn)
    return state, note


def _turn_ending(
    conn: Any,
    job: Job,
    attempt_id: str,
    outcome: str,
    detail: Mapping[str, Any],
    job_state: str,
    fault: Any,
    charged: int | None,
) -> tuple[str, str | None]:
    """A turn's settle (control spec 042 S3.6, FR-019, R042-7): it always
    ends the job, so the person can send the next message or retry this one
    — a retryable failure or an abandon is never the lease's requeue, a
    login fault never a copy that waits (spec 029 FR-017). A login fault and
    an invalid credential are recorded as for any job, then fail the turn
    like any other failure: one `plane` line, `open` while the message has
    attempts left, `failed` once they are used."""
    from atc.flows import authoring, credentials, provider_auth

    if job_state == "cancelled" or detail.get("cancelled"):
        provider_auth.clear(conn, job)  # FR-018: a non-fault ending
        return authoring.fail_turn(
            conn, job, "The turn was cancelled.", exhausted=False, cancelled=True
        )
    if outcome == "abandoned":
        provider_auth.clear(conn, job)
        why = detail.get("reason") or "no runner could take it"
        return authoring.fail_turn(
            conn,
            job,
            f"The turn was abandoned: {why}",
            exhausted=authoring.exhausted(conn, job),
        )
    if fault is not None:
        fault = provider_auth.attributed(conn, job.workspace_id, attempt_id, fault)
        return authoring.fail_turn(
            conn,
            job,
            f"The turn failed: the provider login failed on runner "
            f"{fault.runner} ({fault.runtime})",
            exhausted=authoring.exhausted(conn, job),
        )
    which, text = credentials.cause(detail)
    if which == credentials.CREDENTIAL_INVALID:
        plan = Plan(job, f"settle:{attempt_id}")
        credentials.settle_invalid(conn, plan, job, text, charged)  # the incident
        plan.flush(conn)
        return authoring.fail_turn(
            conn,
            job,
            f"The turn failed: {credentials.CREDENTIAL_INVALID} — {text}",
            exhausted=authoring.exhausted(conn, job),
        )
    if which == credentials.AUTH_FAILED:
        credentials.record(conn, job, which, text)  # fb0ed26: one per org
    provider_auth.clear(conn, job)
    plan = Plan(job, f"settle:{attempt_id}")
    return SETTLERS[job.kind](conn, plan, job, outcome, dict(detail), charged)


def _resolve_claim_status(
    conn: Any,
    plan: Plan,
    job: Job,
    attempt_id: str,
    state: str,
    note: str | None,
    detail: Mapping[str, Any],
) -> None:
    """Spec 037 US1: the claim's pending on the built head never outlives its
    job. A status of this kind without a sha that the report saw on the built
    head (or that names no head) is pinned to it: the PR may move before the
    action runs. Unless the settle then posts this kind's context on the
    built head, the built head gets the job's ending (FR-004: `failure`, or
    `error` when skipped) — a submitted fix's own success when it landed on
    another head (FR-005), state and description. A legacy packet without a
    head keeps its exits on the current head and ends the pending wherever
    each of the job's claims (`attempt_id`'s and every earlier one: an
    abandoned attempt settles nothing) put it with the last of them (or the
    job's ending when it posts none)."""
    if job.kind not in CLAIM_STATUS_KINDS:
        return
    built = str(job.packet.get("head_sha") or "")
    own = [
        i
        for i, item in enumerate(plan.items)
        if item.kind == "status" and item.payload.get("kind") == job.kind
    ]
    ending = "error" if state == "skipped" else "failure"
    if not built:
        if attempt_id:
            # Its own statuses may land elsewhere (a pushed fix's head): the
            # head the claim recorded gets the last of them unless one named
            # it already; with none, the job's ending.
            posted = [plan.items[i].payload for i in own]
            if posted:
                ending, note = posted[-1]["state"], posted[-1]["description"]
            covered = [p.get("sha", "") for p in posted if p.get("sha")]
            for claimed in _claimed_attempts(conn, job, attempt_id):
                _claim_ending(
                    plan,
                    job,
                    ending,
                    note or state,
                    claim_head=claimed,
                    claim_covered=covered,
                )
        return
    current = detail.get("remote_head_after") or detail.get("remote_head_before")
    if not current or str(current).lower() == built.lower():
        for i in own:
            item = plan.items[i]
            if not item.payload.get("sha"):
                payload = {**item.payload, "sha": built}
                plan.items[i] = dataclasses.replace(item, payload=payload)
    posted = [plan.items[i].payload for i in own]
    if any(str(p.get("sha") or "").lower() == built.lower() for p in posted):
        return
    pushed = [p for p in posted if p.get("sha") and p["state"] in _ENDED]
    if pushed:
        # FR-005: an outcome on a pushed head ends the built head alike.
        ending, note = pushed[-1]["state"], pushed[-1]["description"]
    elif posted and posted[-1]["state"] == "success":
        ending, note = "success", posted[-1]["description"]
    _claim_ending(plan, job, ending, note or state, sha=built)


_ENDED = frozenset({"success", "failure", "error"})


def _claimed_attempts(conn: Any, job: Job, attempt_id: str) -> list[str]:
    """Every attempt that claimed `job`, oldest first (`attempt_id` too)."""
    rows = conn.execute(
        "SELECT id FROM attempts WHERE workspace_id = %s AND job_id = %s "
        "ORDER BY ordinal",
        (job.workspace_id, job.id),
    ).fetchall()
    found = [str(r["id"]) for r in rows]
    return found if attempt_id in found else [*found, attempt_id]


def _claim_ending(plan: Plan, job: Job, ending: str, note: str, **where: Any) -> None:
    """Spec 020 SC-002: a green never hides a rerun sequence live on its head
    (`ci_rerun.status_fence`). While one is, a `ci_fix` claim's green ending
    is posted as `error` instead, so the pending still ends (spec 037 SC-001)
    — the head is one the job's fix already left — and a red ending, which
    cannot hide one, posts as is."""
    if job.kind == "ci_fix" and ending == "success":
        fenced = {"state": "error", "description": f"{note}; {CLAIM_RERUN_LIVE}"[:140]}
        where.update(rerun_fence={}, rerun_fenced=fenced)
    plan.status(job.kind, ending, note, **where)


ISSUE_KINDS = frozenset(
    {"implement", "epic_finalize", "address_issue_comment", "issue_mention"}
)


def _crashed(outcome: str, detail: Mapping[str, Any]) -> bool:
    """The runner worker's report for an exception that escaped the executor
    (`worker.py`: `failed {"error": <type name>}` and nothing else). Every
    handled ending carries a run, a note or a typed refusal instead. `posted`
    is the plane's own addition for review kinds (`verdicts.process`)."""
    return (
        outcome == "failed"
        and set(detail) - {"posted"} == {"error"}
        and isinstance(detail["error"], str)
    )


def _unhandled(
    conn: Any,
    plan: Plan,
    job: Job,
    outcome: str,
    detail: Mapping[str, Any],
    state: str,
    note: str | None,
) -> tuple[str, str | None]:
    """dispatcher.py `_finish_unhandled_job_exception` (core 26704e1, #396).

    Flows charge their own counters before the agent; a crash on a setup path
    before that accounting re-dispatched from zero on every sweep, spending
    turns without a stop condition. A separate consecutive-crash counter per
    job target gives an unknown crash class one, at the core's
    configured fix-attempt cap, without touching the flow's own retry policy (the
    flow's settle has already run). Any handled terminal report clears the
    sequence, as the core's successful queue return did."""
    if not job.repo or job.number <= 0:
        return state, note  # no target to count against or hand off (noop)
    ws, pid = job.workspace_id, job.project_id
    key = f"{job.kind}:{job.repo}#{job.number}:unhandled"
    if not _crashed(outcome, detail):
        counters.reset(conn, ws, pid, key)
        return state, note
    attempt = counters.bump(conn, ws, pid, key)
    error = str(detail["error"])[:120]
    if attempt < projectconfig.limits_of(job.config)["fix_attempts"]:
        return state, note or f"crashed: {error}"
    # Reset with the planned hand-off, in this transaction: the outbox lands
    # the label (the stop signal), so a later crash starts a new sequence.
    counters.reset(conn, ws, pid, key)
    plan.escalate(
        "issue" if job.kind in ISSUE_KINDS else "pr",
        "unhandled-job-crash",
        f"Autop stopped after {attempt} consecutive unhandled job errors. Last "
        f"runner error: {error}. Remove the needs-human label only after the "
        "underlying runner/setup failure is fixed.",
    )
    return "needs_human", "unhandled job error cap — needs a human"


def _abandons_exhausted(plan: Plan, job: Job, detail: Mapping[str, Any]):
    """The core's transient-worktree-contention hand-off (dispatcher.py 905-958):
    a job whose every attempt found its worktree held by another job on the
    runner needs a human to look at the holder; any other effect-free hand-back
    (no clone, cancelled) simply ends exhausted."""
    reason = str(detail.get("reason") or "")
    if "in use by another job" not in reason and "busy" not in reason:
        return "exhausted", reason[:120] or "no runner could take the job"
    plan.escalate(
        "issue" if job.kind in ISSUE_KINDS else "pr",
        "transient-worktree-contention",
        "Autop retried a transient worktree contention, but the checkout remained "
        "busy. Inspect the job holding the worktree, then remove the needs-human "
        "label to resume.",
        designated_reviewer=True,
    )
    return "needs_human", "transient worktree contention exhausted"


FIX_SUBMITTED = "fix submitted; CI unverified"
_COMMIT_SHA = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?")
_STOPPED = ("cancelled", "error_max_turns")  # classified by `finish_run`


def fix_head(run: Mapping[str, Any], detail: Mapping[str, Any]) -> str:
    """The PR head a ci_fix run provably published, or "".

    Rederived here from the report's facts (control spec 005, FR-008), never
    read from its `progress` or `status`: the CLI ended successfully (an
    actual `true`) and the PR's remote head moved from one full commit SHA to
    another that is exactly the run's final commit. A report without those
    heads (a legacy runner), an unchanged or unknown head, or a local-only
    commit proves nothing."""
    heads = [
        detail.get(key)
        for key in ("remote_head_before", "remote_head_after", "final_sha")
    ]
    if run.get("ok") is not True or run.get("subtype") in _STOPPED:
        return ""
    if not all(isinstance(h, str) and _COMMIT_SHA.fullmatch(h) for h in heads):
        return ""
    before, after, final = heads
    return after if after != before and after == final else ""


def ci_classification(detail: Mapping[str, Any], given: Any) -> dict[str, Any] | None:
    """A report's accepted `ci_failure` (control spec 020), or None when the
    report settles as it would without one (FR-020): a non-code
    classification counts only when valid and from a run that ended
    successfully without moving the PR's remote head off `given`."""
    run = _run(detail)
    verdict = ci_rerun.validate(detail.get("ci_failure"))
    heads = (detail.get("remote_head_before"), detail.get("remote_head_after"))
    if (
        verdict
        and run.get("ok") is True
        and run.get("subtype") not in _STOPPED
        and all(isinstance(h, str) and _COMMIT_SHA.fullmatch(h) for h in heads)
        and heads[0] == heads[1] == given
    ):
        return verdict
    return None


CI_FIX_SUPERSEDED_NOTE = "PR head moved before the fix ran; superseded"


def _ci_fix(conn, plan: Plan, job: Job, outcome, detail, charged):
    run = _run(detail)
    if not run and outcome != "succeeded":
        state, note = _reported(outcome, detail, job)
        if "ci_failure" in detail:
            # No run ended successfully: the classification is ignored (US2-S8).
            note = "; ".join(filter(None, (note, "classification ignored")))
        return state, note
    head = fix_head(run, detail)
    built = str(job.packet.get("head_sha") or "").lower()
    before = str(detail.get("remote_head_before") or "").lower()
    if not head and built and before and before != built:
        # C51 (runner#45): the PR moved on before this fix started; its
        # failure belongs to a superseded head. Posting "no published fix"
        # would land a false failure on the new, possibly green head, and the
        # attempt fixed nothing, so its charge is refunded.
        if charged:
            counters.refund(
                conn, job.workspace_id, job.project_id, _key("cifix", job), int(charged)
            )
        # Spec 037 FR-003: the claim's pending on the built head ends `error`,
        # naming the head that superseded it; the new head gets nothing.
        superseded = f"{CI_FIX_SUPERSEDED_NOTE} by {before[:7]}"
        plan.status("ci_fix", "error", superseded, sha=str(job.packet["head_sha"]))
        return "skipped", CI_FIX_SUPERSEDED_NOTE
    if head:
        # The only reset: a submitted fix. Whether CI passes on it is for the
        # PR's own checks to say — a push never makes this status "green".
        counters.reset(conn, job.workspace_id, job.project_id, _key("cifix", job))
        plan.status("ci_fix", "success", FIX_SUBMITTED, sha=head)
        if "ci_failure" in detail:
            # A moved head makes any classification moot (spec 020, US2-S8).
            return "succeeded", f"{FIX_SUBMITTED}; classification ignored"
        return "succeeded", FIX_SUBMITTED
    if "ci_failure" in detail:
        # The classified head is the one this job was built for (the rerun's).
        verdict = ci_classification(detail, job.packet.get("head_sha"))
        if verdict:
            live = str(detail.get(ci_rerun.LIVE_HEAD) or "")
            return ci_rerun.settle(conn, plan, job, verdict, charged, live)
        state, note = _ci_unfixed(conn, plan, job, run, detail)
        return state, f"{note}; classification ignored"
    return _ci_unfixed(conn, plan, job, run, detail)


def _ci_unfixed(conn, plan: Plan, job: Job, run, detail) -> tuple[str, str]:
    # Every failure status carries no sha: it lands on the PR's current head,
    # never on a commit only the runner saw. The charge stays.
    if run.get("subtype") != "cancelled":
        record_last_run(conn, job, _key("cifix", job), run, detail)
    if run.get("ok") is not False and run.get("subtype") not in _STOPPED:
        # A success nothing proves is a failed attempt, in the plane's words.
        after = detail.get("remote_head_after")
        same = bool(after) and after == detail.get("remote_head_before")
        reason = "no published fix" if same else "publication unverified"
        plan.status("ci_fix", "failure", reason)
        return "failed", reason
    # Described by the classified ending, never by a stopped run's own prose.
    state, note = finish_run(run | {"ok": False}, cap=job.cap)
    plan.status("ci_fix", "failure", note or "no fix")
    return state, note


def _conflict_fix(conn, plan: Plan, job: Job, outcome, detail, charged):
    run = _run(detail)
    if not run:
        return _reported(outcome, detail, job)
    if detail.get("progress"):
        counters.reset(conn, job.workspace_id, job.project_id, _key("conflictfix", job))
    elif run.get("subtype") != "cancelled":
        record_last_run(conn, job, _key("conflictfix", job), run, detail)
    return finish_run(run, cap=job.cap)


def _issue_comment(conn, plan: Plan, job: Job, outcome, detail, charged):
    run = _run(detail)
    if not run:
        return _reported(outcome, detail, job)
    if run.get("ok"):
        from atc.flows import scope_handoff

        counters.reset(
            conn, job.workspace_id, job.project_id, _key("issuecomment", job)
        )
        # Spec 072: a changed issue body reaches the issue's open PR.
        scope_handoff.settle(plan, job)
    return finish_run(run, cap=job.cap)


def _apply_suggestion(conn, plan: Plan, job: Job, outcome, detail, charged):
    comment = int(job.packet.get("comment_id") or 0)
    plan.add(
        "unreact",
        "unreact-eyes",
        comment_id=comment,
        comment_kind="review",
        content="eyes",
    )
    applied = bool(detail.get("applied"))
    plan.add(
        "reaction",
        "final-reaction",
        comment_id=comment,
        comment_kind="review",
        content=str(detail.get("reaction") or ("rocket" if applied else "confused")),
    )
    reason = str(detail.get("reason") or "")[:120]
    if detail.get("skipped"):
        return "skipped", reason
    return ("succeeded" if applied else "failed"), (
        reason or ("applied" if applied else "")
    )


def _epic_finalize(conn, plan: Plan, job: Job, outcome, detail, charged):
    run = _run(detail)
    if not run:
        return _reported(outcome, detail, job)
    pr = detail.get("pr")
    if run.get("ok") is True and run.get("subtype") == "epic_findings" and not pr:
        from atc.flows import epic_findings

        return epic_findings.settle(conn, plan, job, detail, charged)
    if run.get("ok") and pr:
        from atc.flows import deploy_gate

        # Spec 300 / D94: a PR opened past open human-task blockers gets
        # its pending gate first — record in this settle transaction, the
        # status and the one comment ahead of the label that makes it
        # automergeable. No blockers: nothing (FR-004).
        plan.items.extend(
            deploy_gate.reconcile(
                conn,
                job.workspace_id,
                job.project_id,
                repo_id=job.repo_id,
                repo=job.repo,
                pr=int(pr),
                epic=job.number,
                refs=[str(r) for r in job.packet.get("deploy_blockers") or []],
                dedup=f"job:{job.id}:deploy-gate",
            )
        )
        # publish_pr_for_review (label before ready), then the scheduler's
        # card move to Ready for Review after a successful finalize.
        plan.add("label", "label", int(pr), labels=["autop"])
        published(plan, job, int(pr))
        single_release(conn, job)
    if run.get("ok"):
        counters.reset(conn, job.workspace_id, job.project_id, epic_key(job))
    elif run.get("subtype") != "cancelled":
        # The retry cap's escalation quotes this: the job note keeps only 120
        # characters, which admin#93's cap comment showed as no reason at all.
        record_last_failure(
            conn,
            job.workspace_id,
            job.project_id,
            epic_key(job),
            str(run.get("result") or ""),
            str(detail.get("preserved_branch") or run.get("preserved_branch") or ""),
        )
    return finish_run(run, cap=job.cap)


LAST_FAILURE_MAX_CHARS = 500


def record_last_failure(
    conn,
    workspace_id: str,
    project_id: str,
    key: str,
    result: str,
    preserved: str | None = None,
) -> None:
    """Keep a bounded runner failure on its workspace-scoped attempt counter."""
    text = " ".join(redact_text(str(result or "")).split())[:LAST_FAILURE_MAX_CHARS]
    ref = " ".join(redact_text(str(preserved or "")).split())[:LAST_FAILURE_MAX_CHARS]
    evidence = counters.evidence(conn, workspace_id, project_id, key)
    evidence.pop("last_failure", None)
    evidence.pop("preserved_branch", None)
    if text:
        evidence["last_failure"] = text
    if ref:
        evidence["preserved_branch"] = ref
    counters.set_evidence(
        conn,
        workspace_id,
        project_id,
        key,
        evidence,
    )


def last_failure(conn, workspace_id: str, project_id: str, key: str) -> tuple[str, str]:
    value = counters.evidence(conn, workspace_id, project_id, key)
    return (
        str(value.get("last_failure") or ""),
        str(value.get("preserved_branch") or ""),
    )


def record_last_run(conn, job: Job, key: str, run, detail) -> None:
    record_last_failure(
        conn,
        job.workspace_id,
        job.project_id,
        key,
        str(run.get("result") or run.get("headline") or ""),
        str(detail.get("preserved_branch") or run.get("preserved_branch") or ""),
    )


def single_release(conn, job: Job) -> None:
    """Spec 023 US2: a single-repository finalize's release PR opened. That
    release never reaches the coordinated release flow, so its one-member
    set is recorded for the sweep's post-release analysis."""
    branch = job.packet.get("branch")
    if job.kind != "epic_finalize" or "epic_repo_id" in job.packet or not branch:
        return
    from atc.flows import human_followup_jobs

    human_followup_jobs.expect_single(
        conn,
        job.workspace_id,
        job.project_id,
        epic_repo=job.repo,
        number=job.number,
        branch=str(branch),
    )


def published(plan: Plan, job: Job, pr: int) -> None:
    """A finalize's release PR is ready: the native link (spec 007), ready
    for review, the epic's card to Ready for Review. A release apart from the
    epic (spec 012) gets no native link (it is a closing reference): its
    qualified `Closes owner/repo#N`, or the plane's close once every release
    merged, ties it to the epic, so its card move names the release PR."""
    if not job.releases_apart:
        plan.add("link_issue_pr", "link", pr, issue=job.number)
    plan.add("ready", "ready", pr)
    extra = (
        {"release_pr": {"repo": job.repo, "number": pr}} if job.releases_apart else {}
    )
    plan.add(
        "card",
        "card",
        job.number,
        at_repo=job.issue_repo_id,
        to="Ready for Review",
        **{"from": []},
        **extra,
    )
    if job.kind == "epic_finalize" and job.packet.get("closes") is False:
        # One of several releases says `Part of <epic>`, never a closing
        # keyword, so GitHub's "Linked pull requests" on the epic's card
        # stays empty: put the release PR on the board as its own item
        # instead. Deduplicated per PR, not per job, so a reconcile or a
        # later finalize of the same PR plans nothing new. Single-release
        # epics close via `Closes`, which links natively; nothing here.
        plan.items.append(
            outbox.Planned(
                kind="board_item",
                dedup=f"release-board:{job.repo_id}#{int(pr)}",
                repo_id=job.repo_id,
                number=int(pr),
                payload={"to": "Ready for Review"},
            )
        )


def _address_review(conn, plan: Plan, job: Job, outcome, detail, charged):
    from atc.flows import outcomes_pr

    return outcomes_pr.address_review(conn, plan, job, outcome, detail, charged)


def _pre_review(conn, plan: Plan, job: Job, outcome, detail, charged):
    from atc.flows import outcomes_pr

    settled = outcomes_pr.pre_review(conn, plan, job, outcome, detail, charged)
    block = (
        detail.get("pre_review")
        if isinstance(detail.get("pre_review"), Mapping)
        else {}
    )
    fix = block.get("fix") if isinstance(block.get("fix"), Mapping) else {}
    key = _key("pre_review", job)
    counted = counters.get(conn, job.workspace_id, job.project_id, key) > 0
    if fix and counted and settled[1] != outcomes_pr.PRE_REVIEW_REPAIRED_NOTE:
        run = _run(block)
        if run.get("subtype") != "cancelled":
            record_last_run(conn, job, key, run, block)
    elif (
        block.get("result") not in {"verdict", "cancelled"}
        and settled[0] == "failed"
        and counted
    ):
        record_last_failure(
            conn, job.workspace_id, job.project_id, key, str(settled[1] or "")
        )
    return settled


def _pr_review(conn, plan: Plan, job: Job, outcome, detail, charged):
    from atc.flows import outcomes_pr

    return outcomes_pr.pr_review(conn, plan, job, outcome, detail, charged)


def _retro(conn, plan: Plan, job: Job, outcome, detail, charged):
    """File the analyst's proposals — into the project's control repo only
    (D41). The runner already refused other repos; the plane re-checks, never
    trusting the report, and files each fingerprint once per workspace."""
    run = _run(detail)
    if not run:
        return _reported(outcome, detail, job)
    allowed = {str(r).lower() for r in job.packet.get("allowed_repos") or []}
    for proposal in detail.get("proposals") or []:
        if not isinstance(proposal, Mapping):
            continue
        repo = str(proposal.get("repo") or "")
        fp = str(proposal.get("fingerprint") or "")
        if repo.lower() not in allowed or not fp or not proposal.get("title"):
            continue
        plan.items.append(
            outbox.Planned(
                kind="retro_file",
                dedup=f"retro-proposal:{job.project_id}:{fp}",
                repo_id=None,
                number=None,
                payload={
                    "repo": repo,
                    "title": str(proposal["title"])[:256],
                    "body": str(proposal.get("body") or ""),
                    "fingerprint": fp,
                },
            )
        )
    if run.get("ok"):
        return "succeeded", f"{len(detail.get('proposals') or [])} proposal(s)"
    return "failed", str(detail.get("note") or run.get("headline") or "")[:4000]


def _human_followups(conn, plan: Plan, job: Job, outcome, detail, charged):
    from atc.flows import human_followup_results

    return human_followup_results.settle(conn, plan, job, outcome, detail, charged)


def _implement(conn, plan: Plan, job: Job, outcome, detail, charged):
    from atc.flows import outcomes_implement

    return outcomes_implement.settle(conn, plan, job, outcome, detail)


def _issue_mention(conn, plan: Plan, job: Job, outcome, detail, charged):
    from atc.flows import issue_mention

    return issue_mention.settle(conn, plan, job, outcome, detail, charged)


def _prepare_repo(conn, plan: Plan, job: Job, outcome, detail, charged):
    """A clone landed on the runner the job names: record the repo in that
    runner's inventory now, so work for it can be offered without waiting for
    the runner to re-register (spec prepare-repo.md). A failure changes
    nothing; the note carries the runner's reason. The merge itself lives in
    `RunnerStore.add_ready_repo` (atc.store.runners), which already owns
    `runner_capabilities` and the "policy ∩ reported" invariant. A clone the
    merge refuses (the policy changed while the job was queued) keeps the
    reported state, but the note says so: the console must not show a
    succeeded clone that work will never be routed to. A merged clone may
    be the last one of any active project reading the repository: one
    audit trigger per such project without an audit yet, and the audit's
    gated builder decides (spec 035 S2.1; it refuses until one runner holds
    every clone, and after the project's first audit)."""
    state, note = _reported(outcome, detail, job)
    runner_id = str(job.packet.get("runner_id") or "")
    if state == "succeeded" and runner_id and job.repo_id is not None:
        if not add_ready_repo(conn, job.workspace_id, runner_id, int(job.repo_id)):
            note = "clone succeeded but was not added to this runner's inventory"
        else:
            from atc.flows import audit

            for project_id in audit.pending_projects(
                conn, job.workspace_id, int(job.repo_id)
            ):
                plan.items.append(
                    outbox.Planned(
                        kind="enqueue",
                        dedup=f"audit-trigger:{job.id}:{project_id}",
                        payload={
                            "kind": "project_audit",
                            "trigger": "auto",
                            "project_id": project_id,
                        },
                    )
                )
    return state, note


def _reap_worktrees(conn, plan: Plan, job: Job, outcome, detail, charged):
    """Spec 306: keep the runner's bounded report on the job (`reap`)."""
    from atc.flows import reap

    return reap.settle(conn, job, outcome, detail)


def _project_audit(conn, plan: Plan, job: Job, outcome, detail, charged):
    from atc.flows import audit

    return audit.settle(conn, plan, job, outcome, detail)


def _authoring_turn(conn, plan: Plan, job: Job, outcome, detail, charged):
    from atc.flows import authoring

    return authoring.settle_turn(conn, plan, job, outcome, detail, charged)


def _review_arbitration(conn, plan: Plan, job: Job, outcome, detail, charged):
    from atc.flows import arbitration_outcome

    return arbitration_outcome.settle(conn, plan, job, outcome, detail, charged)


def _comment_interpret(conn, plan: Plan, job: Job, outcome, detail, charged):
    from atc.flows import comment_interpret

    return comment_interpret.settle(conn, job, outcome, detail)


SETTLERS = {
    "ci_fix": _ci_fix,
    "conflict_fix": _conflict_fix,
    "address_issue_comment": _issue_comment,
    "apply_suggestion": _apply_suggestion,
    "epic_finalize": _epic_finalize,
    "address_review": _address_review,
    "pre_review": _pre_review,
    "pr_review": _pr_review,
    "implement": _implement,
    "issue_mention": _issue_mention,
    "retro": _retro,
    "epic_human_followups": _human_followups,
    "prepare_repo": _prepare_repo,
    "reap_worktrees": _reap_worktrees,
    "project_audit": _project_audit,
    "authoring_turn": _authoring_turn,
    "setup_turn": _authoring_turn,
    "review_arbitration": _review_arbitration,
    "comment_interpret": _comment_interpret,
}


# ── store adapters (called inside the lease transactions) ────────────────────


def _job(conn: Any, workspace_id: str, row: Mapping[str, Any]) -> Job:
    repo = ""
    if row.get("repo_id") is not None:
        found = conn.execute(
            "SELECT full_name FROM github_repos WHERE id = %s", (row["repo_id"],)
        ).fetchone()
        repo = found["full_name"] if found else ""
    config = conn.execute(
        "SELECT config FROM projects WHERE workspace_id = %s AND id = %s",
        (workspace_id, row["project_id"]),
    ).fetchone()
    return Job(
        id=str(row["id"]),
        workspace_id=str(workspace_id),
        project_id=str(row["project_id"]),
        kind=str(row["kind"]),
        repo_id=int(row["repo_id"]) if row.get("repo_id") is not None else None,
        repo=repo,
        packet=dict(row.get("packet") or {}),
        config=dict((config or {}).get("config") or {}),
    )


def claim_hook(
    conn: Any, workspace_id: str, row: Mapping[str, Any], attempt_id: str
) -> dict[str, Any]:
    return on_claim(conn, _job(conn, workspace_id, row), attempt_id)


def cancel_hook(conn: Any, workspace_id: str, row: Mapping[str, Any]) -> None:
    """Spec 037 S1.3: a cancel that ends a job without a report — a queued job
    an earlier attempt claimed (then abandoned or lost, and requeued), or a
    lease that expired after the cancel request — resolves its claims'
    pendings. A job never claimed posted nothing."""
    from atc.flows import comment_recovery

    comment_recovery.wake(conn, workspace_id, str(row["id"]))
    if row["kind"] in ("authoring_turn", "setup_turn"):  # session returns to `open`
        from atc.flows import authoring

        authoring.fail_turn(
            conn,
            _job(conn, workspace_id, row),
            "The turn was cancelled.",
            exhausted=False,
            cancelled=True,
        )
        return
    if row["kind"] not in CLAIM_STATUS_KINDS:
        return
    claimed = conn.execute(
        "SELECT id FROM attempts WHERE workspace_id = %s AND job_id = %s "
        "ORDER BY ordinal DESC LIMIT 1",
        (workspace_id, row["id"]),
    ).fetchone()
    if claimed is None:
        return
    job = _job(conn, workspace_id, row)
    plan = Plan(job, "cancel")
    _resolve_claim_status(
        conn, plan, job, str(claimed["id"]), "cancelled", "cancelled by operator", {}
    )
    plan.flush(conn)


def settle_hook(
    conn: Any,
    workspace_id: str,
    row: Mapping[str, Any],
    attempt_id: str,
    outcome: str,
    detail: Mapping[str, Any],
    job_state: str,
) -> tuple[str, str | None]:
    from atc.flows import comment_recovery

    claimed = conn.execute(
        "SELECT detail FROM job_events WHERE workspace_id = %s AND attempt_id = %s "
        "AND sequence = 0",
        (workspace_id, attempt_id),
    ).fetchone()
    charged = (claimed["detail"] or {}).get("charged") if claimed else None
    result = settle(
        conn,
        _job(conn, workspace_id, row),
        attempt_id,
        outcome,
        detail,
        job_state,
        charged=charged,
    )
    if result[0] in TERMINAL_JOB_STATES:
        comment_recovery.wake(conn, workspace_id, str(row["id"]))
    return result
