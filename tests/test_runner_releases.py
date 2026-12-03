"""The latest published runner version (control spec 028 US3, S3.1 to S3.3).

The fake index (`tests/fakegithub.py`, `INDEX`) answers `runner_version`
through the injected transport; nothing here reaches PyPI.
"""

from __future__ import annotations

import datetime as dt
import itertools
import logging
import threading
import time

import httpx

from atc import runner_releases, scheduler
from atc.runner_releases import RunnerReleases
from tests.conftest import requires_db
from tests.fakegithub import INDEX
from tests.runnerworld import _runner

pytestmark = requires_db

T0 = dt.datetime(2026, 10, 11, 12, tzinfo=dt.UTC)
REPOS = ["acme/api", "acme/control"]


def _svc(api):
    return api.app.state.services


def _latest(api):
    svc = _svc(api)
    with svc.database().transaction() as conn:
        return svc.releases.latest(conn)


def _messages(caplog):
    return [r.getMessage() for r in caplog.records if r.name == "atc.runner_releases"]


def test_the_index_is_polled_on_the_first_tick_then_hourly_and_failures_keep_the_value(
    api, caplog
):
    caplog.set_level(logging.INFO, logger="atc")
    timers, svc = scheduler.Timers(), _svc(api)
    assert _latest(api) == (None, None)

    assert timers.tick(svc, T0)["runner_release"] == "0.2.3"
    assert api.fake.index_requests == 1
    version, checked = _latest(api)
    assert version == "0.2.3" and checked is not None

    # Within the hour the index is not asked again.
    assert timers.tick(svc, T0 + dt.timedelta(minutes=59))["runner_release"] is None
    assert api.fake.index_requests == 1

    # Unreachable, then garbage: each hourly check fails and the value stands.
    api.fake.runner_version = None
    assert timers.tick(svc, T0 + dt.timedelta(hours=1))["runner_release"] is None
    api.fake.index_body = b"<html>index-body-canary</html>"
    assert timers.tick(svc, T0 + dt.timedelta(hours=2))["runner_release"] is None
    assert api.fake.index_requests == 3
    assert _latest(api) == ("0.2.3", checked)

    # Recovery stores the newer version and the new check time.
    api.fake.index_body, api.fake.runner_version = None, "0.2.4"
    assert timers.tick(svc, T0 + dt.timedelta(hours=3))["runner_release"] == "0.2.4"
    version, rechecked = _latest(api)
    assert version == "0.2.4" and rechecked >= checked

    assert _messages(caplog) == [
        "runner release check: ok",
        "runner release check: failed http 503",
        "runner release check: failed unparsable",
        "runner release check: ok",
    ]
    assert "index-body-canary" not in caplog.text


class _Trickle(httpx.SyncByteStream):
    def __iter__(self):
        yield from (bytes([b]) for b in b'{"info": {"version": "0.3.0"}}')


def _trickling(request):
    return httpx.Response(200, stream=_Trickle())


def test_a_prerelease_or_unparsable_version_is_not_stored(api, caplog, monkeypatch):
    caplog.set_level(logging.INFO, logger="atc")
    svc = _svc(api)
    assert svc.releases.poll(svc) == "0.2.3"
    for version in (
        "0.3.0rc1",
        "0.3.0.dev1",
        "v0.3.0",
        "0.3.0-beta",
        "0.3.",
        "",
        "autop-runner/0.3.0",
        "1." * 40 + "1",
        3,
        None,
    ):
        api.fake.index_body = httpx.Response(
            200, json={"info": {"version": version}}
        ).content
        assert svc.releases.poll(svc) is None, version
    for body in (b"[]", b'{"info": null}', b'{"info": {}}', b"not json"):
        api.fake.index_body = body
        assert svc.releases.poll(svc) is None, body
    assert _latest(api)[0] == "0.2.3"

    # A slow index times out (10 s by default) and changes nothing either.
    def slow(request):
        raise httpx.ReadTimeout("timed out", request=request)

    slow_index = RunnerReleases(INDEX, transport=httpx.MockTransport(slow))
    try:
        assert slow_index._client.timeout.read == 10.0
        assert slow_index.poll(svc) is None
    finally:
        slow_index.close()
    assert _messages(caplog)[-1] == "runner release check: failed ReadTimeout"

    # Each chunk inside its read timeout, the whole answer past 10 s.
    clock = itertools.count(0, 6)
    monkeypatch.setattr(runner_releases, "_clock", lambda: next(clock))
    trickle = RunnerReleases(INDEX, transport=httpx.MockTransport(_trickling))
    try:
        assert trickle.poll(svc) is None
    finally:
        trickle.close()
    assert _messages(caplog)[-1] == "runner release check: failed slow"
    assert _latest(api)[0] == "0.2.3"
    assert "0.3.0rc1" not in caplog.text


