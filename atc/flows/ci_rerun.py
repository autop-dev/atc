"""Non-code CI failures rerun with backoff (control spec 020).

A `ci_fix` runner may classify a red head as infrastructure or billing
instead of changing code. The plane keeps one rerun sequence per PR in
`retry_state` (key `cirerun:{repo}#{pr}`: `attempts` is the position, the
evidence names the head, the attempt and the sequence — the job that started
it, so a sequence restarted on the same head after a green run is a new one)
and plans a delayed
`rerun_failed_ci` row in the plane-actions outbox — the durable timer. The
action (`rerun`, registered in `atc.actions`) re-checks this record before
any request, so a reset (green head) or an advanced sequence makes a
planned row stale instead of replaying it.

The action (contracts/rerun.md §Action) re-reads the PR, its head, its
labels and the sequence first, so a superseded or stale row is a no-op,
never an escalation, and repeats those fences after the last read before
every request, the first included, since the runs listing may page for a
while and each target is read again; it checks
*Actions: write* only when a failed run is waiting, and escalates too when
the runs listing itself is forbidden. Each run it requested is saved on the
row and kept in every outcome, and the claim is confirmed after the fences'
reads, right before every request, so a retried row re-reads the runs and
never requests one twice. Each target is read again right before its request
(another actor may have rerun it meanwhile), and the request saves that
fresh attempt. A saved request whose run is still completed with failure at
that attempt was not applied (a 5xx, a lost answer): it is requested again on
the outbox's schedule (FR-012), since GitHub refuses to re-run a run that is
queued or in progress, so one that lands late cannot apply twice. Only a run
that no longer shows its attempt escalates as ambiguous. A refusal (403) is
saved before its escalation, so a retried escalation is still the permission
hand-off.
"""

from __future__ import annotations

import random
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from typing import Any

from atc.db import Rejected
from atc.github import pulls, repo_auth
from atc.github.client import GitHubError, GitHubUnavailable
from atc.redact import redact_text
from atc.store import actions as outbox
from atc.store import counters, intake

ACTION = "rerun_failed_ci"
MAX_CI_RERUNS = 6
BASE_DELAY_SECONDS = 300
JITTER_FRACTION = 0.1
CAUSES: dict[str, frozenset[str]] = {
    "infrastructure": frozenset(
        {"github_outage", "runner_unavailable", "network", "external_service"}
    ),
    "billing": frozenset({"spending_limit", "payment_failed"}),
}
EVIDENCE_LIMIT = 600
CHECKS_LIMIT = 20
CHECK_NAME_LIMIT = 120
BILLING_POLICY = "ci-billing-hold"
CAP_POLICY = "ci-rerun-cap"
UNAVAILABLE_POLICY = "ci-rerun-unavailable"
AMBIGUOUS_POLICY = "ci-rerun-ambiguous"
FAILED_POLICY = "ci-rerun-failed"
DECLARED_POLICY = "declared-ci-gate-missing"
DECLARED_MODE = "cancelled-declared-gate"
PENDING_NOTE = "CI rerun pending"
LIVE_HEAD = "plane_pr_head"  # the report fact `verify_report` adds


def key(repo: str, pr: int) -> str:
    """The sequence record's `retry_state.state_key` (project scope)."""
    return f"cirerun:{repo}#{int(pr)}"


def group(repo_id: int, pr: int) -> str:
    """The prefix of the rerun rows' `plane_actions.group_key` (the settle
    appends the head and the classifying job)."""
    return f"cirerun:{int(repo_id)}#{int(pr)}"


def sequence_matches(
    conn: Any,
    ws: str,
    pid: str,
    repo: str,
    pr: int,
    head: str,
    attempt: int,
    sequence: str = "",
) -> bool:
    """The durable sequence still names this head at this position: a green
    head (reset), a later classification (bump) or a sequence restarted on
    the same head (another `sequence`) makes the row stale."""
    k = key(repo, pr)
    record = counters.evidence(conn, ws, pid, k)
    return (
        counters.get(conn, ws, pid, k) == int(attempt)
        and record.get("head") == head
        and str(record.get("sequence") or "") == str(sequence or "")
    )


def validate(value: Any) -> dict[str, Any] | None:
    """A report's `ci_failure`, bounded and redacted again, or None when it
    is not an object of the vocabulary with a consistent cause and category
    (contracts/protocol.md)."""
    if not isinstance(value, dict):
        return None
    cause, category = value.get("cause"), value.get("category")
    if not isinstance(cause, str) or not isinstance(category, str):
        return None
    if category not in CAUSES.get(cause, ()):
        return None
    evidence = value.get("evidence")
    checks = value.get("checks")
    if not isinstance(evidence, str):
        return None
    if checks is None:
        checks = []
    if not isinstance(checks, list):
        return None
    return {
        "cause": cause,
        "category": category,
        "evidence": redact_text(evidence)[:EVIDENCE_LIMIT],
        "checks": [
            redact_text(name)[:CHECK_NAME_LIMIT]
            for name in checks[:CHECKS_LIMIT]
            if isinstance(name, str)
        ],
    }


