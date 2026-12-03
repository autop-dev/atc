"""A runner's service-information snapshot (control spec 004 US4, contract §2).

A runner whose attempt negotiated `SERVICE_INFO` may add the member
`service_info` to a `detail` event: the cumulative snapshot of the attempt's
runtime launches — identity, token counts and cost, never totals.
`LeaseStore.append_events` strips the member from every newly stored event and
keeps the batch's last accepted snapshot on the attempt.

The plane checks shape and bounds against an exact allowlist only; it never
sums or cross-checks numbers on intake. A rejection is one bounded reason code
(`kind`, `protocol`, `size`, `version`, `shape`, `bounds`): nothing from a
rejected payload is kept, raised or logged.

`job_spend` (US5, contract §1.2) is the one job-level summary of the stored
snapshots the console reads: sums that keep null apart from 0, and a state
that never presents a known subtotal as complete.
"""

from __future__ import annotations

import datetime as dt
import json
import math
import re
from collections.abc import Mapping, Sequence
from typing import Any

from atc.protocol import SERVICE_INFO

MEMBER = "service_info"
REJECTED = "service_info_rejected"
MAX_BYTES = 32 * 1024
MAX_INVOCATIONS = 32

_ID = re.compile(r"[A-Za-z0-9_.:-]{1,64}")
_RUNTIME = re.compile(r"[a-z0-9_-]{1,40}")
_MODEL = re.compile(r"[A-Za-z0-9_.:/@+\[\]-]{1,120}")
_EFFORT = re.compile(r"[A-Za-z0-9_-]{1,40}")
_DATE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")

_SNAPSHOT_KEYS = frozenset({"version", "final", "truncated", "invocations"})
_INVOCATION_KEYS = frozenset(
    {
        "id",
        "runtime",
        "model",
        "model_source",
        "effort",
        "thinking_tokens",
        "reasoning_source",
        "turns",
        "tokens",
        "cost",
        "state",
    }
)
# In the order `spend.tokens` lists them.
_CATEGORIES = ("input", "output", "cache_read", "cache_creation")
_TOKEN_KEYS = frozenset(_CATEGORIES)
_COST_KEYS = frozenset({"usd", "source", "rate_date"})
_MODEL_SOURCES = frozenset({"actual", "configured", "unavailable"})
_REASONING_SOURCES = frozenset(
    {"configured", "provider_default", "not_applicable", "unavailable"}
)
# Sources of a non-null `usd`, in the order `spend.cost.sources` lists them.
_PRICED_SOURCES = ("provider_reported", "rate_table")
_COST_SOURCES = frozenset({*_PRICED_SOURCES, "unavailable"})
_STATES = frozenset({"running", "finished", "interrupted"})


