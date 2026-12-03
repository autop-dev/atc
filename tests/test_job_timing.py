"""Attempt and job timing of the job detail response (spec 004, US1): pure
functions over stored rows and one plane clock value."""

from __future__ import annotations

import dataclasses
import datetime as dt

from atc.store.records import JobRecord
from atc.store.timing import attempt_timing, job_timing


def _t(clock: str) -> dt.datetime:
    return dt.datetime.fromisoformat(f"2026-10-02T{clock}+00:00")


def _iso(clock: str) -> str:
    return _t(clock).isoformat()


def _job(state: str, created: str, *, finished: str | None = None) -> JobRecord:
    return JobRecord(
        id="j",
        idempotency_key="k",
        project_id="p",
        kind="noop",
        target="t",
        priority="P2",
        state=state,
        packet={},
        created_at=_t(created),
        updated_at=_t(finished or created),
        finished_at=_t(finished) if finished else None,
    )


def _attempt(
    id_: str,
    state: str,
    started: str,
    *,
    ended: str | None = None,
    updated: str | None = None,
    runner_name: str | None = "mac-mini",
) -> dict:
    return {
        "id": id_,
        "state": state,
        "runner_name": runner_name,
        "created_at": _t(started),
        "updated_at": _t(updated or ended or started),
        "execution_ended_at": _t(ended) if ended else None,
    }


def _lease(attempt_id: str, heartbeat: str, expires: str) -> dict:
    return {
        "attempt_id": attempt_id,
        "heartbeat_at": _t(heartbeat),
        "expires_at": _t(expires),
    }


def test_timing_single_attempt():
    job = _job("succeeded", "12:00:00", finished="12:01:35")
    # A later update of the row moved `updated_at`; the recorded end wins.
    attempt = _attempt(
        "a1", "succeeded", "12:00:30", ended="12:01:35", updated="12:04:00"
    )
    now = _t("12:10:00")

    assert attempt_timing(attempt, None, now) == {
        "runner_name": "mac-mini",
        "started_at": _iso("12:00:30"),
        "ended_at": _iso("12:01:35"),
        "execution_seconds": 65,
    }
    assert job_timing(job, [attempt], None, now) == {
        "as_of": _iso("12:10:00"),
        "queued_seconds": 30,
        "first_started_at": _iso("12:00:30"),
        "ended_at": _iso("12:01:35"),
        "execution_seconds": 65,
        "running": False,
        "heartbeat_at": None,
        "lease_expires_at": None,
    }


def test_timing_excludes_queue_and_retry_gap():
    job = _job("succeeded", "12:00:00", finished="12:06:15")
    lost = _attempt("a1", "lost", "12:00:10", ended="12:00:50")
    second = _attempt("a2", "succeeded", "12:05:50", ended="12:06:15")

    timing = job_timing(job, [lost, second], None, _t("12:30:00"))

    assert timing["execution_seconds"] == 65  # 40 + 25, not the 5 minute gap
    assert timing["queued_seconds"] == 10  # creation to the first claim only
    assert timing["first_started_at"] == _iso("12:00:10")
    assert timing["ended_at"] == _iso("12:06:15")
    assert timing["running"] is False


def test_timing_whole_seconds_floored_and_never_negative():
    attempt = _attempt("a1", "succeeded", "12:00:30.900000", ended="12:00:32.100000")
    assert attempt_timing(attempt, None, _t("12:10:00"))["execution_seconds"] == 1
    # A plane clock behind the database's never yields a negative duration.
    active = _attempt("a2", "active", "12:00:30")
    assert attempt_timing(active, None, _t("12:00:29"))["execution_seconds"] == 0
    job = _job("queued", "12:00:30")
    assert job_timing(job, [], None, _t("12:00:29"))["queued_seconds"] == 0


