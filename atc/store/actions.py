"""The plane-actions outbox (migration 0004, D44).

A *plan* is written inside the caller's transaction — the one that made the
decision (a terminal report under the current epoch, a webhook delivery, a
sweep) — so the decision and the actions it implies commit together. The
executor (`atc.actions`) then claims due rows outside any tenant request:

* rows of one `group_key` run in `seq` order; a row waits while an earlier row
  of its group is pending or running, and a permanently failed row skips the
  rest of its group (the core stopped at the first failed step: no ready
  without the label, no label without the explanation); a skipped row skips
  it too when its payload gates the group (`gate_group`);
* a claim marks the row `running` with a lease (`not_before`); a row still
  `running` past its lease was interrupted mid-call and is handed out again.
  Every attempt after the first carries `reconcile=True` — interrupted, or
  answered 5xx after GitHub applied the write — so the executor checks
  GitHub before acting twice (D4 — never a blind retry of a mutation);
* `dedup_key` is unique per workspace: planning the same action twice (a
  redelivered webhook, a replayed report) is a no-op.

The claim query spans workspaces — it is the maintenance loop, like
`expire_leases` — and returns each row with its workspace; everything done for
a row afterwards is scoped to that workspace.
"""

from __future__ import annotations

import dataclasses
from collections.abc import Callable, Iterable, Mapping
from typing import Any

from psycopg.types.json import Jsonb

from atc.db import Database

RUNNING_LEASE_SECONDS = 300
MAX_ATTEMPTS = 6
# How many fresh attempt budgets `rearm(exhausted_after=…)` grants one failed
# row: its attempts stay capped at (1 + MAX_EXHAUSTED_REARMS) * MAX_ATTEMPTS
# in total, and then its planner escalates (constitution IV).
MAX_EXHAUSTED_REARMS = 3
# Longer than any one GitHub request (the client's timeout is 20 s).
EXHAUSTED_HANDOFF_DELAY_SECONDS = 60
# The reaction that tells a person their comment was seen. Claimed before older
# rows: behind a backlog it would arrive with the reply it exists to precede.
COMMENT_ACK = "comment_ack"
SKIP_CAUSE = {"failed": "failed", "skipped": "was skipped"}


@dataclasses.dataclass(frozen=True)
class Planned:
    """One action to plan. `dedup` must be stable for the decision it
    belongs to (e.g. the job id plus a step name)."""

    kind: str
    dedup: str
    repo_id: int | None = None
    number: int | None = None
    payload: Mapping[str, Any] = dataclasses.field(default_factory=dict)


# A permanent failure's hand-off for `finish`: a group key and its actions, or
# a function of the finishing transaction that returns them (or None).
Handoff = (
    tuple[str, Iterable[Planned]]
    | Callable[[Any], tuple[str, Iterable[Planned]] | None]
)


@dataclasses.dataclass(frozen=True)
class Action:
    id: int
    workspace_id: str
    project_id: str
    job_id: str | None
    kind: str
    repo_id: int | None
    number: int | None
    payload: dict[str, Any]
    attempts: int
    result: dict[str, Any]
    reconcile: bool


def plan(
    conn: Any,
    workspace_id: str,
    project_id: str,
    group_key: str,
    actions: Iterable[Planned],
    *,
    job_id: str | None = None,
    delay_seconds: int = 0,
    rearm: Iterable[str] = (),
) -> int:
    """Insert a group of actions in order; returns how many were new or
    re-armed. A row of this group already planned in one of the `rearm`
    states (a planner that retries what failed or was skipped) goes back to
    `pending` at its place in this plan with its attempts reset; a `failed`
    one keeps one, so its next claim reconciles (it may have reached GitHub)."""
    added = 0
    # Serialise planners of one group (a webhook and a sweep both append to
    # a PR's merge group) so `seq` is never shared.
    conn.execute(
        "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
        (f"{workspace_id}:{group_key}",),
    )
    base = conn.execute(
        "SELECT COALESCE(MAX(seq), -1) + 1 AS n FROM plane_actions "
        "WHERE workspace_id = %s AND group_key = %s",
        (workspace_id, group_key),
    ).fetchone()["n"]
    for offset, action in enumerate(actions):
        row = conn.execute(
            """
            INSERT INTO plane_actions (
                workspace_id, project_id, job_id, dedup_key, group_key, seq, kind,
                repo_id, number, payload, not_before
            ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s,
                      CURRENT_TIMESTAMP + (%s * INTERVAL '1 second'))
            ON CONFLICT (workspace_id, dedup_key) DO UPDATE SET
                state = 'pending', seq = EXCLUDED.seq, last_error = NULL,
                attempts = (plane_actions.state = 'failed')::int,
                not_before = EXCLUDED.not_before, updated_at = CURRENT_TIMESTAMP
            WHERE plane_actions.state = ANY(%s)
              AND plane_actions.group_key = EXCLUDED.group_key
            RETURNING id
            """,
            (
                workspace_id,
                project_id,
                job_id,
                action.dedup,
                group_key,
                int(base) + offset,
                action.kind,
                action.repo_id,
                action.number,
                Jsonb(dict(action.payload)),
                max(0, int(delay_seconds)),
                list(rearm),
            ),
        ).fetchone()
        added += row is not None
    return added