def backoff_seconds(n: int, rand: Callable[[], float] = random.random) -> int:
    """The delay before rerun `n` (1-based): 5 min doubling, plus at most 10 %
    jitter."""
    base = BASE_DELAY_SECONDS * 2 ** (int(n) - 1)
    return base + int(rand() * JITTER_FRACTION * base)


def _holding(conn: Any, ws: str, pid: str, repo_id: Any, pr: int, head: str):
    """The rerun rows of this PR head that still wait or run while the durable
    sequence names them: a row a green run made stale (it will end as
    "stale schedule"), or an earlier sequence's row at the same position on
    this head, never holds the head's next fix."""
    return conn.execute(
        """
        SELECT a.id, a.group_key, a.job_id, a.state, a.attempts
        FROM plane_actions a
        JOIN github_repos g ON g.id = a.repo_id
        JOIN retry_state r ON r.workspace_id = a.workspace_id
         AND r.scope = a.project_id::text
         AND r.state_key = 'cirerun:' || g.full_name || '#' || a.number
         AND r.attempts::text = a.payload->>'attempt'
         AND r.evidence->>'head' = a.payload->>'head'
         AND COALESCE(r.evidence->>'sequence', '') =
             COALESCE(a.payload->>'sequence', '')
        WHERE a.workspace_id = %s AND a.project_id = %s AND a.kind = %s
          AND a.repo_id = %s AND a.number = %s AND a.payload->>'head' = %s
          AND a.state IN ('pending', 'running')
        """,
        (ws, pid, ACTION, repo_id, int(pr), head),
    ).fetchall()


def pending(conn: Any, ws: str, pid: str, repo_id: Any, pr: int, head: str) -> bool:
    """A rerun row for this PR head still waits or runs, and the durable
    sequence still names it (`_holding`)."""
    return bool(_holding(conn, ws, pid, repo_id, pr, head))


def hold(conn: Any, ws: str, pid: str, repo_id: Any, pr: int, head: str) -> bool:
    """FR-019's hold of a new `ci_fix` for this head (`pending`). SC-002: a
    holding row that already started (running, or back to pending for a
    retry) may have requested the run whose failure this is, and it never
    requests a saved run again, so that failure is replayed: an `enqueue` of
    the PR's `ci_fix` behind the row in its group runs once the row ends."""
    rows = _holding(conn, ws, pid, repo_id, pr, head)
    for row in rows:
        if row["state"] != "running" and not row["attempts"]:
            continue  # its listing is still ahead: it reruns this failure
        outbox.plan(
            conn,
            ws,
            pid,
            row["group_key"],
            [
                outbox.Planned(
                    "enqueue",
                    # One replay per started row, however many failures it held.
                    f"cirerun-replay:{row['id']}",
                    int(repo_id),
                    int(pr),
                    {"kind": "ci_fix", "repo_id": int(repo_id), "number": int(pr)},
                )
            ],
            job_id=str(row["job_id"]) if row["job_id"] else None,
        )
    return bool(rows)


def actions_write(conn: Any, ws: str, pid: str) -> bool:
    """The project organisation's live Autop ATC installation holds
    *Actions: write*; False on any missing row."""
    project = conn.execute(
        "SELECT account_id FROM projects WHERE workspace_id = %s AND id = %s",
        (ws, pid),
    ).fetchone()
    if project is None:
        return False
    inst = intake.live_installation(conn, "atc", int(project["account_id"]))
    if inst is None or inst.status != "active":
        return False
    row = conn.execute(
        "SELECT permissions->>'actions' AS actions FROM app_installations "
        "WHERE installation_id = %s",
        (inst.installation_id,),
    ).fetchone()
    return bool(row) and row["actions"] == "write"


