"""US4: live job streams revalidate sessions and workspace access."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pytest

from atc.api import v1_console
from atc.api.deps import Ctx, Scope
from atc.auth import sessions
from atc.db import StoreUnavailable
from atc.store.workspace_access import WorkspaceAccessStore
from tests.conftest import requires_db
from tests.world import World

pytestmark = requires_db


def _event(sequence: int, line: str) -> dict:
    return {"sequence": sequence, "kind": "log", "detail": {"line": line}}


def _message(raw: str | bytes) -> tuple[str | None, str, dict]:
    if isinstance(raw, bytes):
        raw = raw.decode()
    fields = {}
    for line in raw.splitlines():
        if ":" not in line or line.startswith(":"):
            continue
        name, _, value = line.partition(":")
        fields[name] = value.strip()
    return fields.get("id"), fields["event"], json.loads(fields["data"])


def _messages(text: str) -> list[tuple[str | None, str, dict]]:
    return [
        _message(block)
        for block in text.split("\n\n")
        if any(line.startswith("event:") for line in block.splitlines())
    ]


@pytest.fixture
def shared_stream(api):
    world = World(api)
    api.fake.add_user("bob", 43)
    viewer = api.sign_in("bob")
    access = WorkspaceAccessStore(api.db)
    assert access.grant_viewer(
        world.workspace_id,
        viewer.me["tenant"]["id"],
        owner_github_user_id=42,
        operator="acceptance-test",
        reason="US4 live stream authorization",
    )
    created = world.create("noop")
    lease = world.runner.claim().json()["job"]
    assert lease["job_id"] == created["id"]
    return SimpleNamespace(
        api=api,
        world=world,
        viewer=viewer,
        access=access,
        job_id=created["id"],
        lease=lease,
    )


def _scope(state, actor) -> Scope:
    svc = state.api.app.state.services
    cookie = actor.client.cookies.get(sessions.session_cookie_name(svc.settings))
    assert cookie is not None
    session_hash = sessions.token_hash(cookie)
    tenant = svc.identity.session_tenant(session_hash)
    assert tenant is not None
    access = WorkspaceAccessStore(state.api.db).workspace(
        tenant.id, state.world.workspace_id
    )
    assert access is not None
    return Scope(
        ctx=Ctx(
            svc=svc,
            tenant=tenant,
            csrf=actor.csrf,
            session_hash=session_hash,
        ),
        workspace=access.workspace,
        role=access.role,
    )


def _stream(state, scope: Scope, *, after: str | None = None):
    return v1_console.job_event_stream(state.job_id, after, None, scope).body_iterator


def test_revoke_between_stream_events(shared_stream):
    state = shared_stream
    secret = "ghs_" + "S" * 36
    assert (
        state.world.runner.lease(
            state.lease,
            "events",
            events=[_event(1, secret), _event(2, "must-not-follow-revocation")],
        ).status_code
        == 200
    )
    scope = _scope(state, state.viewer)

    async def revoke_between_events() -> list[str | bytes]:
        iterator = _stream(state, scope)
        retry = await anext(iterator)
        first = await anext(iterator)
        assert _message(first)[0:2] == ("1:0", "job-event")
        assert state.access.revoke_viewer(
            state.world.workspace_id,
            state.viewer.me["tenant"]["id"],
            owner_github_user_id=42,
            operator="acceptance-test",
            reason="S4.1 revoke between queued events",
        )
        revoked = await anext(iterator)
        with pytest.raises(StopAsyncIteration):
            await anext(iterator)
        return [retry, first, revoked]

    output = asyncio.run(revoke_between_events())
    assert _message(output[-1]) == (None, "end", {"state": "access_revoked"})
    rendered = "".join(
        part.decode() if isinstance(part, bytes) else part for part in output
    )
    assert secret not in rendered
    assert "must-not-follow-revocation" not in rendered
    assert (
        state.viewer.get(
            f"/api/v1/workspaces/{state.world.workspace_id}/jobs/"
            f"{state.job_id}/events/stream"
        ).status_code
        == 404
    )
    assert state.world.state(state.job_id)["state"] == "leased"


def test_idle_expired_and_unavailable_stream_fail_closed(shared_stream, monkeypatch):
    state = shared_stream
    real_check = v1_console.current_workspace_read_access
    real_page = v1_console._page

    async def idle_loss(scope: Scope, lose_access) -> list[str | bytes]:
        sleeps = []

        async def lose_on_poll(seconds: float) -> None:
            sleeps.append(seconds)
            lose_access()

        monkeypatch.setattr(v1_console.asyncio, "sleep", lose_on_poll)
        iterator = _stream(state, scope, after="1:0")
        output = [await anext(iterator), await anext(iterator)]
        with pytest.raises(StopAsyncIteration):
            await anext(iterator)
        assert sleeps == [v1_console.POLL_SECONDS]
        return output

    expired_scope = _scope(state, state.viewer)
    expired = asyncio.run(
        idle_loss(
            expired_scope,
            lambda: state.api.db.execute(
                "UPDATE sessions SET expires_at = CURRENT_TIMESTAMP - INTERVAL '1s' "
                "WHERE token_hash = %s",
                (expired_scope.ctx.session_hash,),
            ),
        )
    )
    assert _message(expired[-1]) == (None, "end", {"state": "access_revoked"})
    assert state.viewer.get("/api/v1/me").status_code == 401

    active = state.api.sign_in("bob")
    revoked_scope = _scope(state, active)
    revoked = asyncio.run(
        idle_loss(
            revoked_scope,
            lambda: revoked_scope.ctx.svc.identity.revoke_session(
                revoked_scope.ctx.session_hash
            ),
        )
    )
    assert _message(revoked[-1]) == (None, "end", {"state": "access_revoked"})
    assert active.get("/api/v1/me").status_code == 401

    available = state.api.sign_in("bob")
    available_scope = _scope(state, available)
    checks = 0
    page_reads = 0

    def unavailable_after_open(ctx, workspace_id):
        nonlocal checks
        checks += 1
        if checks > 1:
            raise StoreUnavailable("secret database diagnostic")
        return real_check(ctx, workspace_id)

    def counted_page(*args):
        nonlocal page_reads
        page_reads += 1
        return real_page(*args)

    async def no_wait(seconds: float) -> None:
        assert seconds == v1_console.POLL_SECONDS

    monkeypatch.setattr(
        v1_console, "current_workspace_read_access", unavailable_after_open
    )
    monkeypatch.setattr(v1_console, "_page", counted_page)
    monkeypatch.setattr(v1_console.asyncio, "sleep", no_wait)

    async def unavailable_poll() -> list[str | bytes]:
        iterator = _stream(state, available_scope, after="1:0")
        output = [await anext(iterator)]
        with pytest.raises(StopAsyncIteration):
            await anext(iterator)
        return output

    unavailable = asyncio.run(unavailable_poll())
    assert unavailable == ["retry: 2000\n\n"]
    assert checks == 2 and page_reads == 1
    assert "secret database diagnostic" not in str(unavailable)
    assert state.world.state(state.job_id)["state"] == "leased"


def test_authorized_cursor_terminal_and_foreign_job(shared_stream, monkeypatch):
    state = shared_stream
    secret = "ghs_" + "R" * 36
    assert (
        state.world.runner.lease(
            state.lease,
            "events",
            events=[
                _event(1, "one"),
                _event(2, secret),
                _event(3, "three"),
                _event(4, "four"),
            ],
        ).status_code
        == 200
    )
    assert (
        state.world.runner.lease(state.lease, "complete", outcome={}).status_code == 200
    )

    real_page = v1_console._page
    page_sizes = []

    def bounded_page(*args):
        page = real_page(*args)
        page_sizes.append(len(page["events"]))
        return page

    monkeypatch.setattr(v1_console, "PAGE_LIMIT", 2)
    monkeypatch.setattr(v1_console, "_page", bounded_page)
    url = (
        f"/api/v1/workspaces/{state.world.workspace_id}/jobs/"
        f"{state.job_id}/events/stream"
    )
    owner = state.world.who.get(url)
    viewer = state.viewer.get(url)
    assert owner.status_code == viewer.status_code == 200
    assert (
        owner.headers["cache-control"] == viewer.headers["cache-control"] == "no-store"
    )
    assert _messages(viewer.text) == _messages(owner.text)

    messages = _messages(viewer.text)
    event_ids = [event_id for event_id, kind, _ in messages if kind == "job-event"]
    assert event_ids == ["1:0", "1:1", "1:2", "1:3", "1:4", "1:5"]
    assert messages[-1] == (None, "end", {"state": "succeeded"})
    assert secret not in viewer.text and "[redacted]" in viewer.text
    assert page_sizes and max(page_sizes) <= 2 and page_sizes.count(2) >= 4
    assert v1_console.STREAM_SECONDS == 55.0 and v1_console.POLL_SECONDS == 1.0

    resumed = state.viewer.get(url, headers={"Last-Event-ID": "1:2"})
    resumed_messages = _messages(resumed.text)
    resumed_ids = [
        event_id for event_id, kind, _ in resumed_messages if kind == "job-event"
    ]
    assert resumed_ids == ["1:3", "1:4", "1:5"]
    assert resumed_messages[-1] == (None, "end", {"state": "succeeded"})

    foreign = state.viewer.get(state.viewer.ws(f"/jobs/{state.job_id}/events/stream"))
    assert foreign.status_code == 404
    assert foreign.headers["content-type"].startswith("application/json")
    assert "x-accel-buffering" not in foreign.headers
