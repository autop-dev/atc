"""Jobs, attempts, leases, locks, and sequenced events for one workspace.

Ported from the core's `postgres_store.py` (example-org/autopilot-core@bfd28f6) with the
legacy JSON import removed and tenancy added. Semantics carried over unchanged:

* one transaction per transition, and the transition's audit event commits with
  it (D7): a claim writes attempt + lease + `claimed` event together;
* one owner per claim and per lock, enforced by constraints and row locks, not
  by process memory (FR-011);
* an expired lease is fenced (`lost` + `lease-expired` event) before a new
  attempt is created (D4);
* detail events are pruned in bounded batches, never for an active attempt.

Changed from the core, both deliberately:

* Every statement is filtered by `self.workspace_id`, and every child row is
  written with it, so the composite foreign keys make a cross-workspace
  reference fail in the database even if a caller passes a foreign id. Lock
  keys and idempotency keys are unique per workspace (SC-001).
* Lease expiry compares against the *database* clock (`CURRENT_TIMESTAMP`),
  where the core compared `expires_at` with the process clock — D7 says
  database time drives expiry, and two plane processes with skewed clocks must
  never disagree about whether a lease is live.
* The fencing epoch is the attempt ordinal. The core wrote every lease with
  epoch 1, so a reclaimed job's new owner carried the same epoch as the owner
  it replaced and a stale runner could pass an epoch check (D4). The ordinal is
  strictly increasing per job and allocated under the job's row lock.
"""

from __future__ import annotations

import datetime as dt
import uuid
from collections.abc import Mapping
from typing import Any

import psycopg
from psycopg.types.json import Jsonb

from atc.db import Conflict, Database, NotFound
from atc.store.identity import valid_uuid
from atc.store.records import Claim, Event, JobRecord

_DETAIL_KINDS = frozenset({"log", "progress", "detail"})
_ACTIVE_ATTEMPT_STATES = frozenset({"active", "leased", "running", "reconciling"})
_TERMINAL_STATES = frozenset(
    {"succeeded", "failed", "exhausted", "cancelled", "needs_human", "skipped"}
)


def _as_utc(value: dt.datetime) -> dt.datetime:
    return value if value.tzinfo is not None else value.replace(tzinfo=dt.UTC)


def _job(row: Mapping[str, Any]) -> JobRecord:
    finished = row.get("finished_at")
    return JobRecord(
        id=str(row["id"]),
        idempotency_key=row["idempotency_key"],
        project_id=str(row["project_id"]),
        kind=row["kind"],
        target=row["target"],
        priority=row["priority"],
        state=row["state"],
        packet=dict(row["packet"]),
        repo_id=int(row["repo_id"]) if row["repo_id"] is not None else None,
        runtime=row["runtime"],
        mutating=bool(row["mutating"]),
        max_attempts=int(row["max_attempts"]),
        cancel_requested=bool(row["cancel_requested"]),
        note=row.get("note"),
        created_at=_as_utc(row["created_at"]),
        updated_at=_as_utc(row["updated_at"]),
        finished_at=_as_utc(finished) if finished is not None else None,
    )


def _event(row: Mapping[str, Any]) -> Event:
    return Event(
        attempt_id=str(row["attempt_id"]),
        sequence=int(row["sequence"]),
        kind=row["kind"],
        detail=dict(row["detail"]),
        occurred_at=_as_utc(row["occurred_at"]),
    )


