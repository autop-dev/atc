"""When a job waited and ran: the console's timing view (control spec 004, US1).

Pure functions over rows the caller already read in its workspace, and one
plane clock value per response. Durations are whole seconds, floored, never
negative. An attempt executes from its claim (`created_at`) to its recorded
`execution_ended_at`; an attempt that ended before that column existed falls
back to `updated_at`, and an active one counts to the plane clock but never
past its lease expiry — a lost runner's time stops where its lease did, even
before the sweep fences it.
"""

from __future__ import annotations

import datetime as dt
from collections.abc import Mapping, Sequence
from typing import Any

from atc.store.jobs import _ACTIVE_ATTEMPT_STATES, _TERMINAL_STATES, _as_utc
from atc.store.records import JobRecord


def _seconds(start: dt.datetime, end: dt.datetime) -> int:
    return max(0, (_as_utc(end) - _as_utc(start)) // dt.timedelta(seconds=1))


def _iso(value: dt.datetime | None) -> str | None:
    return _as_utc(value).isoformat() if value is not None else None


def _owned(row: Mapping[str, Any], lease: Mapping[str, Any] | None) -> bool:
    return lease is not None and str(lease["attempt_id"]) == str(row["id"])


def _ended_at(row: Mapping[str, Any]) -> dt.datetime | None:
    if row["state"] in _ACTIVE_ATTEMPT_STATES:
        return None
    return row.get("execution_ended_at") or row["updated_at"]


def attempt_timing(
    row: Mapping[str, Any], lease: Mapping[str, Any] | None, now: dt.datetime
) -> dict[str, Any]:
    """`runner_name`, `started_at`, `ended_at`, `execution_seconds` of one
    attempt row; `lease` is the job's current lease, if any."""
    ended = _ended_at(row)
    stop = ended or now
    if ended is None and _owned(row, lease):
        stop = min(_as_utc(now), _as_utc(lease["expires_at"]))
    return {
        "runner_name": row.get("runner_name"),
        "started_at": _iso(row["created_at"]),
        "ended_at": _iso(ended),
        "execution_seconds": _seconds(row["created_at"], stop),
    }


def job_timing(
    job: JobRecord,
    attempts: Sequence[Mapping[str, Any]],
    lease: Mapping[str, Any] | None,
    now: dt.datetime,
) -> dict[str, Any]:
    """The job's `timing`: queue wait to the first claim, the sum of attempt
    execution intervals (no queue time, no gaps between attempts), and the
    live lease of a running attempt."""
    first = attempts[0]["created_at"] if attempts else None
    ended = None
    if job.state in _TERMINAL_STATES:
        # `finished_at` is NULL only on a job that ended before every
        # terminal transition recorded it; its last transition is its end.
        ended = job.finished_at or job.updated_at
    running = any(a["state"] in _ACTIVE_ATTEMPT_STATES for a in attempts)
    live = lease if running and any(_owned(a, lease) for a in attempts) else None
    return {
        "as_of": _iso(now),
        "queued_seconds": _seconds(job.created_at, first or ended or now),
        "first_started_at": _iso(first),
        "ended_at": _iso(ended),
        "execution_seconds": sum(
            attempt_timing(a, lease, now)["execution_seconds"] for a in attempts
        )
        if attempts
        else None,
        "running": running,
        "heartbeat_at": _iso(live["heartbeat_at"]) if live else None,
        "lease_expires_at": _iso(live["expires_at"]) if live else None,
    }
