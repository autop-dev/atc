"""The job-level spend summary of stored snapshots (spec 004 US5, contract
§1.2): `job_spend` over attempt rows, and its states through the console job
detail against the disposable database.

The rule under test: sums keep an explicit 0 and never coerce a missing value
to 0, and a known subtotal is never presented as complete.
"""

from __future__ import annotations

from atc.store.leases import expire_leases
from atc.store.service_info import job_spend, validate
from tests.conftest import requires_db
from tests.runnerworld import _enrolled, _expire, _noop

READY = ("acme/api", "acme/control")


def _invocation(
    id: str = "i1",
    *,
    input: int | None = 100,
    output: int | None = 20,
    cache_read: int | None = None,
    cache_creation: int | None = None,
    usd: float | None = 0.0123,
    source: str = "provider_reported",
) -> dict:
    if usd is None:
        source = "unavailable"
    return {
        "id": id,
        "runtime": "claude",
        "model": "claude-fable-5-1",
        "model_source": "actual",
        "effort": "high",
        "thinking_tokens": None,
        "reasoning_source": "configured",
        "turns": 12,
        "tokens": {
            "input": input,
            "output": output,
            "cache_read": cache_read,
            "cache_creation": cache_creation,
        },
        "cost": {
            "usd": usd,
            "source": source,
            "rate_date": "2026-10-01" if source == "rate_table" else None,
        },
        "state": "finished",
    }


def _snapshot(*invocations: dict, final: bool = True) -> dict:
    # Every fixture is a snapshot the plane would have accepted.
    return validate(
        {
            "version": 1,
            "final": final,
            "truncated": False,
            "invocations": list(invocations),
        }
    )


def _rows(*snapshots: dict | None) -> list[dict]:
    """Attempt rows as `attempt_records_for_job` returns them (the columns
    `job_spend` reads)."""
    return [{"ordinal": n, "service_info": s} for n, s in enumerate(snapshots, 1)]


# ── S1: one final attempt ────────────────────────────────────────────────────


def test_spend_final_single_attempt():
    spend = job_spend(_rows(_snapshot(_invocation())), running=False)

    assert spend == {
        "state": "final",
        "tokens": {
            "input": 100,
            "output": 20,
            "cache_read": None,
            "cache_creation": None,
            "total": 120,
            "complete": True,
        },
        "cost": {"usd": 0.0123, "complete": True, "sources": ["provider_reported"]},
    }
    # The same numbers on a snapshot the attempt never finalised are a
    # subtotal, not the final figure.
    unfinished = job_spend(_rows(_snapshot(_invocation(), final=False)), False)
    assert unfinished["state"] == "partial"
    assert unfinished["tokens"] == spend["tokens"]


# ── S3: zero, null and completeness ──────────────────────────────────────────


def test_spend_zero_null_and_completeness():
    zero = _invocation("i1", input=7, output=0, usd=0.5)
    unreported = _invocation("i2", input=3, output=None, usd=None)
    spend = job_spend(_rows(_snapshot(zero, unreported)), running=False)

    tokens, cost = spend["tokens"], spend["cost"]
    # An explicit 0 stays 0; the missing output is not counted as 0; a
    # category no invocation reported is null.
    assert tokens["input"] == 10 and tokens["output"] == 0
    assert tokens["cache_read"] is None and tokens["cache_creation"] is None
    assert tokens["total"] == 10
    assert tokens["complete"] is False
    assert cost == {"usd": 0.5, "complete": False, "sources": ["provider_reported"]}
    assert spend["state"] == "partial"

    # Only zeros reported: the sums are 0, not null.
    zeros = job_spend(
        _rows(_snapshot(_invocation(input=0, output=0, cache_read=0, usd=0))), False
    )
    assert zeros["tokens"] == {
        "input": 0,
        "output": 0,
        "cache_read": 0,
        "cache_creation": None,
        "total": 0,
        "complete": True,
    }
    assert zeros["cost"] == {
        "usd": 0,
        "complete": True,
        "sources": ["provider_reported"],
    }
    assert zeros["state"] == "final"

    # Nothing reported at all: every sum is null.
    nothing = job_spend(
        _rows(_snapshot(_invocation(input=None, output=None, usd=None))), False
    )
    assert nothing["tokens"] == {
        "input": None,
        "output": None,
        "cache_read": None,
        "cache_creation": None,
        "total": None,
        "complete": False,
    }
    assert nothing["cost"] == {"usd": None, "complete": False, "sources": []}
    assert nothing["state"] == "partial"

    # Cache counters count toward the total but not toward completeness.
    cached = job_spend(
        _rows(_snapshot(_invocation(cache_read=500, cache_creation=None))), False
    )
    assert cached["tokens"]["total"] == 620 and cached["tokens"]["complete"] is True

    # `sources` lists priced sources only, in contract order, whatever the
    # launch order.
    mixed = job_spend(
        _rows(
            _snapshot(
                _invocation("i1", usd=0.25, source="rate_table"),
                _invocation("i2", usd=0.5),
                _invocation("i3", usd=None),
            )
        ),
        False,
    )
    assert mixed["cost"] == {
        "usd": 0.75,
        "complete": False,
        "sources": ["provider_reported", "rate_table"],
    }

    # An attempt without a snapshot makes neither total complete.
    spend = job_spend(_rows(_snapshot(_invocation()), None), running=False)
    assert spend["tokens"]["total"] == 120 and spend["cost"]["usd"] == 0.0123
    assert spend["tokens"]["complete"] is False
    assert spend["cost"]["complete"] is False
    assert spend["state"] == "partial"
    # An attempt whose snapshot reports no launch spent nothing; but a job
    # with no invocation at all has no complete total.
    spend = job_spend(_rows(_snapshot(_invocation()), _snapshot()), running=False)
    assert spend["tokens"]["complete"] is True and spend["state"] == "final"
    empty = job_spend(_rows(_snapshot()), running=False)
    assert empty["tokens"]["total"] is None and empty["tokens"]["complete"] is False
    assert empty["state"] == "partial"