class Invalid(ValueError):
    """A rejected snapshot; the message is the reason code and nothing else."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def validate(value: Any) -> dict[str, Any]:
    """Return the snapshot unchanged when it satisfies contract §2, else raise
    `Invalid` with `size`, `version`, `shape` or `bounds`."""
    try:
        # ValueError includes the UnicodeEncodeError of a lone surrogate.
        size = len(
            json.dumps(value, separators=(",", ":"), ensure_ascii=False).encode()
        )
    except (TypeError, ValueError, RecursionError):
        raise Invalid("shape") from None
    if size > MAX_BYTES:
        raise Invalid("size")
    if not isinstance(value, dict):
        raise Invalid("shape")
    version = value.get("version")
    if type(version) is not int or version != 1:
        raise Invalid("version")
    _keys(value, _SNAPSHOT_KEYS)
    if type(value["final"]) is not bool or type(value["truncated"]) is not bool:
        raise Invalid("shape")
    invocations = value["invocations"]
    if type(invocations) is not list or len(invocations) > MAX_INVOCATIONS:
        raise Invalid("shape")
    seen: set[str] = set()
    for invocation in invocations:
        _invocation(invocation)
        if invocation["id"] in seen:
            raise Invalid("shape")
        seen.add(invocation["id"])
    return value


def strip(
    event: Mapping[str, Any], protocol: int | None
) -> tuple[Mapping[str, Any], dict[str, Any] | None]:
    """The event to store and the snapshot it carried when accepted.

    The member never reaches the stored event; a rejected one leaves only
    `service_info_rejected: <reason>`. From `SERVICE_INFO` on, and on any
    event carrying the member, only the plane writes that reason (a runner's
    own is dropped); below it an event without the member is stored as it
    always was. `protocol` is the attempt's negotiated version (NULL on
    attempts older than negotiation). The caller's event is not modified.
    """
    detail = event.get("detail") or {}
    reserved = protocol is not None and protocol >= SERVICE_INFO
    if MEMBER not in detail and not (reserved and REJECTED in detail):
        return event, None
    detail = dict(detail)
    detail.pop(REJECTED, None)
    if MEMBER not in detail:
        return {**event, "detail": detail}, None
    value = detail.pop(MEMBER)
    snapshot = None
    if event.get("kind") != "detail":
        detail[REJECTED] = "kind"
    elif protocol is None or protocol < SERVICE_INFO:
        detail[REJECTED] = "protocol"
    else:
        try:
            snapshot = validate(value)
        except Invalid as exc:
            detail[REJECTED] = exc.reason
    return {**event, "detail": detail}, snapshot


def job_spend(attempts: Sequence[Mapping[str, Any]], running: bool) -> dict[str, Any]:
    """The job's `spend` from its attempt rows' stored snapshots only (contract
    §1.2): no job event is read and no cost is recomputed. `running` is the
    response's `timing.running` (DECISIONS.md S007, S008)."""
    snapshots = [a["service_info"] for a in attempts if a["service_info"] is not None]
    invocations = [i for s in snapshots for i in s["invocations"]]
    covered = bool(invocations) and len(snapshots) == len(attempts)
    tokens: dict[str, Any] = {
        c: _sum([i["tokens"][c] for i in invocations]) for c in _CATEGORIES
    }
    tokens["total"] = _sum([tokens[c] for c in _CATEGORIES])
    tokens["complete"] = covered and all(
        i["tokens"]["input"] is not None and i["tokens"]["output"] is not None
        for i in invocations
    )
    priced = [i["cost"] for i in invocations if i["cost"]["usd"] is not None]
    cost = {
        "usd": math.fsum(c["usd"] for c in priced) if priced else None,
        "complete": covered and len(priced) == len(invocations),
        "sources": [
            s for s in _PRICED_SOURCES if any(c["source"] == s for c in priced)
        ],
    }
    if not attempts:
        state = "not_started"
    elif running:
        state = "so_far"
    elif not snapshots:
        state = "unavailable"
    elif tokens["complete"] and all(s["final"] for s in snapshots):
        # `complete` already means every attempt has a snapshot.
        state = "final"
    else:
        state = "partial"
    return {"state": state, "tokens": tokens, "cost": cost}


def _sum(values: list[int | None]) -> int | None:
    """The sum of the reported values; null when none was reported (0 is)."""
    known = [v for v in values if v is not None]
    return sum(known) if known else None


def _invocation(item: Any) -> None:
    _keys(item, _INVOCATION_KEYS)
    _text(item["id"], _ID)
    _text(item["runtime"], _RUNTIME)
    if item["model"] is not None:
        _text(item["model"], _MODEL)
    _choice(item["model_source"], _MODEL_SOURCES)
    if item["effort"] is not None:
        _text(item["effort"], _EFFORT)
    _bounded(item["thinking_tokens"], 10**9, (int,))
    _choice(item["reasoning_source"], _REASONING_SOURCES)
    _bounded(item["turns"], 10**6, (int,))
    tokens = item["tokens"]
    _keys(tokens, _TOKEN_KEYS)
    for count in tokens.values():
        _bounded(count, 10**12, (int,))
    cost = item["cost"]
    _keys(cost, _COST_KEYS)
    _bounded(cost["usd"], 10**6, (int, float))
    _choice(cost["source"], _COST_SOURCES)
    if cost["rate_date"] is not None:
        _date(cost["rate_date"])
    _choice(item["state"], _STATES)
    # Null rules: each optional value is present exactly when its source says.
    if (
        (item["model"] is None) != (item["model_source"] == "unavailable")
        or (cost["usd"] is None) != (cost["source"] == "unavailable")
        or (cost["rate_date"] is None) != (cost["source"] != "rate_table")
    ):
        raise Invalid("bounds")


def _keys(value: Any, keys: frozenset[str]) -> None:
    if type(value) is not dict or value.keys() != keys:
        raise Invalid("shape")


def _text(value: Any, pattern: re.Pattern[str]) -> None:
    if type(value) is not str or pattern.fullmatch(value) is None:
        raise Invalid("shape")


def _choice(value: Any, allowed: frozenset[str]) -> None:
    if type(value) is not str or value not in allowed:
        raise Invalid("shape")


def _date(value: Any) -> None:
    _text(value, _DATE)
    try:
        dt.date.fromisoformat(value)
    except ValueError:
        raise Invalid("shape") from None


def _bounded(value: Any, high: int, types: tuple[type, ...]) -> None:
    """Null, or a finite value of exactly one of `types` in 0..high; a boolean
    is never a number."""
    if value is None:
        return
    if type(value) is float and not math.isfinite(value):
        raise Invalid("bounds")
    if type(value) not in types:
        raise Invalid("shape")
    if not 0 <= value <= high:
        raise Invalid("bounds")