class _LateEnd(httpx.SyncByteStream):
    def __init__(self, late: threading.Event) -> None:
        self.late = late

    def __iter__(self):
        yield b'{"info": {"version": "0.3.0"}}'
        self.late.wait(5)  # the whole body is in; its end is not


def test_a_late_header_or_terminating_chunk_is_past_the_deadline(api, caplog):
    caplog.set_level(logging.INFO, logger="atc")
    svc = _svc(api)
    assert svc.releases.poll(svc) == "0.2.3"
    late = threading.Event()

    def late_headers(request):
        late.wait(5)
        return httpx.Response(200, json={"info": {"version": "0.3.0"}})

    def late_end(request):
        return httpx.Response(200, stream=_LateEnd(late))

    try:
        for handler in (late_headers, late_end):
            index = RunnerReleases(
                INDEX, transport=httpx.MockTransport(handler), timeout=0.2
            )
            started = time.monotonic()
            assert index.poll(svc) is None, handler.__name__
            assert time.monotonic() - started < 2, handler.__name__
            assert _messages(caplog)[-1] == "runner release check: failed slow"
            index.close()
    finally:
        late.set()
    assert _latest(api)[0] == "0.2.3"


def _registered(api, who, name, build_tag):
    info, runner = _runner(api, who, name)
    r = runner.register(repos_ready=REPOS, build_tag=build_tag)
    assert r.status_code == 200, r.text
    return info["id"]


def test_runner_json_carries_versions_and_update_available(runner_world):
    api, alice, _ = runner_world
    behind = _registered(api, alice, "behind", "autop-runner/0.2.2")
    current = _registered(api, alice, "current", "autop-runner/0.2.3")
    ahead = _registered(api, alice, "ahead", "autop-runner/0.10.0")
    dev = _registered(api, alice, "dev", "autop-runner/test")
    pending, _ = _runner(api, alice, "pending")

    # Nothing cached yet: no runner has an update.
    before = {r["id"]: r for r in alice.get(alice.ws("/runners")).json()}
    assert before[behind]["version"] == "0.2.2"
    assert before[behind]["latest_version"] is None
    assert not any(r["update_available"] for r in before.values())

    svc = _svc(api)
    assert svc.releases.poll(svc) == "0.2.3"
    runners = {r["id"]: r for r in alice.get(alice.ws("/runners")).json()}
    shown = {
        rid: (r["version"], r["latest_version"], r["update_available"])
        for rid, r in runners.items()
    }
    assert shown == {
        behind: ("0.2.2", "0.2.3", True),
        current: ("0.2.3", "0.2.3", False),
        ahead: ("0.10.0", "0.2.3", False),  # dotted integers, not strings
        dev: (None, "0.2.3", False),
        pending["id"]: (None, "0.2.3", False),
    }

    # The single-runner routes carry the same fields.
    one = alice.get(alice.ws(f"/runners/{behind}")).json()
    assert (one["version"], one["latest_version"], one["update_available"]) == (
        "0.2.2",
        "0.2.3",
        True,
    )
    r = alice.post(alice.ws(f"/runners/{behind}/drain"), json={"drain": True})
    assert r.status_code == 200, r.text
    assert r.json()["update_available"] is True
