"""Service-information snapshot validation (spec 004 US4, contract §2):
pure checks of `atc.store.service_info.validate` and `strip`."""

from __future__ import annotations

import copy
import math

import pytest

from atc.protocol import SERVICE_INFO
from atc.store.service_info import MAX_BYTES, Invalid, strip, validate


def _invocation(n: int = 1, **over) -> dict:
    return {
        "id": f"i{n}",
        "runtime": "claude",
        "model": "claude-fable-5-1",
        "model_source": "actual",
        "effort": "high",
        "thinking_tokens": None,
        "reasoning_source": "configured",
        "turns": 12,
        "tokens": {
            "input": 100,
            "output": 20,
            "cache_read": None,
            "cache_creation": None,
        },
        "cost": {"usd": 0.0123, "source": "provider_reported", "rate_date": None},
        "state": "finished",
    } | over


def _snapshot(*invocations: dict) -> dict:
    return {
        "version": 1,
        "final": False,
        "truncated": False,
        "invocations": list(invocations) or [_invocation()],
    }


def _inv(snapshot: dict) -> dict:
    return snapshot["invocations"][0]


def test_validate_accepts_the_contract_example_unchanged():
    snapshot = _snapshot()
    assert validate(copy.deepcopy(snapshot)) == snapshot


@pytest.mark.parametrize(
    "invocation",
    [
        _invocation(model=None, model_source="unavailable"),
        _invocation(model="gpt-5.1-codex[high]@v2/x+y:z", model_source="configured"),
        _invocation(cost={"usd": None, "source": "unavailable", "rate_date": None}),
        _invocation(cost={"usd": 0, "source": "rate_table", "rate_date": "2026-10-02"}),
        _invocation(
            cost={"usd": 10**6, "source": "provider_reported", "rate_date": None}
        ),
        _invocation(effort=None, reasoning_source="not_applicable", turns=None),
        _invocation(thinking_tokens=10**9, turns=10**6, state="interrupted"),
        _invocation(
            tokens={"input": 0, "output": 10**12, "cache_read": 0, "cache_creation": 5}
        ),
    ],
)
def test_validate_accepts_every_allowed_form(invocation):
    snapshot = _snapshot(invocation)
    assert validate(copy.deepcopy(snapshot)) == snapshot


def test_validate_accepts_zero_and_thirty_two_invocations():
    assert validate(_snapshot() | {"invocations": []})["invocations"] == []
    full = _snapshot(*(_invocation(n) for n in range(1, 33)))
    full["truncated"] = True
    assert validate(copy.deepcopy(full)) == full


def _set(path: str, value):
    """A mutation of the valid snapshot: `a.b.c` from the root, `inv.x` into
    the first invocation."""

    def mutate(snapshot: dict) -> dict:
        keys = path.split(".")
        node = _inv(snapshot) if keys[0] == "inv" else snapshot
        keys = keys[1:] if keys[0] == "inv" else keys
        for key in keys[:-1]:
            node = node[key]
        node[keys[-1]] = value
        return snapshot

    return mutate


def _drop(path: str):
    def mutate(snapshot: dict) -> dict:
        keys = path.split(".")
        node = _inv(snapshot)
        for key in keys[1:-1]:
            node = node[key]
        del node[keys[-1]]
        return snapshot

    return mutate


def _many(n: int):
    def mutate(snapshot: dict) -> dict:
        snapshot["invocations"] = [_invocation(i) for i in range(1, n + 1)]
        return snapshot

    return mutate


def _duplicate_id(snapshot: dict) -> dict:
    snapshot["invocations"] = [_invocation(1), _invocation(2, id="i1")]
    return snapshot


def _oversize(snapshot: dict) -> dict:
    snapshot["padding"] = "x" * MAX_BYTES
    return snapshot


def _whole(value):
    return lambda _snapshot: value