def schedule_cancelled_gate(
    conn: Any,
    ws: str,
    pid: str,
    repo_id: int,
    repo: str,
    pr: int,
    head: str,
    gate: str,
    check: str,
    run_id: int,
    observation: str,
) -> str:
    """Schedule the first cancelled declared gate on a PR head.

    The existing rerun sequence is the durable one-per-head fence. A live row
    keeps waiting; a completed first request means a second cancellation and
    is handed off by the caller. Missing permission is likewise returned to
    the caller so it can use the declared-gate hand-off text.
    """
    k = key(repo, pr)
    # `counters.lock` cannot lock an absent row. Serialize the first insert as
    # well, or concurrent merge evaluations could bump to position two while
    # deduplicating onto the first action, making that action stale.
    conn.execute(
        "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
        (f"{ws}:{pid}:{k}:schedule",),
    )
    position = counters.lock(conn, ws, pid, k)
    record = counters.evidence(conn, ws, pid, k)
    if position and record.get("head") == head:
        same = record.get("observation") == observation
        return (
            "waiting"
            if pending(conn, ws, pid, repo_id, pr, head) or same
            else "exhausted"
        )
    dedup = f"cirerun:{repo_id}#{pr}:{head}:declared"
    prior = conn.execute(
        "SELECT payload->>'observation' AS observation FROM plane_actions "
        "WHERE workspace_id = %s AND dedup_key = %s",
        (ws, dedup),
    ).fetchone()
    if prior is not None:
        return "waiting" if prior["observation"] == observation else "exhausted"
    if position:
        counters.reset(conn, ws, pid, k)
    if not actions_write(conn, ws, pid):
        return "unavailable"
    attempt = counters.bump(conn, ws, pid, k)
    sequence = f"declared:{check}"
    counters.set_evidence(
        conn,
        ws,
        pid,
        k,
        {
            "head": head,
            "attempt": attempt,
            "category": DECLARED_MODE,
            "sequence": sequence,
            "gate": gate,
            "check": check,
            "run": int(run_id),
            "observation": observation,
        },
    )
    outbox.plan(
        conn,
        ws,
        pid,
        f"{group(repo_id, pr)}:{head}:declared",
        [
            outbox.Planned(
                ACTION,
                dedup,
                repo_id,
                pr,
                {
                    "head": head,
                    "attempt": attempt,
                    "category": DECLARED_MODE,
                    "sequence": sequence,
                    "mode": DECLARED_MODE,
                    "gate": gate,
                    "check": check,
                    "run": int(run_id),
                    "observation": observation,
                },
            )
        ],
    )
    return "scheduled"


def _inert(text: str) -> str:
    """Runner evidence as one inline code span: no mention, marker, tag or
    markup of it renders (the escalation evidence's shape)."""
    flat = " ".join(redact_text(text).split()).replace("`", "'")
    flat = flat.replace("<", "&lt;").replace("@", "&#64;")
    return f"`{flat}`" if flat else "none recorded"