def state(conn: Any, workspace_id: str, dedup: str) -> str | None:
    """The state of the row of `dedup`, or None when none was planned."""
    row = conn.execute(
        "SELECT state FROM plane_actions WHERE workspace_id = %s AND dedup_key = %s",
        (workspace_id, dedup),
    ).fetchone()
    return str(row["state"]) if row else None


def rearm(
    conn: Any,
    workspace_id: str,
    group_key: str,
    dedup: str,
    notes: Iterable[str],
    *,
    done: bool = False,
    exhausted_after: int | None = None,
) -> bool:
    """Put the row of `dedup` skipped with one of `notes` back to `pending`,
    as a new last step of its group (it never posted, so it is a first
    attempt again): a planner whose decision still holds after a fence
    skipped the earlier execution. `done` also re-arms a row that ran, for a
    planner that confirmed its effect has since been undone.
    `exhausted_after` also re-arms a row that failed at least that many
    seconds ago — a transient outage outlasted its attempts, or GitHub
    refused it on an early attempt (an access since restored, spec 037
    SC-002): one more bounded budget per cool-down,
    at most `MAX_EXHAUSTED_REARMS` times (counted in `result`, which keeps
    the count through every re-arm), never an unbounded retry. Whether a row
    was re-armed."""
    conn.execute(
        "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
        (f"{workspace_id}:{group_key}",),
    )
    row = conn.execute(
        """
        UPDATE plane_actions SET state = 'pending', attempts = 0,
            last_error = NULL,
            result = CASE WHEN state = 'failed' OR result ? 'exhausted_rearms'
                THEN jsonb_build_object('exhausted_rearms',
                    COALESCE((result->>'exhausted_rearms')::int, 0)
                    + (state = 'failed')::int)
                ELSE '{}'::jsonb END,
            not_before = CURRENT_TIMESTAMP, updated_at = CURRENT_TIMESTAMP,
            seq = (SELECT COALESCE(MAX(seq), -1) + 1 FROM plane_actions
                   WHERE workspace_id = %s AND group_key = %s)
        WHERE workspace_id = %s AND group_key = %s AND dedup_key = %s
          AND ((state = 'skipped' AND last_error = ANY(%s))
               OR (%s AND state = 'done')
               OR (%s::int IS NOT NULL AND state = 'failed'
                   AND COALESCE((result->>'exhausted_rearms')::int, 0) < %s
                   AND updated_at <= CURRENT_TIMESTAMP
                                     - (%s::int * INTERVAL '1 second')))
        RETURNING id
        """,
        (
            workspace_id,
            group_key,
            workspace_id,
            group_key,
            dedup,
            list(notes),
            done,
            exhausted_after,
            MAX_EXHAUSTED_REARMS,
            exhausted_after,
        ),
    ).fetchone()
    return row is not None


def exhausted(conn: Any, workspace_id: str, dedup: str) -> bool:
    """The row of `dedup` failed with every attempt budget `rearm` grants
    used: nothing retries it again, so its planner escalates."""
    row = conn.execute(
        "SELECT 1 FROM plane_actions WHERE workspace_id = %s AND dedup_key = %s "
        "AND state = 'failed' "
        "AND COALESCE((result->>'exhausted_rearms')::int, 0) >= %s",
        (workspace_id, dedup, MAX_EXHAUSTED_REARMS),
    ).fetchone()
    return row is not None