REJECTIONS = {
    # unknown, missing and wrongly typed keys
    "unknown top-level key": (_set("extra", 1), "shape"),
    "unknown invocation key": (_set("inv.prompt", "hello"), "shape"),
    "unknown token key": (_set("inv.tokens.reasoning", 1), "shape"),
    "unknown cost key": (_set("inv.cost.url", "https://x"), "shape"),
    "missing invocation key": (_drop("inv.state"), "shape"),
    "missing token key": (_drop("inv.tokens.cache_creation"), "shape"),
    "not an object": (_whole(["version", 1]), "shape"),
    "invocation not an object": (_set("invocations", ["i1"]), "shape"),
    "invocations not a list": (_set("invocations", {"i1": {}}), "shape"),
    "tokens not an object": (_set("inv.tokens", 120), "shape"),
    # booleans are never numbers
    "bool as integer": (_set("inv.turns", True), "shape"),
    "bool as token count": (_set("inv.tokens.input", False), "shape"),
    "bool as number": (_set("inv.cost.usd", True), "shape"),
    "integer as boolean": (_set("final", 1), "shape"),
    "string as integer": (_set("inv.turns", "12"), "shape"),
    # negative, fractional, out of range, non-finite
    "negative token count": (_set("inv.tokens.output", -1), "bounds"),
    "negative cost": (_set("inv.cost.usd", -0.01), "bounds"),
    "fractional integer": (_set("inv.turns", 1.5), "shape"),
    "integral float as integer": (_set("inv.tokens.input", 100.0), "shape"),
    "turns above bound": (_set("inv.turns", 10**6 + 1), "bounds"),
    "thinking tokens above bound": (_set("inv.thinking_tokens", 10**9 + 1), "bounds"),
    "tokens above bound": (_set("inv.tokens.cache_read", 10**12 + 1), "bounds"),
    "cost above bound": (_set("inv.cost.usd", 10**6 + 0.01), "bounds"),
    "NaN cost": (_set("inv.cost.usd", math.nan), "bounds"),
    "infinite cost": (_set("inv.cost.usd", math.inf), "bounds"),
    "infinite integer": (_set("inv.turns", -math.inf), "bounds"),
    # patterns and lengths
    "id pattern": (_set("inv.id", "i 1"), "shape"),
    "empty id": (_set("inv.id", ""), "shape"),
    "id too long": (_set("inv.id", "i" * 65), "shape"),
    "id with trailing newline": (_set("inv.id", "i1\n"), "shape"),
    "runtime pattern": (_set("inv.runtime", "Claude"), "shape"),
    "runtime too long": (_set("inv.runtime", "c" * 41), "shape"),
    "model pattern": (_set("inv.model", "claude fable"), "shape"),
    "model too long": (_set("inv.model", "m" * 121), "shape"),
    "effort pattern": (_set("inv.effort", "high!"), "shape"),
    "effort too long": (_set("inv.effort", "e" * 41), "shape"),
    "non-ASCII digit in id": (_set("inv.id", "i" + chr(0x661)), "shape"),
    "lone surrogate": (_set("inv.model", "m" + chr(0xD800)), "shape"),
    "model source value": (_set("inv.model_source", "guessed"), "shape"),
    "reasoning source value": (_set("inv.reasoning_source", "auto"), "shape"),
    "state value": (_set("inv.state", "done"), "shape"),
    "cost source value": (_set("inv.cost.source", "estimate"), "shape"),
    "rate date pattern": (_set("inv.cost.rate_date", "2026/10/02"), "shape"),
    "rate date not a date": (_set("inv.cost.rate_date", "2026-13-45"), "shape"),
    # snapshot-level limits
    "duplicate invocation id": (_duplicate_id, "shape"),
    "33 invocations": (_many(33), "shape"),
    "version 2": (_set("version", 2), "version"),
    "version as string": (_set("version", "1"), "version"),
    "version as boolean": (_set("version", True), "version"),
    "missing version": (
        lambda s: {k: v for k, v in s.items() if k != "version"},
        "version",
    ),
    "over 32 KiB": (_oversize, "size"),
    # null rules
    "null model with an actual source": (_set("inv.model", None), "bounds"),
    "model with an unavailable source": (
        _set("inv.model_source", "unavailable"),
        "bounds",
    ),
    "null cost with a reported source": (_set("inv.cost.usd", None), "bounds"),
    "cost with an unavailable source": (
        _set("inv.cost.source", "unavailable"),
        "bounds",
    ),
    "rate date without the rate table": (
        _set("inv.cost.rate_date", "2026-10-02"),
        "bounds",
    ),
    "rate table without a rate date": (_set("inv.cost.source", "rate_table"), "bounds"),
}