def _minutes(seconds: int) -> int:
    # Whole minutes of the base delay: the jitter (under one base) never
    # shows in a note.
    base = BASE_DELAY_SECONDS
    if seconds < base:
        return max(1, int(seconds) // 60)
    while base * 2 <= seconds:
        base *= 2
    return base // 60


def marker(head: str, n: int, sequence: str = "") -> str:
    """The rerun comment's `comment_once` token; `sequence` (the classifying
    job) keeps a sequence restarted on the same head after a green run apart
    from the earlier one."""
    return f"<!-- autop-ci-rerun {' '.join(filter(None, (head[:12], str(n), sequence)))} -->"


def comment_body(
    verdict: dict[str, Any],
    n: int,
    delay_seconds: int,
    head: str,
    *,
    sequence: str = "",
) -> str:
    """The PR comment of a scheduled rerun (contracts/rerun.md §Settle 8)."""
    category = verdict["category"]
    checks = ", ".join(_inert(c) for c in verdict.get("checks") or []) or "not named"
    if n < MAX_CI_RERUNS:
        nxt = (
            f"If it stays red, the next rerun waits about "
            f"{_minutes(BASE_DELAY_SECONDS * 2**n)} min."
        )
    else:
        nxt = "This is the last rerun: if it stays red, a human takes over."
    return "\n".join(
        [
            "<!-- autop -->",
            marker(head, n, sequence),
            f"CI on `{head[:12]}` failed for a non-code reason: "
            f"`{verdict['cause']}` / `{category}`.",
            "",
            f"Evidence: {_inert(verdict.get('evidence') or '')}",
            f"Failing checks: {checks}",
            "",
            f"Autop is re-running the failed jobs in {_minutes(delay_seconds)} min "
            f"(rerun {n} of {MAX_CI_RERUNS}). {nxt} A green run or a new commit "
            "ends the sequence.",
        ]
    )


def _hand_off(category: str, evidence: str, what: str) -> str:
    return (
        f"CI failed for a non-code reason (`{category}`). Evidence: {evidence}. {what}"
    )


def verify_report(
    svc, workspace_id, runner_id, job_id, attempt_id, epoch, outcome, detail
):
    """Read the PR's live head outside settlement's transaction when a
    classification would supersede another head's sequence, and hand it to
    the settle as `LIVE_HEAD` (plane-owned: a runner's own value is dropped).
    A late report for an older head never resets the newer head's sequence.
    A failed read raises `GitHubUnavailable` (502): the runner retries the
    report instead of the settle handing it off (FR-016). A classification
    the settle would ignore reads nothing: it settles as before (FR-020)."""
    from atc.flows import outcomes
    from atc.github import pulls as gh_pulls
    from atc.store.leases import OUTCOMES, LeaseStore

    detail = {k: v for k, v in detail.items() if k != LIVE_HEAD}
    if "ci_failure" not in detail:
        return detail
    db = svc.database()
    leases = LeaseStore(db, workspace_id)
    with db.transaction() as conn:
        if (
            leases._terminal_replay(
                conn, job_id, attempt_id, epoch, runner_id, OUTCOMES[outcome]
            )
            is not None
        ):
            return detail
        job = leases._current(conn, job_id, attempt_id, epoch, runner_id)
        if job["kind"] != "ci_fix" or job.get("repo_id") is None:
            return detail
        head = str(job["packet"].get("head_sha") or "")
        pr = int(job["packet"].get("pr") or 0)
        if outcomes.ci_classification(detail, head) is None:
            return detail  # ignored: it settles as before (FR-020)
        repo = conn.execute(
            "SELECT full_name FROM github_repos WHERE id = %s", (job["repo_id"],)
        ).fetchone()
        project = conn.execute(
            "SELECT account_id FROM projects WHERE workspace_id = %s AND id = %s",
            (workspace_id, job["project_id"]),
        ).fetchone()
        if repo is None or project is None or not pr:
            return detail
        named = counters.evidence(
            conn, workspace_id, str(job["project_id"]), key(repo["full_name"], pr)
        ).get("head")
        if not named or named == head:
            return detail  # nothing to supersede
        installation = intake.live_installation(conn, "atc", project["account_id"])
    if installation is None or installation.status != "active":
        return detail
    try:
        token = repo_auth.installation_token(svc, "atc", installation.installation_id)
        pull = gh_pulls.pull(svc.github, token.token, repo["full_name"], pr)
    except (GitHubError, Rejected) as exc:
        raise GitHubUnavailable(getattr(exc, "status", 0), "the PR head") from exc
    live = (pull.get("head") or {}).get("sha")
    if not isinstance(live, str) or not live:
        raise GitHubUnavailable(0, "the PR head")
    return {**detail, LIVE_HEAD: live}


def settle(
    conn: Any,
    plan: Any,
    job: Any,
    verdict: dict[str, Any],
    charged: Any,
    live_head: str = "",
) -> tuple[str, str]:
    """A `ci_fix` report's accepted classification, in its terminal
    transaction (contracts/rerun.md §Settle): refund the code-fix charge,
    then escalate or schedule the head's next rerun. `live_head` is the PR
    head read before the transaction (`verify_report`): only it may supersede
    another head's sequence, and without it that case retries the report."""
    ws, pid, pr = job.workspace_id, job.project_id, job.number
    head = str(job.packet.get("head_sha") or "")
    category = verdict["category"]
    # The escalate action posts its reason as written: quote it inertly.
    evidence = _inert(verdict.get("evidence") or "")
    counters.refund(conn, ws, pid, f"cifix:{job.repo}#{pr}", charged)
    human = f"CI failure: {category} — needs a human"
    if verdict["cause"] == "billing":
        # SC-003: no rerun is ever requested for this head. Its live rows end
        # with this settle — a running one's claim lapses before its next
        # request — while the sequence record stays as it was.
        conn.execute(
            "UPDATE plane_actions SET state = 'skipped', "
            'result = result || \'{"note": "billing hold"}\'::jsonb, '
            "updated_at = CURRENT_TIMESTAMP WHERE workspace_id = %s "
            "AND project_id = %s AND kind = %s AND repo_id = %s AND number = %s "
            "AND payload->>'head' = %s AND state IN ('pending', 'running')",
            (ws, pid, ACTION, int(job.repo_id or 0), int(pr), head),
        )
        plan.escalate(
            "pr",
            BILLING_POLICY,
            _hand_off(
                category,
                evidence,
                "No rerun is scheduled; fix the organisation's Actions billing, "
                "then re-run the failed jobs or push, and remove `needs-human`.",
            ),
            designated_reviewer=True,
        )
        plan.status("ci_fix", "failure", f"billing: {category} — needs a human")
        return "needs_human", human
    if not actions_write(conn, ws, pid):
        plan.escalate(
            "pr",
            UNAVAILABLE_POLICY,
            unavailable_reason(category),
            designated_reviewer=True,
        )
        plan.status(
            "ci_fix", "failure", f"{category}: rerun unavailable — needs a human"
        )
        return "needs_human", human
    if pending(conn, ws, pid, job.repo_id, pr, head):
        return "succeeded", f"CI failure: {category}; rerun already scheduled"
    k = key(job.repo, pr)
    # The row stays locked from this read to the bump (constitution III): a
    # green reset either lands before the read, so the record is gone, or
    # waits, so no ended sequence's reruns join the next one (FR-007).
    counters.lock(conn, ws, pid, k)
    record = counters.evidence(conn, ws, pid, k)
    if record.get("head") and record.get("head") != head:
        if not live_head:
            # The PR's head was not read (the record moved since, or no
            # live installation): this head may be the current one, whose
            # idle sequence no later report restarts (FR-018), and FR-016
            # allows no hand-off here. The transaction rolls back and the
            # runner retries the report (502), which reads the head again.
            raise GitHubUnavailable(0, "the PR head")
        if live_head != head:
            # A late report for a head the PR left: the sequence and the rows
            # of the head that replaced it stay.
            plan.status("ci_fix", "failure", f"{category}: head superseded", sha=head)
            return "succeeded", f"CI failure: {category}; head superseded, no rerun"
        counters.reset(conn, ws, pid, k)  # a new commit starts fresh
        record = {}
    n = counters.bump(conn, ws, pid, k)
    # The job that started the sequence names it: every row and green status
    # of an earlier sequence on this head stays apart from this one.
    sequence = str(record.get("sequence") or "") if n > 1 else ""
    sequence = sequence or str(job.id)
    reruns = list(record.get("reruns") or [])
    if n > MAX_CI_RERUNS:
        plan.escalate(
            "pr",
            CAP_POLICY,
            _hand_off(
                category,
                evidence,
                f"Autop scheduled {MAX_CI_RERUNS} reruns of the failed jobs "
                f"({', '.join(reruns) or 'none recorded'}) and CI is still red. "
                "Re-run the failed jobs yourself when the cause is resolved, "
                "then remove `needs-human`, or push a new commit.",
            ),
            designated_reviewer=True,
        )
        plan.status(
            "ci_fix", "failure", f"{category}: rerun cap reached — needs a human"
        )
        return "needs_human", f"CI failure: {category} — rerun cap reached"
    delay = backoff_seconds(n)
    due = datetime.now(UTC) + timedelta(seconds=delay)
    counters.set_evidence(
        conn,
        ws,
        pid,
        k,
        {
            "head": head,
            "category": category,
            "attempt": n,
            "sequence": sequence,
            "reruns": [*reruns, due.isoformat(timespec="seconds")],
        },
    )
    plan.add(
        "comment_once",
        f"cirerun:{n}",
        token=marker(head, n, job.id),
        body=comment_body(verdict, n, delay, head, sequence=job.id),
    )
    m = _minutes(delay)
    plan.status(
        "ci_fix",
        "pending",
        f"{category}: rerun {n}/{MAX_CI_RERUNS} in {m} min",
        sha=head,  # the classified head, the one the rerun targets
        rerun_fence={"attempt": n, "sequence": sequence},
    )
    repo_id = int(job.repo_id or 0)
    # `pending` found no live row for this head and the sequence now names
    # only it: every waiting row of this PR is stale. Retire them, so none
    # revives when a restarted sequence reaches its attempt again.
    conn.execute(
        "UPDATE plane_actions SET state = 'skipped', "
        'result = result || \'{"note": "superseded schedule"}\'::jsonb, '
        "updated_at = CURRENT_TIMESTAMP WHERE workspace_id = %s "
        "AND project_id = %s AND kind = %s AND repo_id = %s AND number = %s "
        "AND state = 'pending'",
        (ws, pid, ACTION, repo_id, int(pr)),
    )
    outbox.plan(
        conn,
        ws,
        pid,
        # Per classifying job: a new head's (or a restarted sequence's) first
        # rerun never waits behind an earlier long-delayed row in group order.
        f"{group(repo_id, pr)}:{head}:{job.id}",
        [
            outbox.Planned(
                ACTION,
                # The job id: a sequence restarted on this head after a green
                # run must not collide with the earlier sequence's rows.
                f"cirerun:{repo_id}#{pr}:{head}:{n}:{job.id}",
                repo_id,
                pr,
                {
                    "head": head,
                    "attempt": n,
                    "category": category,
                    "sequence": sequence,
                },
            )
        ],
        job_id=job.id,
        delay_seconds=delay,
    )
    return "succeeded", f"CI failure: {category}; rerun {n}/{MAX_CI_RERUNS} in {m} min"


def unavailable_reason(category: str) -> str:
    """The `ci-rerun-unavailable` escalation: what is missing and what a
    human does about it."""
    return (
        f"CI failed for a non-code reason (`{category}`), but Autop cannot "
        "re-run the failed jobs: the organisation's Autop ATC installation "
        "lacks the *Actions: write* permission. An organisation owner should "
        "accept the Autop ATC App's permission request (Settings → GitHub "
        "Apps → Autop ATC → Configure). Meanwhile re-run the failed jobs "
        "yourself from the Actions tab, then remove `needs-human`."
    )


def ambiguous_reason(category: str, run_id: Any) -> str:
    """The `ci-rerun-ambiguous` escalation: a rerun request whose run no
    longer shows whether it was applied."""
    return (
        f"CI failed for a non-code reason (`{category}`). Autop asked GitHub to "
        f"re-run the failed jobs of workflow run {run_id}, but the run no longer "
        "shows whether the request was applied, so "
        "Autop will not ask again. Check that run in the Actions tab, re-run "
        "its failed jobs yourself if they were not re-run, then remove "
        "`needs-human`."
    )


def failed_reason(category: str, head: str, attempt: int) -> str:
    """The `ci-rerun-failed` escalation: a rerun row that failed for good."""
    return (
        f"CI failed for a non-code reason (`{category}`). Autop could not "
        f"re-run the failed jobs on `{head[:12]}` (rerun {attempt} of "
        f"{MAX_CI_RERUNS}): GitHub kept failing or refused the request, so no "
        "rerun ran and none is scheduled. Re-run the failed jobs yourself from "
        "the Actions tab once GitHub recovers, then remove `needs-human`, or "
        "push a new commit."
    )


def cancelled_gate_reason(a: outbox.Action) -> str:
    """The declared-gate hand-off after its one cancelled-workflow retry."""
    gate = str(a.payload.get("gate") or "declared")
    check = str(a.payload.get("check") or "unknown")
    head = str(a.payload.get("head") or "")
    return (
        f"declared CI gate `{gate}` (check `{check}`) was cancelled on "
        f"`{head[:12]}`; Autop could not complete its one automatic workflow "
        "re-run, so the base branch's declaration holds this PR until the check "
        "passes"
    )


def hand_off(a: outbox.Action) -> Callable[[Any], Any] | None:
    """`finish`'s hand-off of a `rerun_failed_ci` row that failed for good
    (its retries used up, a refusal other than 403, a crash; never a lapsed
    claim, FR-013): no rerun ran, so no workflow run ends the sequence and
    its pending status would hold the PR unnoticed (US1-S6, constitution
    III). In the finishing
    transaction, with the record locked, and only while the sequence still
    names the row — a green reset or a later classification makes the
    failure stale — the `Autop / ci-fix` status turns to failure and the PR
    is escalated. None for any other kind."""
    if a.kind != ACTION:
        return None

    def fenced(conn: Any) -> tuple[str, list[outbox.Planned]] | None:
        head, attempt = str(a.payload.get("head") or ""), a.payload.get("attempt")
        pr, repo_id = int(a.number or 0), int(a.repo_id or 0)
        repo = conn.execute(
            "SELECT full_name FROM github_repos WHERE id = %s", (repo_id,)
        ).fetchone()
        if not head or type(attempt) is not int or not pr or repo is None:
            return None
        ws, pid, name = a.workspace_id, a.project_id, repo["full_name"]
        counters.lock(conn, ws, pid, key(name, pr))
        if not sequence_matches(conn, ws, pid, name, pr, head, attempt, _sequence(a)):
            return None
        category = str(a.payload.get("category") or "")
        declared = a.payload.get("mode") == DECLARED_MODE
        status = {
            "kind": "ci_fix",
            "state": "failure",
            "description": f"{category}: rerun failed — needs a human"[:140],
            "sha": head,
        }
        escalation = {
            "entity": "pr",
            "policy_id": DECLARED_POLICY if declared else FAILED_POLICY,
            "reason": (
                cancelled_gate_reason(a)
                if declared
                else failed_reason(category, head, attempt)
            ),
            "designated_reviewer": True,
        }
        # Per position and classifying job, as `_escalate`'s hand-offs.
        dedup = f"{group(repo_id, pr)}:{head}:{attempt}:failed" + (
            f":{a.job_id}" if a.job_id else ""
        )
        planned = (
            []
            if declared
            else [
                # The best-effort status first: it lands even if the
                # escalation's own retries run out.
                outbox.Planned("status", f"{dedup}:status", repo_id, pr, status),
            ]
        )
        planned.append(outbox.Planned("escalate", dedup, repo_id, pr, escalation))
        return f"{group(repo_id, pr)}:failed", planned

    return fenced


@contextmanager
def status_fence(ctx: Any, a: outbox.Action) -> Iterator[str | None]:
    """SC-002: a rerun sequence's `Autop / ci-fix` status is fenced on the
    sequence when it executes, as the rows are — the pending one and the
    green one are in different groups. A pending status posts only while the
    sequence still names its head, position and sequence, so a delayed or
    retried one never overwrites the green that ended it; a green one only
    while no sequence is live on its head, so it never hides one restarted
    since. Yields the note that skips the status, or None; the caller posts
    inside the block. The fence and the post hold one advisory lock per PR
    sequence (constitution III): a status that passed its fence posts before
    a competing one is fenced, so a green that ended the sequence meanwhile
    lands after it, and a pending one fenced after that green is stale."""
    fence = a.payload.get("rerun_fence") or {}
    pr, head = int(a.number or 0), str(a.payload.get("sha") or "")
    ws, pid, k = a.workspace_id, a.project_id, key(ctx.repo, pr)
    with ctx.svc.database().transaction() as conn:
        conn.execute(
            "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
            (f"{ws}:{pid}:{k}:status",),
        )
        if a.payload.get("state") == "pending":
            attempt = int(fence.get("attempt") or 0)
            sequence = str(fence.get("sequence") or "")
            current = sequence_matches(
                conn, ws, pid, ctx.repo, pr, head, attempt, sequence
            )
            yield (
                None
                if current
                else "stale rerun status: the sequence ended or moved on"
            )
            return
        live = counters.get(conn, ws, pid, k) > 0
        on_head = counters.evidence(conn, ws, pid, k).get("head") == head
        yield "a rerun sequence is live on this head" if live and on_head else None


def _sequence(a: outbox.Action) -> str:
    return str(a.payload.get("sequence") or "")


def _fence(ctx: Any, a: outbox.Action, head: str, attempt: int) -> str | None:
    """FR-013's read-only fences: the note that ends the action, or None
    while the PR is open on `head` without `needs-human` and the sequence
    still names this row."""
    pr = int(a.number or 0)
    pull = pulls.pull(ctx.svc.github, ctx.token, ctx.repo, pr)
    if pull.get("state") != "open":
        return "PR is not open"
    if (pull.get("head") or {}).get("sha") != head:
        return "superseded by a new head"
    if "needs-human" in pulls.labels_of(pull):
        return "held by needs-human"
    with ctx.svc.database().transaction() as conn:
        current = sequence_matches(
            conn,
            a.workspace_id,
            a.project_id,
            ctx.repo,
            pr,
            head,
            attempt,
            _sequence(a),
        )
    return None if current else "stale schedule"


def _escalate(
    ctx: Any,
    a: outbox.Action,
    head: str,
    attempt: int,
    cause: str,
    policy: str,
    reason: str,
) -> str | None:
    """Plan the PR's needs-human hand-off under FR-013: the fences and the
    claim are repeated after the reads that led here (a listing, a request),
    so stale work is never escalated. The fence's note when it ends the
    action instead, None once the escalation is planned."""
    note = _fence(ctx, a, head, attempt)
    if note:
        return note
    if not outbox.claim_current(ctx.svc.database(), a):
        raise Rejected("claim lapsed")
    pr, repo_id = int(a.number or 0), int(a.repo_id or 0)
    escalate = outbox.Planned(
        "escalate",
        # Per position: a later sequence step's hand-off is never deduplicated
        # against an earlier one a human already cleared (FR-014).
        # Per classifying job too: a sequence restarted on this head after a
        # green run is not deduplicated against the earlier one (S008).
        f"{group(repo_id, pr)}:{head}:{attempt}:{cause}"
        + (f":{a.job_id}" if a.job_id else ""),
        repo_id,
        pr,
        {
            "entity": "pr",
            "policy_id": policy,
            "reason": reason,
            "designated_reviewer": True,
        },
    )
    with ctx.svc.database().transaction() as conn:
        # Re-read with the plan: a reset or a bump since the fence wins.
        if not sequence_matches(
            conn,
            a.workspace_id,
            a.project_id,
            ctx.repo,
            pr,
            head,
            attempt,
            _sequence(a),
        ):
            return "stale schedule"
        outbox.plan(
            conn,
            a.workspace_id,
            a.project_id,
            f"{group(repo_id, pr)}:{cause}",
            [escalate],
            job_id=a.job_id,
        )
    return None


def _applied(
    runs: dict[int, dict[str, Any]],
    intent: dict[str, Any],
    head: str,
    eligible: Callable[[dict[str, Any], str], bool] | None = None,
) -> bool | None:
    """Whether GitHub applied the saved request: the run's attempt moved on
    past the one it was requested at (a rerun is a new attempt); not when
    GitHub refused it (4xx) or the run is still completed with failure at that
    attempt (a 5xx or a lost answer applied nothing yet, and GitHub refuses to
    re-run a queued or in-progress run, so a late landing cannot apply twice);
    None when the run or either attempt number is missing."""
    run = runs.get(intent.get("run"))
    before, now = intent.get("run_attempt"), (run or {}).get("run_attempt")
    if type(before) is not int or type(now) is not int:
        return None
    if now > before:
        return True
    eligible = eligible or _failed
    return False if intent.get("answered") or eligible(run or {}, head) else None


def _failed(run: dict[str, Any], head: str) -> bool:
    """A completed failed run of `head`: the only kind requested (FR-011)."""
    return (
        run.get("status") == "completed"
        and run.get("conclusion") == "failure"
        and run.get("head_sha") == head
    )


def _cancelled(run: dict[str, Any], head: str) -> bool:
    """A completed workflow containing the cancelled gate: rerun it in full."""
    return (
        run.get("status") == "completed"
        and run.get("conclusion") in {"cancelled", "failure", "timed_out"}
        and run.get("head_sha") == head
    )


def rerun(ctx: Any, a: outbox.Action) -> dict[str, Any]:
    """The `rerun_failed_ci` handler (`atc.actions` supplies `ctx`: the
    project's repo, the Autop ATC token and installation permissions)."""
    head, attempt = str(a.payload["head"]), int(a.payload["attempt"])
    db, gh, token = ctx.svc.database(), ctx.svc.github, ctx.token
    category = str(a.payload.get("category") or "")
    declared = a.payload.get("mode") == DECLARED_MODE
    eligible = _cancelled if declared else _failed
    declared_run = int(a.payload.get("run") or 0)
    reran = [i for i in a.result.get("reran") or [] if type(i) is int]

    def ended(note: str, **more: Any) -> dict[str, Any]:
        # Every outcome keeps the runs an earlier attempt already requested.
        return {"note": note, **({"reran": reran} if reran else {}), **more}

    def unavailable(note: str) -> dict[str, Any]:
        reason = cancelled_gate_reason(a) if declared else unavailable_reason(category)
        fenced = _escalate(
            ctx,
            a,
            head,
            attempt,
            "unavailable",
            DECLARED_POLICY if declared else UNAVAILABLE_POLICY,
            reason,
        )
        return ended(fenced or note)

    note = _fence(ctx, a, head, attempt)
    if note:
        return ended(note)
    try:
        listed = pulls.workflow_runs(gh, token, ctx.repo, head)
    except GitHubUnavailable:
        raise
    except GitHubError as exc:
        if exc.status != 403:
            raise
        # Without any Actions permission the runs cannot even be read.
        return unavailable("runs forbidden; escalated")
    runs = {r["id"]: r for r in listed if type(r.get("id")) is int}
    if declared and declared_run not in runs:
        reason = cancelled_gate_reason(a)
        fenced = _escalate(ctx, a, head, attempt, "missing", DECLARED_POLICY, reason)
        return ended(fenced or "cancelled workflow run missing; escalated")
    intent = a.result.get("requesting")
    if isinstance(intent, dict) and intent.get("run") not in reran:
        # An earlier attempt was interrupted around its request: reconcile.
        applied = _applied(runs, intent, head, eligible)
        if applied is False and intent.get("answered") == 403:
            # The saved refusal: its permission hand-off is still due.
            return unavailable("rerun forbidden; escalated")
        if applied is None:
            reason = (
                cancelled_gate_reason(a)
                if declared
                else ambiguous_reason(category, intent.get("run"))
            )
            fenced = _escalate(
                ctx,
                a,
                head,
                attempt,
                "ambiguous",
                DECLARED_POLICY if declared else AMBIGUOUS_POLICY,
                reason,
            )
            return ended(fenced or "rerun outcome unknown; escalated")
        if applied:
            reran.append(int(intent["run"]))
            outbox.save_progress(db, a, {"reran": reran}, drop=("requesting",))
    targets, skipped = [], []
    for run_id, run in runs.items():
        if run_id in reran:
            continue
        # Queued or in progress includes a rerun this row already requested.
        target = eligible(run, head) and (not declared or run_id == declared_run)
        (targets if target else skipped).append(run_id)
    if targets and ctx.permissions.get("actions") != "write":
        # Reading runs needs only Actions: read; a human hand-off is due only
        # when a failed run is actually waiting for a rerun.
        return {**unavailable("no Actions: write; escalated"), "skipped": skipped}
    for run_id in targets:
        # Another actor may have rerun it since the listing: read it again.
        try:
            run = pulls.workflow_run(gh, token, ctx.repo, run_id)
        except GitHubUnavailable:
            raise
        except GitHubError as exc:
            if exc.status != 403:
                raise
            return unavailable("runs forbidden; escalated")
        if not eligible(run, head) or (declared and run_id != declared_run):
            skipped.append(run_id)
            continue
        # The (paged) listing, an earlier request or this read may have raced
        # a close, a push, a hold or a new classification: re-check after the
        # last read before each request.
        note = _fence(ctx, a, head, attempt)
        if note:
            return ended(note)
        # Saved before the request: GitHub may apply it and the answer be lost.
        intent = {"run": run_id, "run_attempt": run.get("run_attempt")}
        outbox.save_progress(db, a, {"requesting": intent})
        # After the fence's reads, so a lease lost during them stops the POST.
        if not outbox.claim_current(db, a):
            raise Rejected("claim lapsed")
        try:
            if declared:
                pulls.rerun_workflow(gh, token, ctx.repo, run_id)
            else:
                pulls.rerun_failed_jobs(gh, token, ctx.repo, run_id)
        except GitHubError as exc:
            if isinstance(exc, GitHubUnavailable) or exc.status != 403:
                if not isinstance(exc, GitHubUnavailable):
                    # A 4xx refused it: the retry's unchanged run attempt
                    # shows it was not applied. A 5xx is retried the same way
                    # while the run is still completed with failure (FR-012).
                    answered = {**intent, "answered": exc.status}
                    outbox.save_progress(db, a, {"requesting": answered})
                raise
            # Answered and refused: a retried escalation stays the hand-off.
            outbox.save_progress(db, a, {"requesting": {**intent, "answered": 403}})
            return unavailable("rerun forbidden; escalated")
        reran.append(run_id)
        outbox.save_progress(db, a, {"reran": reran}, drop=("requesting",))
    return {"reran": reran, "skipped": skipped}