class JobStore:
    def __init__(self, db: Database, workspace_id: str):
        if not valid_uuid(workspace_id):
            raise NotFound("workspace does not exist")
        self.db = db
        self.workspace_id = str(workspace_id)

    def _require_uuid(self, value: str, what: str) -> None:
        if not valid_uuid(value):
            raise NotFound(f"{what} does not exist")

    # ── jobs ─────────────────────────────────────────────────────────────────

    def create_job(
        self, job: JobRecord, *, replace_terminal: bool = False
    ) -> JobRecord:
        """Create or return an idempotent job (per-workspace idempotency key).

        ``replace_terminal`` starts a new job under a reusable logical key while
        retaining the terminal predecessor for audit (core semantics).
        """
        with self.db.transaction() as conn:
            return self.create_job_in(conn, job, replace_terminal=replace_terminal)

    def create_job_in(
        self, conn: Any, job: JobRecord, *, replace_terminal: bool = False
    ) -> JobRecord:
        """`create_job` inside the caller's transaction (a gate decision and
        the job it creates — or refuses — commit together)."""
        ws = self.workspace_id
        existing = conn.execute(
            "SELECT * FROM jobs WHERE workspace_id = %s AND idempotency_key = %s "
            "FOR UPDATE",
            (ws, job.idempotency_key),
        ).fetchone()
        if (
            existing is not None
            and replace_terminal
            and existing["state"] in _TERMINAL_STATES
        ):
            conn.execute(
                "UPDATE jobs SET idempotency_key = %s "
                "WHERE workspace_id = %s AND id = %s",
                (
                    f"{job.idempotency_key}:terminal:{existing['id']}",
                    ws,
                    existing["id"],
                ),
            )
            existing = None
        if existing is not None:
            return _job(existing)
        try:
            with conn.transaction():  # savepoint: a foreign project maps cleanly
                row = conn.execute(
                    """
                    INSERT INTO jobs (
                        id, workspace_id, project_id, idempotency_key, kind, target,
                        priority, state, packet, repo_id, runtime, mutating,
                        max_attempts, created_at, updated_at, note, finished_at
                    ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s,
                              %s, %s, %s, %s,
                              CASE WHEN %s THEN CURRENT_TIMESTAMP END)
                    ON CONFLICT (workspace_id, idempotency_key) DO UPDATE
                    SET idempotency_key = EXCLUDED.idempotency_key
                    RETURNING *
                    """,
                    (
                        job.id,
                        ws,
                        job.project_id,
                        job.idempotency_key,
                        job.kind,
                        job.target,
                        job.priority,
                        job.state,
                        Jsonb(dict(job.packet)),
                        job.repo_id,
                        job.runtime,
                        job.mutating,
                        job.max_attempts,
                        _as_utc(job.created_at),
                        _as_utc(job.updated_at),
                        job.note,
                        job.state in _TERMINAL_STATES,
                    ),
                ).fetchone()
        except psycopg.errors.ForeignKeyViolation as exc:
            raise NotFound("project does not exist") from exc
        return _job(row)

    def coalesce_terminal_in(
        self, conn: Any, idempotency_key: str, state: str, note: str
    ) -> JobRecord | None:
        """Count one more identical terminal incident on the key's current
        terminal row (the core's `jobs.finish` coalescing, 1d78186): same
        state and note, no attempts (a gate stop never ran). The count lives
        in the packet — the plane-only field `incident_count` — so no schema
        change is needed; None when the row is not that incident."""
        row = conn.execute(
            """
            UPDATE jobs SET packet = jsonb_set(packet, '{incident_count}',
                to_jsonb(LEAST(999999,
                    COALESCE((packet->>'incident_count')::int, 1) + 1))),
                updated_at = CURRENT_TIMESTAMP
            WHERE workspace_id = %s AND idempotency_key = %s AND state = %s
              AND note = %s
              AND NOT EXISTS (SELECT 1 FROM attempts a
                              WHERE a.workspace_id = jobs.workspace_id
                                AND a.job_id = jobs.id)
            RETURNING *
            """,
            (self.workspace_id, idempotency_key, state, note),
        ).fetchone()
        return _job(row) if row is not None else None

    def get_job(self, job_id: str) -> JobRecord:
        self._require_uuid(job_id, "job")
        with self.db.transaction() as conn:
            row = conn.execute(
                "SELECT * FROM jobs WHERE workspace_id = %s AND id = %s",
                (self.workspace_id, job_id),
            ).fetchone()
        if row is None:
            raise NotFound("job does not exist")
        return _job(row)

    def get_job_by_idempotency_key(self, key: str) -> JobRecord:
        with self.db.transaction() as conn:
            row = conn.execute(
                "SELECT * FROM jobs WHERE workspace_id = %s AND idempotency_key = %s",
                (self.workspace_id, key),
            ).fetchone()
        if row is None:
            raise NotFound("job does not exist")
        return _job(row)

    # ── claims and leases ────────────────────────────────────────────────────

    def claim_job(self, job_id: str, runner_id: str, lease_seconds: int) -> Claim:
        """Atomically create an attempt, its lease, and the `claimed` event.

        An expired previous lease is fenced first. Read-only work is then
        claimable again; mutating work goes to `reconciling` and this claim
        fails, because retrying it blindly could duplicate a push, PR, review
        or merge (D4). The fencing commits even though the claim is refused.
        """
        if lease_seconds <= 0:
            raise ValueError("lease_seconds must be positive")
        self._require_uuid(job_id, "job")
        ws = self.workspace_id
        refused: str | None = None
        with self.db.transaction() as conn:
            job = conn.execute(
                "SELECT * FROM jobs WHERE workspace_id = %s AND id = %s FOR UPDATE",
                (ws, job_id),
            ).fetchone()
            if job is None:
                raise NotFound("job does not exist")
            state = job["state"]
            if state != "queued":
                previous = conn.execute(
                    "SELECT attempt_id, expires_at > CURRENT_TIMESTAMP AS live "
                    "FROM leases WHERE workspace_id = %s AND job_id = %s FOR UPDATE",
                    (ws, job_id),
                ).fetchone()
                if previous is None or previous["live"]:
                    raise Conflict("job is already leased")
                state = self._expire_lease(conn, job, previous["attempt_id"])
            if state == "queued":
                return self._insert_claim(conn, job_id, runner_id, lease_seconds)
            refused = state
        raise Conflict(f"job is {refused}")

    def _insert_claim(
        self,
        conn: Any,
        job_id: str,
        runner_id: str,
        lease_seconds: int,
        *,
        protocol: int | None = None,
        runner_tag: str | None = None,
        plane_tag: str | None = None,
        request_id: str | None = None,
    ) -> Claim:
        """Attempt + lease + `claimed` event for a job row the caller has locked
        FOR UPDATE and verified `queued`."""
        ws = self.workspace_id
        ordinal = int(
            conn.execute(
                "SELECT COALESCE(MAX(ordinal), 0) + 1 AS ordinal "
                "FROM attempts WHERE workspace_id = %s AND job_id = %s",
                (ws, job_id),
            ).fetchone()["ordinal"]
        )
        attempt_id = str(uuid.uuid4())
        conn.execute(
            "INSERT INTO attempts (id, workspace_id, job_id, ordinal, runner_id, state, "
            "protocol, runner_tag, plane_tag, claim_request_id) "
            "VALUES (%s, %s, %s, %s, %s, 'active', %s, %s, %s, %s)",
            (
                attempt_id,
                ws,
                job_id,
                ordinal,
                runner_id,
                protocol,
                runner_tag,
                plane_tag,
                request_id,
            ),
        )
        lease = conn.execute(
            """
            INSERT INTO leases (
                job_id, workspace_id, attempt_id, runner_id, epoch, expires_at
            ) VALUES (
                %s, %s, %s, %s, %s, CURRENT_TIMESTAMP + (%s * INTERVAL '1 second')
            )
            RETURNING epoch, expires_at
            """,
            (job_id, ws, attempt_id, runner_id, ordinal, lease_seconds),
        ).fetchone()
        conn.execute(
            "UPDATE jobs SET state = 'leased', updated_at = CURRENT_TIMESTAMP "
            "WHERE workspace_id = %s AND id = %s",
            (ws, job_id),
        )
        conn.execute(
            "INSERT INTO job_events (workspace_id, attempt_id, sequence, kind, "
            "detail) VALUES (%s, %s, 0, 'claimed', %s)",
            (ws, attempt_id, Jsonb({"runner_id": runner_id, "ordinal": ordinal})),
        )
        return Claim(
            attempt_id=attempt_id,
            job_id=job_id,
            runner_id=runner_id,
            ordinal=ordinal,
            epoch=int(lease["epoch"]),
            expires_at=_as_utc(lease["expires_at"]),
        )

    def _expire_lease(self, conn: Any, job: Mapping[str, Any], attempt_id: Any) -> str:
        """Fence one expired owner and route its job by recovery policy (D4).

        Returns the job's new state: `queued` (read-only work with attempts
        left), `exhausted` (no attempts left), or `reconciling` (mutating work:
        a deterministic GitHub check must decide what happened before any
        retry, and ambiguity escalates to a human — phase 4).
        """
        ws = self.workspace_id
        # The attempt stopped executing when its lease ran out, not when this
        # sweep or claim noticed: read the expiry before the lease row goes.
        # `LEAST` skips a NULL, so a lease already gone ends the attempt now.
        conn.execute(
            "UPDATE attempts SET state = 'lost', updated_at = CURRENT_TIMESTAMP, "
            "execution_ended_at = COALESCE(execution_ended_at, LEAST("
            "(SELECT expires_at FROM leases WHERE workspace_id = %s "
            "AND attempt_id = %s), CURRENT_TIMESTAMP)) "
            "WHERE workspace_id = %s AND id = %s",
            (ws, attempt_id, ws, attempt_id),
        )
        self._append_next(conn, attempt_id, "lease-expired", {})
        conn.execute(
            "DELETE FROM locks WHERE workspace_id = %s AND attempt_id = %s",
            (ws, attempt_id),
        )
        conn.execute(
            "DELETE FROM leases WHERE workspace_id = %s AND job_id = %s",
            (ws, job["id"]),
        )
        state = self._recovery_state(conn, job)
        if state in _TERMINAL_STATES:
            self._end_auth_faults(conn, job)
        conn.execute(
            "UPDATE jobs SET state = %s, updated_at = CURRENT_TIMESTAMP, "
            "finished_at = CASE WHEN %s THEN CURRENT_TIMESTAMP END "
            "WHERE workspace_id = %s AND id = %s",
            (state, state in _TERMINAL_STATES, ws, job["id"]),
        )
        return state

    def _end_auth_faults(self, conn: Any, job: Mapping[str, Any]) -> None:
        """A cancellation or an expired lease's exhaustion ends the key's run
        of provider login faults (spec 029 FR-018, `provider_auth.clear`); a
        capped hold stays."""
        conn.execute(
            "DELETE FROM retry_state WHERE workspace_id = %s AND scope = %s "
            "AND state_key = %s AND evidence->>'hold' IS NULL",
            (
                self.workspace_id,
                str(job["project_id"]),
                f"provider-auth:{job['idempotency_key']}",
            ),
        )

    def _recovery_state(self, conn: Any, job: Mapping[str, Any]) -> str:
        if job["cancel_requested"]:
            return "cancelled"
        if job["mutating"]:
            return "reconciling"
        used = conn.execute(
            "SELECT count(*) AS n FROM attempts WHERE workspace_id = %s AND job_id = %s",
            (self.workspace_id, job["id"]),
        ).fetchone()["n"]
        return "queued" if used < job["max_attempts"] else "exhausted"

    def complete_attempt(self, attempt_id: str, *, state: str = "succeeded") -> None:
        """Terminalise attempt, job, lease and locks with one `terminal` event."""
        self._require_uuid(attempt_id, "attempt")
        ws = self.workspace_id
        with self.db.transaction() as conn:
            current = conn.execute(
                """
                SELECT attempt.job_id, attempt.state AS attempt_state,
                       job.state AS job_state, lease.attempt_id AS lease_attempt_id
                FROM attempts AS attempt
                JOIN jobs AS job ON job.id = attempt.job_id
                LEFT JOIN leases AS lease ON lease.job_id = attempt.job_id
                WHERE attempt.workspace_id = %s AND attempt.id = %s
                FOR UPDATE OF attempt, job
                """,
                (ws, attempt_id),
            ).fetchone()
            if current is None:
                raise NotFound("attempt does not exist")
            if current["attempt_state"] == state and current["job_state"] == state:
                return
            if str(current["lease_attempt_id"]) != str(attempt_id):
                raise Conflict("attempt does not own the current lease")
            conn.execute(
                "UPDATE attempts SET state = %s, updated_at = CURRENT_TIMESTAMP, "
                "execution_ended_at = COALESCE(execution_ended_at, CURRENT_TIMESTAMP) "
                "WHERE workspace_id = %s AND id = %s",
                (state, ws, attempt_id),
            )
            conn.execute(
                "UPDATE jobs SET state = %s, updated_at = CURRENT_TIMESTAMP, "
                "finished_at = CASE WHEN %s THEN CURRENT_TIMESTAMP END "
                "WHERE workspace_id = %s AND id = %s",
                (state, state in _TERMINAL_STATES, ws, current["job_id"]),
            )
            conn.execute(
                "DELETE FROM leases WHERE workspace_id = %s AND job_id = %s",
                (ws, current["job_id"]),
            )
            conn.execute(
                "DELETE FROM locks WHERE workspace_id = %s AND attempt_id = %s",
                (ws, attempt_id),
            )
            self._append_next(conn, attempt_id, "terminal", {"state": state})

    # ── events ───────────────────────────────────────────────────────────────

    def _append_next(
        self, conn: Any, attempt_id: Any, kind: str, detail: dict[str, Any]
    ) -> None:
        sequence = int(
            conn.execute(
                "SELECT COALESCE(MAX(sequence), -1) + 1 AS sequence "
                "FROM job_events WHERE workspace_id = %s AND attempt_id = %s",
                (self.workspace_id, attempt_id),
            ).fetchone()["sequence"]
        )
        conn.execute(
            "INSERT INTO job_events (workspace_id, attempt_id, sequence, kind, detail) "
            "VALUES (%s, %s, %s, %s, %s)",
            (self.workspace_id, attempt_id, sequence, kind, Jsonb(detail)),
        )

    def append_event(
        self,
        attempt_id: str,
        *,
        sequence: int,
        kind: str,
        detail: dict[str, Any],
        occurred_at: dt.datetime | None = None,
    ) -> Event:
        """Append a sequenced event exactly once; a repeated sequence conflicts."""
        self._require_uuid(attempt_id, "attempt")
        timestamp = _as_utc(occurred_at or dt.datetime.now(dt.UTC))
        with self.db.transaction() as conn:
            try:
                row = conn.execute(
                    """
                    INSERT INTO job_events (
                        workspace_id, attempt_id, sequence, kind, detail,
                        detail_retained, occurred_at
                    ) VALUES (%s, %s, %s, %s, %s, %s, %s)
                    ON CONFLICT (attempt_id, sequence) DO NOTHING
                    RETURNING attempt_id, sequence, kind, detail, occurred_at
                    """,
                    (
                        self.workspace_id,
                        attempt_id,
                        sequence,
                        kind,
                        Jsonb(detail),
                        kind in _DETAIL_KINDS,
                        timestamp,
                    ),
                ).fetchone()
            except psycopg.errors.ForeignKeyViolation as exc:
                raise NotFound("attempt does not exist") from exc
            if row is None:
                raise Conflict("event sequence already exists")
        return _event(row)

    def events_for_attempt(self, attempt_id: str) -> list[Event]:
        self._require_uuid(attempt_id, "attempt")
        with self.db.transaction() as conn:
            rows = conn.execute(
                "SELECT attempt_id, sequence, kind, detail, occurred_at "
                "FROM job_events WHERE workspace_id = %s AND attempt_id = %s "
                "ORDER BY sequence, id",
                (self.workspace_id, attempt_id),
            ).fetchall()
        return [_event(r) for r in rows]

    def events_after(
        self, job_id: str, after: tuple[int, int], limit: int = 200
    ) -> list[dict[str, Any]]:
        """A job's events in (attempt ordinal, sequence) order after `after`.

        The console's log stream resumes from this cursor (FR-040). Both parts
        are immutable and ordered by construction: ordinals are allocated under
        the job row lock (D21) and an attempt's sequences are dense and
        committed in order (`append_events` / `_append_next`), so a reader that
        advances the cursor never skips a committed event of the live attempt.
        Details were redacted when stored (`atc.redact`)."""
        self._require_uuid(job_id, "job")
        ordinal, sequence = after
        with self.db.transaction() as conn:
            rows = conn.execute(
                "SELECT a.ordinal, e.sequence, e.kind, e.detail, e.occurred_at "
                "FROM job_events e JOIN attempts a "
                "ON a.workspace_id = e.workspace_id AND a.id = e.attempt_id "
                "WHERE e.workspace_id = %s AND a.job_id = %s "
                "AND (a.ordinal, e.sequence) > (%s, %s) "
                "ORDER BY a.ordinal, e.sequence LIMIT %s",
                (self.workspace_id, job_id, ordinal, sequence, limit),
            ).fetchall()
        return [dict(r) for r in rows]

    def attempts_for_job(self, job_id: str) -> list[str]:
        return [str(r["id"]) for r in self.attempt_records_for_job(job_id)]

    def attempt_records_for_job(self, job_id: str) -> list[dict[str, Any]]:
        """Attempt rows in order, each with its runner's `runner_name` — NULL
        once the runner is gone or when the id names no runner of this
        workspace."""
        self._require_uuid(job_id, "job")
        with self.db.transaction() as conn:
            rows = conn.execute(
                "SELECT a.*, r.name AS runner_name FROM attempts AS a "
                "LEFT JOIN runners AS r ON r.workspace_id = a.workspace_id "
                "AND r.id::text = a.runner_id "
                "WHERE a.workspace_id = %s AND a.job_id = %s ORDER BY a.ordinal",
                (self.workspace_id, job_id),
            ).fetchall()
        return [dict(r) for r in rows]

    # ── locks ────────────────────────────────────────────────────────────────

    def acquire_lock(self, key: str, attempt_id: str, ttl_seconds: int) -> str:
        """Acquire one durable per-workspace lock or raise `Conflict`."""
        if ttl_seconds <= 0:
            raise ValueError("ttl_seconds must be positive")
        self._require_uuid(attempt_id, "attempt")
        with self.db.transaction() as conn:
            try:
                row = conn.execute(
                    """
                    INSERT INTO locks (workspace_id, lock_key, attempt_id, expires_at)
                    VALUES (%s, %s, %s,
                            CURRENT_TIMESTAMP + (%s * INTERVAL '1 second'))
                    ON CONFLICT (workspace_id, lock_key) DO UPDATE
                    SET attempt_id = EXCLUDED.attempt_id,
                        epoch = locks.epoch + 1,
                        acquired_at = CURRENT_TIMESTAMP,
                        expires_at = EXCLUDED.expires_at
                    WHERE locks.expires_at <= CURRENT_TIMESTAMP
                    RETURNING lock_key
                    """,
                    (self.workspace_id, key, attempt_id, ttl_seconds),
                ).fetchone()
            except psycopg.errors.ForeignKeyViolation as exc:
                raise NotFound("attempt does not exist") from exc
        if row is None:
            raise Conflict("lock is already held")
        return row["lock_key"]

    def lock_record(self, key: str) -> dict[str, Any] | None:
        with self.db.transaction() as conn:
            row = conn.execute(
                "SELECT * FROM locks WHERE workspace_id = %s AND lock_key = %s",
                (self.workspace_id, key),
            ).fetchone()
        return dict(row) if row else None

    def lease_record(self, job_id: str) -> dict[str, Any] | None:
        self._require_uuid(job_id, "job")
        with self.db.transaction() as conn:
            row = conn.execute(
                "SELECT * FROM leases WHERE workspace_id = %s AND job_id = %s",
                (self.workspace_id, job_id),
            ).fetchone()
        return dict(row) if row else None


def prune_event_details(db: Database, retention_days: int, batch_size: int) -> int:
    """Remove old detail payloads in one bounded batch, across workspaces.

    A maintenance sweep, not a tenant query path: it returns only a count and
    reads nothing out. Audit summaries and events of active attempts survive.
    """
    if retention_days < 0 or batch_size <= 0:
        raise ValueError("retention_days must be non-negative and batch_size positive")
    with db.transaction() as conn:
        return conn.execute(
            """
            WITH candidates AS (
                SELECT event.id
                FROM job_events AS event
                JOIN attempts AS attempt ON attempt.id = event.attempt_id
                WHERE event.detail_retained
                  AND event.occurred_at < CURRENT_TIMESTAMP - (%s * INTERVAL '1 day')
                  AND attempt.state <> ALL(%s)
                ORDER BY event.id
                LIMIT %s
                FOR UPDATE OF event SKIP LOCKED
            )
            DELETE FROM job_events AS event USING candidates
            WHERE event.id = candidates.id
            """,
            (retention_days, list(_ACTIVE_ATTEMPT_STATES), batch_size),
        ).rowcount
