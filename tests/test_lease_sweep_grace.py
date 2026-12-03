"""The lease sweep after a store outage or a stall of its own loop.

2026-10-17 18:47: PostgreSQL crash-recovered for ~70 s while the plane kept
running; heartbeats answered 503, and the first sweep after recovery fenced
every running job (five, hours of agent work). The restart grace (C26) only
covers the process being down, so the sweep now grants the same window on
its first pass after a `StateStoreError` or after more than one lease
window without a successful pass, and fences on the pass after that.
"""

import asyncio
import contextlib

import pytest

from atc import app as app_module
from atc.db import StoreUnavailable


class _Store:
    def __init__(self, failures: int = 0):
        self.failures = failures
        self.calls: list[str] = []

    def expire(self, db, *, on_cancel=None):
        if self.failures:
            self.failures -= 1
            self.calls.append("expire:unavailable")
            raise StoreUnavailable("PostgreSQL is unavailable")
        self.calls.append("expire")
        return 0

    def grace(self, db, lease_seconds):
        self.calls.append(f"grace:{lease_seconds}")
        return 3


async def _run_sweeps(monkeypatch, store, passes: int, clock):
    sleeps = 0

    async def sleep(_seconds):
        nonlocal sleeps
        sleeps += 1
        if sleeps > passes:
            raise asyncio.CancelledError

    monkeypatch.setattr(app_module, "expire_leases", store.expire)
    monkeypatch.setattr(app_module, "grant_restart_grace", store.grace)
    monkeypatch.setattr(app_module.asyncio, "sleep", sleep)
    with pytest.raises(asyncio.CancelledError):
        await app_module._sweep_leases(object(), None, 60, clock)


def test_the_first_sweep_after_a_store_outage_extends_instead_of_fencing(
    monkeypatch,
):
    store = _Store(failures=1)
    asyncio.run(_run_sweeps(monkeypatch, store, 5, lambda: 0.0))
    # The first pass that reaches the store after the outage extends; it does
    # not fence, even though the store answered again.
    assert store.calls == [
        "expire:unavailable",
        "grace:60",
        "expire",
        "expire",
        "expire",
    ]


def test_a_stall_longer_than_a_lease_window_extends_once(monkeypatch):
    now = {"t": 0.0}
    # init, (check, renew) per pass: the third check sees 90 s without a pass.
    ticks = iter([0.0, 0.0, 5.0, 5.0, 10.0, 100.0, 100.0, 105.0, 110.0])

    def clock():
        with contextlib.suppress(StopIteration):
            now["t"] = next(ticks)
        return now["t"]

    store = _Store()
    asyncio.run(_run_sweeps(monkeypatch, store, 4, clock))
    assert store.calls == ["expire", "expire", "grace:60", "expire"]


def test_grace_refused_by_the_store_is_retried_on_the_next_sweep(monkeypatch):
    store = _Store(failures=1)
    first = {"done": False}

    def grace(db, lease_seconds):
        if not first["done"]:
            first["done"] = True
            store.calls.append("grace:unavailable")
            raise StoreUnavailable("PostgreSQL is unavailable")
        return store.grace(db, lease_seconds)

    monkeypatch.setattr(app_module, "grant_restart_grace", grace)
    sleeps = 0

    async def sleep(_seconds):
        nonlocal sleeps
        sleeps += 1
        if sleeps > 4:
            raise asyncio.CancelledError

    monkeypatch.setattr(app_module, "expire_leases", store.expire)
    monkeypatch.setattr(app_module.asyncio, "sleep", sleep)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(app_module._sweep_leases(object(), None, 60, lambda: 0.0))
    assert store.calls == [
        "expire:unavailable",
        "grace:unavailable",
        "grace:60",
        "expire",
    ]