def _action(row: Mapping[str, Any], attempts: int) -> Action:
    return Action(
        id=int(row["id"]),
        workspace_id=str(row["workspace_id"]),
        project_id=str(row["project_id"]),
        job_id=str(row["job_id"]) if row["job_id"] else None,
        kind=row["kind"],
        repo_id=int(row["repo_id"]) if row["repo_id"] is not None else None,
        number=int(row["number"]) if row["number"] is not None else None,
        payload=dict(row["payload"]),
        attempts=attempts,
        result=dict(row["result"]),
        # Any earlier attempt — interrupted mid-call, or answered
        # 5xx after GitHub applied it — may already have the effect.
        reconcile=attempts > 1,
    )


def claim_due(
    db: Database,
    limit: int = 1,
    *,
    exhausted: Callable[[Action], Handoff | None] | None = None,
) -> list[Action]:
    """Claim runnable rows (see module docstring). The executor claims one
    row at a time, so a row's lease starts right before it runs. A row that
    used its attempts without an answer (an executor that kept dying under
    it, or whose last claim lapsed mid-write) is failed here rather than
    handed out again; `exhausted` gives that row's hand-off, planned with the
    failure in this transaction (so only the sweep that failed it plans it),
    after a delay that outlasts a write the lapsed executor still had in
    flight."""
    with db.transaction() as conn:
        spent = conn.execute(
            "UPDATE plane_actions SET state = 'failed', last_error = "
            "'attempts exhausted without an outcome', updated_at = CURRENT_TIMESTAMP "
            "WHERE state = 'running' AND attempts >= %s "
            "AND not_before <= CURRENT_TIMESTAMP RETURNING *",
            (MAX_ATTEMPTS,),
        ).fetchall()
        for row in spent if exhausted else ():
            action = _action(row, int(row["attempts"]))
            then = exhausted(action)
            planned = then(conn) if callable(then) else then
            if planned:
                plan(
                    conn,
                    action.workspace_id,
                    action.project_id,
                    *planned,
                    job_id=action.job_id,
                    delay_seconds=EXHAUSTED_HANDOFF_DELAY_SECONDS,
                )
        rows = conn.execute(
            """
            SELECT a.* FROM plane_actions a
            WHERE a.state IN ('pending', 'running')
              AND a.not_before <= CURRENT_TIMESTAMP
              AND NOT EXISTS (
                SELECT 1 FROM plane_actions b
                WHERE b.workspace_id = a.workspace_id AND b.group_key = a.group_key
                  AND b.seq < a.seq AND b.state IN ('pending', 'running'))
            ORDER BY (a.kind = %s) DESC, a.id
            LIMIT %s
            FOR UPDATE OF a SKIP LOCKED
            """,
            (COMMENT_ACK, limit),
        ).fetchall()
        claimed = []
        for row in rows:
            conn.execute(
                "UPDATE plane_actions SET state = 'running', attempts = attempts + 1, "
                "not_before = CURRENT_TIMESTAMP + (%s * INTERVAL '1 second'), "
                "updated_at = CURRENT_TIMESTAMP WHERE id = %s",
                (RUNNING_LEASE_SECONDS, row["id"]),
            )
            claimed.append(_action(row, int(row["attempts"]) + 1))
    return claimed