def test_timing_legacy_end_falls_back_to_updated_at_only_when_ended():
    legacy = _attempt("a1", "failed", "12:00:00", updated="12:00:45")
    assert attempt_timing(legacy, None, _t("12:10:00")) == {
        "runner_name": "mac-mini",
        "started_at": _iso("12:00:00"),
        "ended_at": _iso("12:00:45"),
        "execution_seconds": 45,
    }
    # An active attempt's `updated_at` is not an end.
    active = _attempt("a2", "active", "12:00:00", updated="12:00:45")
    assert attempt_timing(active, None, _t("12:10:00"))["ended_at"] is None


def test_timing_unclaimed_and_active_capped_at_lease_expiry():
    queued = _job("queued", "12:00:00")
    for clock, waited in (("12:05:20", 320), ("12:07:00", 420)):
        assert job_timing(queued, [], None, _t(clock)) == {
            "as_of": _iso(clock),
            "queued_seconds": waited,
            "first_started_at": None,
            "ended_at": None,
            "execution_seconds": None,
            "running": False,
            "heartbeat_at": None,
            "lease_expires_at": None,
        }

    leased = _job("leased", "12:00:00")
    attempt = _attempt("a1", "active", "12:01:00")
    lease = _lease("a1", "12:05:00", "12:06:00")

    at_520 = job_timing(leased, [attempt], lease, _t("12:05:20"))
    assert at_520 == {
        "as_of": _iso("12:05:20"),
        "queued_seconds": 60,
        "first_started_at": _iso("12:01:00"),
        "ended_at": None,
        "execution_seconds": 260,  # counted to the plane clock
        "running": True,
        "heartbeat_at": _iso("12:05:00"),
        "lease_expires_at": _iso("12:06:00"),
    }
    assert attempt_timing(attempt, lease, _t("12:05:20")) == {
        "runner_name": "mac-mini",
        "started_at": _iso("12:01:00"),
        "ended_at": None,
        "execution_seconds": 260,
    }

    # Past the expiry, before the sweep ran: time stops at the lease expiry.
    at_700 = job_timing(leased, [attempt], lease, _t("12:07:00"))
    assert at_700["execution_seconds"] == 300
    assert at_700["running"] is True
    assert at_700["ended_at"] is None
    assert at_700["lease_expires_at"] == _iso("12:06:00")
    assert attempt_timing(attempt, lease, _t("12:07:00"))["execution_seconds"] == 300


def test_timing_of_a_job_cancelled_while_queued_has_no_start():
    job = _job("cancelled", "12:00:00", finished="12:02:00")
    timing = job_timing(job, [], None, _t("12:10:00"))
    assert timing["first_started_at"] is None
    assert timing["execution_seconds"] is None
    assert timing["ended_at"] == _iso("12:02:00")
    assert timing["queued_seconds"] == 120  # it stopped waiting when it ended


def test_timing_ignores_a_lease_of_another_attempt():
    # The earlier attempt was lost; only the current owner's lease caps time.
    lost = _attempt("a1", "lost", "12:00:00", ended="12:01:00")
    active = _attempt("a2", "active", "12:02:00")
    lease = _lease("a2", "12:02:30", "12:03:00")
    job = _job("leased", "11:59:00")
    timing = job_timing(job, [lost, active], lease, _t("12:02:40"))
    assert timing["execution_seconds"] == 60 + 40
    assert timing["running"] is True


def test_timing_end_of_a_terminal_job_without_a_recorded_finish():
    # A job that ended before every terminal transition recorded
    # `finished_at`: lost at 12:01, requeued, cancelled at 12:30. Its end is
    # its last transition, not the lost attempt's.
    job = _job("cancelled", "12:00:00")
    job = dataclasses.replace(job, updated_at=_t("12:30:00"))
    lost = _attempt("a1", "lost", "12:00:10", ended="12:01:00")
    timing = job_timing(job, [lost], None, _t("13:00:00"))
    assert timing["ended_at"] == _iso("12:30:00")
    assert timing["execution_seconds"] == 50