# ── S2: the states, through the console job detail ───────────────────────────


def _usage(sequence: int, snapshot: dict) -> dict:
    detail = {"usage_reported": True, "service_info": snapshot}
    return {"sequence": sequence, "kind": "detail", "detail": detail}


def _post(runner, packet, *events) -> None:
    r = runner.lease(packet, "events", events=list(events))
    assert r.status_code == 200, r.text


def _spend(who, job_id: str) -> dict:
    r = who.get(who.ws(f"/jobs/{job_id}"))
    assert r.status_code == 200, r.text
    return r.json()["spend"]


@requires_db
def test_spend_states(runner_world):
    api, alice, project = runner_world
    _, first = _enrolled(api, alice, "one", READY)
    job = _noop(alice, project)
    lost = first.claim().json()["job"]
    assert lost["job_id"] == job["id"]
    _post(
        first, lost, _usage(1, _snapshot(_invocation(input=10, output=4), final=False))
    )

    # The first attempt's lease runs out: it is lost with a non-final snapshot.
    _expire(api, job["id"])
    assert expire_leases(api.db) == 1
    # Queued again for its next attempt, no attempt is running: contract §1.2
    # decides on `timing.running`, and the non-final snapshot is never
    # presented as final (DECISIONS.md S008).
    waiting = _spend(alice, job["id"])
    assert waiting["state"] == "partial" and waiting["tokens"]["total"] == 14
    # `complete` says every reported value is present; finality is `state`'s.
    assert waiting["tokens"]["complete"] is True
    _, second = _enrolled(api, alice, "two", READY)
    retry = second.claim().json()["job"]
    assert retry["job_id"] == job["id"]
    assert retry["attempt_id"] != lost["attempt_id"]
    _post(
        second, retry, _usage(1, _snapshot(_invocation(input=5, output=1), final=False))
    )

    # While the second attempt is active the figure is only "so far".
    live = _spend(alice, job["id"])
    assert live["state"] == "so_far" and live["tokens"]["total"] == 20

    # It succeeds with a final snapshot; the first attempt's stays non-final.
    _post(second, retry, _usage(2, _snapshot(_invocation(input=5, output=1))))
    assert second.lease(retry, "complete").json() == {"job_state": "succeeded"}
    ended = _spend(alice, job["id"])
    assert ended["state"] == "partial"
    assert ended["tokens"]["complete"] is True and ended["cost"]["complete"] is True
    assert ended["tokens"]["total"] == 20 and ended["tokens"]["input"] == 15
    assert ended["cost"]["usd"] == 0.0246

    # A claimed terminal job whose runner reported nothing.
    silent = _noop(alice, project)
    packet = first.claim().json()["job"]
    assert packet["job_id"] == silent["id"]
    assert first.lease(packet, "complete").json() == {"job_state": "succeeded"}
    assert _spend(alice, silent["id"]) == {
        "state": "unavailable",
        "tokens": {
            "input": None,
            "output": None,
            "cache_read": None,
            "cache_creation": None,
            "total": None,
            "complete": False,
        },
        "cost": {"usd": None, "complete": False, "sources": []},
    }

    # A job nobody claimed.
    queued = _noop(alice, project)
    assert _spend(alice, queued["id"])["state"] == "not_started"
    assert job_spend([], running=False)["state"] == "not_started"