def finish(
    db: Database,
    action: Action,
    state: str,
    *,
    result: Mapping[str, Any] | None = None,
    error: str | None = None,
    retry_in: int | None = None,
    then: Handoff | None = None,
    gate_group: bool = False,
    isolated: bool = False,
    hand_off_while_pending: bool = False,
) -> None:
    """Record an outcome. `retry_in` puts the row back to `pending` (a
    transient failure) unless it has used its attempts; a permanent failure
    skips the rest of its group, unless `isolated` (a row that shares its
    group with independent ones only for their order), and so does a
    `skipped` row that gates its group (`gate_group`: the rest depends on its
    effect). Only the claim that
    is still current may record: a slower executor whose lease lapsed never
    overwrites a newer outcome. `then` (a group key and its actions) is the
    hand-off of a permanent failure, planned in the same transaction and only
    when this claim recorded it; `hand_off_while_pending` also plans it with a
    recorded retry for a failure whose effect must be visible immediately. A
    callable gets that transaction's connection and returns the hand-off, or
    None when its fence finds none due."""
    mine = "AND state = 'running' AND attempts = %s"
    with db.transaction() as conn:
        if retry_in is not None and action.attempts < MAX_ATTEMPTS:
            updated = conn.execute(
                "UPDATE plane_actions SET state = 'pending', last_error = %s, "
                "result = result || %s, updated_at = CURRENT_TIMESTAMP, "
                "not_before = CURRENT_TIMESTAMP + (%s * INTERVAL '1 second') "
                f"WHERE id = %s AND workspace_id = %s {mine}",
                (
                    error,
                    Jsonb(dict(result or {})),
                    retry_in,
                    action.id,
                    action.workspace_id,
                    action.attempts,
                ),
            ).rowcount
            if updated and hand_off_while_pending:
                planned = then(conn) if callable(then) else then
                if planned:
                    plan(
                        conn,
                        action.workspace_id,
                        action.project_id,
                        *planned,
                        job_id=action.job_id,
                    )
            return
        if retry_in is not None:
            state = "failed"
        updated = conn.execute(
            "UPDATE plane_actions SET state = %s, last_error = %s, "
            "result = result || %s, updated_at = CURRENT_TIMESTAMP "
            f"WHERE id = %s AND workspace_id = %s {mine}",
            (
                state,
                error,
                Jsonb(dict(result or {})),
                action.id,
                action.workspace_id,
                action.attempts,
            ),
        ).rowcount
        if updated and (
            (state == "failed" and not isolated) or (state == "skipped" and gate_group)
        ):
            conn.execute(
                """
                UPDATE plane_actions SET state = 'skipped', last_error = %s,
                    updated_at = CURRENT_TIMESTAMP
                WHERE workspace_id = %s AND state = 'pending'
                  AND group_key = (SELECT group_key FROM plane_actions WHERE id = %s)
                  AND seq > (SELECT seq FROM plane_actions WHERE id = %s)
                """,
                (
                    f"an earlier action of this group {SKIP_CAUSE[state]}",
                    action.workspace_id,
                    action.id,
                    action.id,
                ),
            )
        if updated and state == "failed":
            planned = then(conn) if callable(then) else then
            if planned:
                plan(
                    conn,
                    action.workspace_id,
                    action.project_id,
                    *planned,
                    job_id=action.job_id,
                )


def complete(conn: Any, action: Action, result: Mapping[str, Any]) -> bool:
    """Record `done` with `result` in the caller's transaction, only under
    the claim that is still current (as `finish`): a step's own records
    (its audit event, the state it settles) commit with its completion, so
    a lapsed executor records nothing and a retry never repeats them.
    Whether this claim recorded it."""
    updated = conn.execute(
        "UPDATE plane_actions SET state = 'done', last_error = NULL, "
        "result = result || %s, updated_at = CURRENT_TIMESTAMP "
        "WHERE id = %s AND workspace_id = %s AND project_id = %s "
        "AND state = 'running' AND attempts = %s",
        (
            Jsonb(dict(result)),
            action.id,
            action.workspace_id,
            action.project_id,
            action.attempts,
        ),
    ).rowcount
    return bool(updated)


def defer(db: Database, action: Action, reason: str, seconds: int) -> None:
    """Put a claimed row back to `pending` for `seconds` without counting
    the claim's attempt: it waits for another row and did nothing. Only the
    claim that is still current may record, as in `finish`."""
    with db.transaction() as conn:
        conn.execute(
            "UPDATE plane_actions SET state = 'pending', attempts = attempts - 1, "
            "last_error = %s, updated_at = CURRENT_TIMESTAMP, "
            "not_before = CURRENT_TIMESTAMP + (%s * INTERVAL '1 second') "
            "WHERE id = %s AND workspace_id = %s AND state = 'running' "
            "AND attempts = %s",
            (reason, int(seconds), action.id, action.workspace_id, action.attempts),
        )


def claim_current(db: Database, action: Action, *, left_seconds: int = 0) -> bool:
    """The claim `action` was handed out under is still the row's live one
    (same scope, still running, same attempt, lease unexpired — by more than
    `left_seconds`): checked right before a mutation whose replay would not
    be harmless (spec 007)."""
    with db.transaction() as conn:
        row = conn.execute(
            "SELECT 1 FROM plane_actions WHERE id = %s AND workspace_id = %s "
            "AND project_id = %s AND state = 'running' AND attempts = %s "
            "AND not_before > CURRENT_TIMESTAMP + (%s * INTERVAL '1 second')",
            (
                action.id,
                action.workspace_id,
                action.project_id,
                action.attempts,
                left_seconds,
            ),
        ).fetchone()
    return row is not None