@pytest.mark.parametrize(
    ("mutate", "reason"), list(REJECTIONS.values()), ids=list(REJECTIONS)
)
def test_validate_rejects(mutate, reason):
    with pytest.raises(Invalid) as caught:
        validate(mutate(_snapshot()))
    assert caught.value.reason == reason
    # The exception carries the bounded reason code and nothing of the payload.
    assert str(caught.value) == reason
    assert caught.value.args == (reason,)


def test_strip_removes_the_member_and_returns_the_accepted_snapshot():
    snapshot = _snapshot()
    event = {
        "sequence": 3,
        "kind": "detail",
        "detail": {"num_turns": 12, "service_info": snapshot},
        "occurred_at": None,
    }
    stored, accepted = strip(event, SERVICE_INFO)
    assert accepted == snapshot
    assert stored == {**event, "detail": {"num_turns": 12}}
    assert "service_info" in event["detail"]  # the caller's event is not mutated


@pytest.mark.parametrize(
    ("kind", "protocol", "value", "reason"),
    [
        ("log", SERVICE_INFO, _snapshot(), "kind"),
        ("progress", SERVICE_INFO, _snapshot(), "kind"),
        ("detail", SERVICE_INFO - 1, _snapshot(), "protocol"),
        ("detail", None, _snapshot(), "protocol"),
        ("detail", SERVICE_INFO, {"version": 2}, "version"),
        ("detail", SERVICE_INFO, "ghp_" + "a" * 36, "shape"),
    ],
)
def test_strip_rejects_with_a_bounded_reason(kind, protocol, value, reason):
    event = {"sequence": 1, "kind": kind, "detail": {"m": "x", "service_info": value}}
    stored, accepted = strip(event, protocol)
    assert accepted is None
    assert stored["detail"] == {"m": "x", "service_info_rejected": reason}


def test_strip_drops_a_runner_supplied_rejection_reason():
    forged = {"service_info_rejected": "x" * 8_000, "num_turns": 2}
    event = {"sequence": 1, "kind": "detail", "detail": forged}
    assert strip(event, SERVICE_INFO) == ({**event, "detail": {"num_turns": 2}}, None)
    event["detail"] = forged | {"service_info": _snapshot()}
    assert strip(event, SERVICE_INFO) == (
        {**event, "detail": {"num_turns": 2}},
        _snapshot(),
    )
    event["detail"] = forged | {"service_info": {"version": 2}}
    stored, _ = strip(event, SERVICE_INFO)
    assert stored["detail"] == {"num_turns": 2, "service_info_rejected": "version"}
    # Below the feature an event without the member is stored as before.
    event["detail"] = forged
    assert strip(event, SERVICE_INFO - 1) == (event, None)
    event["detail"] = forged | {"service_info": _snapshot()}
    stored, _ = strip(event, SERVICE_INFO - 1)
    assert stored["detail"] == {"num_turns": 2, "service_info_rejected": "protocol"}


def test_strip_leaves_an_event_without_the_member_alone():
    event = {"sequence": 1, "kind": "detail", "detail": {"num_turns": 2}}
    assert strip(event, SERVICE_INFO) == (event, None)
    assert strip({"sequence": 2, "kind": "log"}, 1) == (
        {"sequence": 2, "kind": "log"},
        None,
    )
