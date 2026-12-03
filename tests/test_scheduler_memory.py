"""The scheduler's resident-memory line (control C76): the 2026-10-20 OOM
kills left no memory trace in the plane's own log."""

from __future__ import annotations

import datetime as dt
import logging
from pathlib import Path

from atc import scheduler


def test_resident_bytes_reads_statm_pages(monkeypatch):
    monkeypatch.setattr(
        Path, "read_text", lambda self: "370000 54272 9000 1 0 60000 0\n"
    )
    monkeypatch.setattr(scheduler.os, "sysconf", lambda name: 4096)
    assert scheduler.resident_bytes() == 54272 * 4096


def test_resident_bytes_is_none_without_procfs(monkeypatch):
    def missing(self):
        raise FileNotFoundError(self)

    monkeypatch.setattr(Path, "read_text", missing)
    assert scheduler.resident_bytes() is None


def test_the_memory_line_is_logged_every_ten_minutes(monkeypatch, caplog):
    monkeypatch.setattr(scheduler, "resident_bytes", lambda: 212 * 1024 * 1024)
    timers = scheduler.Timers()
    start = dt.datetime(2026, 10, 20, 9, 55, tzinfo=dt.UTC)
    with caplog.at_level(logging.INFO, logger="atc.scheduler"):
        assert timers._memory(start) == 212 * 1024 * 1024
        assert timers._memory(start + dt.timedelta(seconds=599)) is None
        assert timers._memory(start + dt.timedelta(seconds=600)) is not None
    assert [r.getMessage() for r in caplog.records] == ["memory: rss 212 MB"] * 2


def test_no_line_without_a_reading(monkeypatch, caplog):
    monkeypatch.setattr(scheduler, "resident_bytes", lambda: None)
    timers = scheduler.Timers()
    with caplog.at_level(logging.INFO, logger="atc.scheduler"):
        assert timers._memory(dt.datetime.now(dt.UTC)) is None
    assert caplog.records == []