def hold_claim(conn: Any, action: Action) -> bool:
    """Lock the row in the caller's transaction while `action`'s claim is
    still the live one (as `complete`): a record written with it commits
    before any reclaim, never after one. Whether this claim holds it."""
    row = conn.execute(
        "SELECT 1 FROM plane_actions WHERE id = %s AND workspace_id = %s "
        "AND project_id = %s AND state = 'running' AND attempts = %s FOR UPDATE",
        (action.id, action.workspace_id, action.project_id, action.attempts),
    ).fetchone()
    return row is not None


def earlier_result(db: Database, action: Action, kind: str) -> dict[str, Any]:
    """The recorded result of the latest earlier `kind` row of `action`'s
    group for the same project, repository and issue (the board add a P0
    claim follows, spec 033 US7): an intake group is shared by every project
    of the workspace covering the repository, each with its own board.
    Empty if none."""
    with db.transaction() as conn:
        row = conn.execute(
            "SELECT b.result FROM plane_actions a JOIN plane_actions b "
            "ON b.workspace_id = a.workspace_id AND b.group_key = a.group_key "
            "AND b.project_id = a.project_id AND b.repo_id = a.repo_id "
            "AND b.number = a.number AND b.seq < a.seq "
            "WHERE a.id = %s AND a.workspace_id = %s "
            "AND b.kind = %s ORDER BY b.seq DESC LIMIT 1",
            (action.id, action.workspace_id, kind),
        ).fetchone()
    return dict(row["result"] or {}) if row else {}


def link_pending(
    conn: Any, workspace_id: str, project_id: str, repo_id: int, issue: int, pr: int
) -> bool:
    """A `link_issue_pr` for this pair is pending, running, or failed within
    the last day: a sweep plans no second repair for the same observed
    missing pair, and backs off one that keeps failing (spec 007)."""
    row = conn.execute(
        "SELECT 1 FROM plane_actions WHERE workspace_id = %s AND project_id = %s "
        "AND kind = 'link_issue_pr' AND repo_id = %s AND number = %s "
        "AND payload->>'issue' = %s AND (state IN ('pending', 'running') OR "
        "(state = 'failed' AND updated_at > CURRENT_TIMESTAMP - INTERVAL '1 day')) "
        "LIMIT 1",
        (workspace_id, project_id, repo_id, pr, str(int(issue))),
    ).fetchone()
    return row is not None


def save_progress(
    db: Database,
    action: Action,
    result: Mapping[str, Any],
    *,
    drop: Iterable[str] = (),
) -> bool:
    """Persist a step inside a multi-step action (the escalation's posted
    explanation) before the next step runs; `drop` removes keys a step
    settled (a CI rerun's request intent). Only the claim that is still
    current may record, as in `finish`: an executor whose lease lapsed and
    was handed out again never overwrites the newer claim's progress.
    Whether this claim recorded it."""
    with db.transaction() as conn:
        return progress(conn, action, result, drop=drop)


def progress(
    conn: Any,
    action: Action,
    result: Mapping[str, Any],
    *,
    drop: Iterable[str] = (),
) -> bool:
    """`save_progress` in the caller's transaction: a step's progress that
    must commit with its own records (a message it posts) or not at all."""
    updated = conn.execute(
        "UPDATE plane_actions SET result = (result - %s::text[]) || %s, "
        "updated_at = CURRENT_TIMESTAMP WHERE id = %s AND workspace_id = %s "
        "AND project_id = %s AND state = 'running' AND attempts = %s",
        (
            list(drop),
            Jsonb(dict(result)),
            action.id,
            action.workspace_id,
            action.project_id,
            action.attempts,
        ),
    ).rowcount
    return bool(updated)


def for_job(db: Database, workspace_id: str, job_id: str) -> list[dict[str, Any]]:
    with db.transaction() as conn:
        rows = conn.execute(
            "SELECT id, kind, repo_id, number, payload, state, attempts, last_error, "
            "result, created_at, updated_at FROM plane_actions "
            "WHERE workspace_id = %s AND job_id = %s ORDER BY group_key, seq",
            (workspace_id, job_id),
        ).fetchall()
    return [dict(r) for r in rows]
