"""Console endpoints added in phase 5: the resumable job-event stream
(FR-040), re-run, job filters, and the read-only organisation board."""

from __future__ import annotations

import datetime as dt

import pytest

from atc.api import v1_console, v1_runners
from atc.db import Database
from atc.protocol import SERVICE_INFO
from atc.store import JobStore, prune_event_details
from atc.store.service_info import job_spend
from tests.conftest import requires_db
from tests.harness import RunnerClient
from tests.world import APP, CONTROL, World

pytestmark = requires_db


@pytest.fixture(autouse=True)
def _fresh_board_cache():
    v1_console._board_cache.clear()
    yield
    v1_console._board_cache.clear()


def _ev(n: int, **detail):
    return {"sequence": n, "kind": "log", "detail": detail or {"line": f"line {n}"}}


def _noop(w: World):
    created = w.who.post(
        w.who.ws(f"/projects/{w.project}/jobs"), json={"kind": "noop"}
    ).json()
    claimed = w.runner.claim().json()["job"]
    assert claimed["job_id"] == created["id"]
    return created, claimed


def _sse_events(text: str) -> list[tuple[str | None, str, str]]:
    """(id, event, data) of every SSE message; comments and retry skipped."""
    out = []
    for block in text.split("\n\n"):
        fields: dict[str, str] = {}
        for line in block.splitlines():
            if line.startswith(":") or ":" not in line:
                continue
            name, _, value = line.partition(":")
            fields[name] = value.strip()
        if "event" in fields:
            out.append((fields.get("id"), fields["event"], fields["data"]))
    return out


def test_events_page_resumes_from_a_cursor(api):
    w = World(api)
    job, lease = _noop(w)
    secret = "ghs_" + "A" * 36
    r = w.runner.lease(lease, "events", events=[_ev(1), _ev(2, line=secret), _ev(3)])
    assert r.status_code == 200, r.text
    url = w.who.ws(f"/jobs/{job['id']}/events")

    first = w.who.get(url).json()
    kinds = [(e["attempt"], e["sequence"], e["kind"]) for e in first["events"]]
    assert kinds[0] == (1, 0, "claimed")  # the plane's own claim event
    assert [e["sequence"] for e in first["events"]] == [0, 1, 2, 3]
    assert first["done"] is False and first["state"] == "leased"
    # Stored redacted: the stream can only ever serve the redacted text.
    assert secret not in str(first) and "[redacted]" in str(first)

    resumed = w.who.get(url, params={"after": "1:1"}).json()
    assert [e["sequence"] for e in resumed["events"]] == [2, 3]
    assert resumed["next"] == "1:3"
    empty = w.who.get(url, params={"after": resumed["next"]}).json()
    assert empty["events"] == [] and empty["next"] == "1:3"

    w.runner.lease(lease, "events", events=[_ev(4)])
    w.runner.lease(lease, "complete", outcome={})
    tail = w.who.get(url, params={"after": "1:3"}).json()
    assert next(e["sequence"] for e in tail["events"]) == 4
    assert tail["done"] is True and tail["state"] == "succeeded"

    for bad in ("x", "1", "1:y", "-1:0"):
        assert w.who.get(url, params={"after": bad}).status_code == 422


def test_event_stream_serves_sse_and_resumes_with_last_event_id(api):
    w = World(api)
    job, lease = _noop(w)
    w.runner.lease(lease, "events", events=[_ev(1), _ev(2)])
    w.runner.lease(lease, "complete", outcome={})
    url = w.who.ws(f"/jobs/{job['id']}/events/stream")

    r = w.who.get(url)
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("text/event-stream")
    assert r.headers["cache-control"] == "no-store"
    messages = _sse_events(r.text)
    ids = [m[0] for m in messages if m[1] == "job-event"]
    assert ids[:3] == ["1:0", "1:1", "1:2"]
    assert messages[-1][1] == "end" and '"succeeded"' in messages[-1][2]

    again = _sse_events(w.who.get(url, headers={"Last-Event-ID": "1:1"}).text)
    assert next(m[0] for m in again if m[1] == "job-event") == "1:2"
    # `after` works too (a fresh EventSource carries no Last-Event-ID).
    later = _sse_events(w.who.get(url, params={"after": "1:1"}).text)
    assert next(m[0] for m in later if m[1] == "job-event") == "1:2"


def test_event_stream_of_a_live_job_ends_after_its_window(api, monkeypatch):
    monkeypatch.setattr(v1_console, "STREAM_SECONDS", 0.3)
    monkeypatch.setattr(v1_console, "POLL_SECONDS", 0.05)
    w = World(api)
    job, lease = _noop(w)
    w.runner.lease(lease, "events", events=[_ev(1)])
    messages = _sse_events(w.who.get(w.who.ws(f"/jobs/{job['id']}/events/stream")).text)
    assert [m[1] for m in messages] == ["job-event", "job-event"]  # no `end`


def test_job_list_filters(api):
    w = World(api)
    job, lease = _noop(w)
    w.runner.lease(lease, "complete", outcome={})
    queued = w.who.post(
        w.who.ws(f"/projects/{w.project}/jobs"), json={"kind": "noop"}
    ).json()
    ids = lambda **q: [j["id"] for j in w.who.get(w.who.ws("/jobs"), params=q).json()]  # noqa: E731
    assert queued["id"] not in ids(state="succeeded")
    assert ids(state=["succeeded", "failed"]) == [job["id"]]
    assert set(ids(kind="noop", project_id=w.project)) == {queued["id"], job["id"]}
    assert ids(kind="implement") == []
    assert len(ids(limit=1)) == 1
    other = "00000000-0000-4000-8000-000000000000"
    assert w.who.get(w.who.ws("/jobs"), params={"project_id": other}).status_code == 404


def test_rerun_builds_a_new_job_only_from_a_terminal_one(api):
    w = World(api)
    job, lease = _noop(w)
    url = w.who.ws(f"/jobs/{job['id']}/rerun")
    live = w.who.post(url)
    assert live.status_code == 422 and "still running" in live.json()["detail"]
    w.runner.lease(lease, "complete", outcome={})
    # CSRF is enforced and a denied request creates nothing (SC-005).
    assert w.who.client.post(url).status_code == 403
    assert len(w.who.get(w.who.ws("/jobs")).json()) == 1
    r = w.who.post(url)
    assert r.status_code == 201, r.text
    assert r.json()["id"] != job["id"] and r.json()["state"] == "queued"
    assert r.json()["kind"] == "noop"


def test_rerun_of_an_implement_job_goes_through_the_builder(api):
    w = World(api)
    api.fake.issues[("acme/app", 7)] = {"number": 7, "body": "Do the thing"}
    first = w.job("implement", issue=7)
    w.runner.lease(first, "fail", outcome={"ok": False}, retryable=False)
    r = w.who.post(w.who.ws(f"/jobs/{first['job_id']}/rerun"))
    assert r.status_code == 201, r.text
    assert r.json()["kind"] == "implement" and r.json()["target"] == "acme/app#7"
    assert r.json()["id"] != first["job_id"]


def test_rerun_of_a_held_issue_is_refused_with_422_and_no_job(api):
    """Spec 026 S2.1: the re-run checks holds as a fresh trigger would, so a
    `needs-human` issue costs no agent run."""
    w = World(api)
    api.fake.issues[("acme/app", 7)] = {"number": 7, "body": "Do the thing"}
    first = w.job("implement", issue=7)
    w.runner.lease(first, "fail", outcome={"ok": False}, retryable=False)
    api.fake.issues[("acme/app", 7)]["labels"] = [{"name": "needs-human"}]
    before = len(w.who.get(w.who.ws("/jobs")).json())
    r = w.who.post(w.who.ws(f"/jobs/{first['job_id']}/rerun"))
    assert r.status_code == 422, r.text
    assert r.json()["detail"] == (
        "#7 carries the needs-human label — remove it and return the card to "
        "Todo before re-running"
    )
    assert len(w.who.get(w.who.ws("/jobs")).json()) == before


def test_comment_driven_kinds_are_not_rerun_from_the_console(api):
    w = World(api)
    job, lease = _noop(w)
    w.runner.lease(lease, "complete", outcome={})
    api.db.execute(
        "UPDATE jobs SET kind = 'address_review' WHERE id = %s", (job["id"],)
    )
    r = w.who.post(w.who.ws(f"/jobs/{job['id']}/rerun"))
    assert r.status_code == 422 and "from its comment" in r.json()["detail"]


def test_board_view_reads_the_org_board_and_caches_briefly(api):
    w = World(api)
    fake = api.fake
    fake.add_card("acme", 1, "acme/app", 7, "In Progress", priority="P1", title="Seven")
    fake.add_card("acme", 1, "acme/app", 8, "Todo", url="javascript:alert(1)")
    fake.add_card("acme", 1, "acme/app", 9, "Done", archived=True)
    url = w.who.ws(f"/projects/{w.project}/board")

    board = w.who.get(url).json()
    assert board["org"] == "acme" and board["number"] == 1
    assert board["url"] == "https://github.test/orgs/acme/projects/1"
    assert board["cached"] is False and board["truncated"] is False
    cards = {c["number"]: c for c in board["cards"]}
    assert set(cards) == {7, 8}  # archived items are not shown
    assert cards[7]["title"] == "Seven"
    assert (cards[7]["status"], cards[7]["priority"]) == ("In Progress", "P1")
    assert cards[7]["url"] == "https://github.test/acme/app/issues/7"
    assert cards[8]["url"] is None  # never an off-site or script link

    assert w.who.get(url).json()["cached"] is True
    assert fake.board_view_reads == 1
    for token in fake.inst_tokens:
        assert token not in str(board)


def test_board_that_vanished_is_a_readable_error(api):
    w = World(api)
    api.fake.boards.pop(("acme", 1))
    r = w.who.get(w.who.ws(f"/projects/{w.project}/board"))
    assert r.status_code == 422
    assert "not visible to Autop ATC" in r.json()["detail"]


def test_foreign_ids_on_console_routes_are_audited_404s(api):
    w = World(api)
    job, lease = _noop(w)
    w.runner.lease(lease, "complete", outcome={})
    api.fake.add_user("mallory", 66)
    mallory = api.sign_in("mallory")
    victim = w.workspace_id
    probes = [
        ("GET", f"/api/v1/workspaces/{victim}/jobs/{job['id']}/events"),
        ("GET", f"/api/v1/workspaces/{victim}/jobs/{job['id']}/events/stream"),
        ("GET", f"/api/v1/workspaces/{victim}/projects/{w.project}/board"),
        ("GET", f"/api/v1/workspaces/{victim}/projects/{w.project}/pulls"),
        ("POST", f"/api/v1/workspaces/{victim}/jobs/{job['id']}/rerun"),
        ("GET", mallory.ws(f"/jobs/{job['id']}/events")),
        ("GET", mallory.ws(f"/jobs/{job['id']}/events/stream")),
        ("GET", mallory.ws(f"/projects/{w.project}/board")),
        ("GET", mallory.ws(f"/projects/{w.project}/pulls")),
        ("POST", mallory.ws(f"/jobs/{job['id']}/rerun")),
        ("GET", mallory.ws(f"/jobs?project_id={w.project}")),
    ]
    for method, path in probes:
        r = mallory.client.request(method, path, headers=mallory.headers)
        assert r.status_code == 404, (method, path, r.status_code)
        assert r.json() == {"detail": "not found"}
    with api.db.transaction() as conn:
        audited = conn.execute(
            "SELECT count(*) AS n FROM audit_log a JOIN tenants t ON t.id = a.tenant_id "
            "WHERE t.login = 'mallory' AND a.action = 'not_found'"
        ).fetchone()["n"]
    assert audited == len(probes)
    # Nothing was created in alice's workspace by the rerun probes.
    assert len(w.who.get(w.who.ws("/jobs")).json()) == 1


def test_signed_out_console_routes_are_401(api):
    w = World(api)
    job, _ = _noop(w)
    anon = api.client()
    for path in (
        w.who.ws(f"/jobs/{job['id']}/events"),
        w.who.ws(f"/jobs/{job['id']}/events/stream"),
        w.who.ws(f"/projects/{w.project}/board"),
        w.who.ws(f"/projects/{w.project}/pulls"),
    ):
        assert anon.get(path).status_code == 401
    assert APP["full_name"] == "acme/app"


def test_an_unconfigured_app_is_a_fixed_503_not_a_500(api, monkeypatch):
    """A plane started without an App's keys answers the console with a
    non-secret 503 (CORS headers intact) instead of an unhandled 500."""
    w = World(api)
    apps = api.app.state.services.apps
    monkeypatch.setattr(
        apps, "_apps", {k: v for k, v in apps._apps.items() if k != "atc"}
    )
    r = w.who.post(w.who.ws("/orgs/880/verify"))
    assert r.status_code == 503
    assert r.json() == {"detail": "GitHub Apps are not configured"}


# ── job timing (spec 004 US1) ────────────────────────────────────────────────


def _at(clock: str) -> str:
    return f"2026-10-02T{clock}+00:00"


def _plane_clock(monkeypatch, clock: str) -> None:
    now = dt.datetime.fromisoformat(_at(clock))
    monkeypatch.setattr(v1_runners, "_now", lambda: now)


def _detail(w: World, job_id: str) -> dict:
    r = w.who.get(w.who.ws(f"/jobs/{job_id}"))
    assert r.status_code == 200, r.text
    return r.json()


def test_job_detail_timing_fields(api, monkeypatch):
    w = World(api)
    api.db.execute("UPDATE runners SET name = 'mac-mini'")
    job, lease = _noop(w)
    assert w.runner.lease(lease, "complete", outcome={}).status_code == 200
    api.db.execute(
        "UPDATE jobs SET created_at = %s, updated_at = %s, finished_at = %s "
        "WHERE id = %s",
        (_at("12:00:00"), _at("12:01:35"), _at("12:01:35"), job["id"]),
    )
    # `updated_at` moved after the end, as a later update would move it.
    api.db.execute(
        "UPDATE attempts SET created_at = %s, execution_ended_at = %s, "
        "updated_at = %s WHERE job_id = %s",
        (_at("12:00:30"), _at("12:01:35"), _at("12:03:00"), job["id"]),
    )
    _plane_clock(monkeypatch, "12:10:00")

    body = _detail(w, job["id"])

    assert body["timing"] == {
        "as_of": _at("12:10:00"),
        "queued_seconds": 30,
        "first_started_at": _at("12:00:30"),
        "ended_at": _at("12:01:35"),
        "execution_seconds": 65,
        "running": False,
        "heartbeat_at": None,
        "lease_expires_at": None,
    }
    (attempt,) = body["attempts"]
    assert {
        k: attempt[k]
        for k in ("runner_name", "started_at", "ended_at", "execution_seconds")
    } == {
        "runner_name": "mac-mini",
        "started_at": _at("12:00:30"),
        "ended_at": _at("12:01:35"),
        "execution_seconds": 65,
    }
    # Additive only: every field the response already had is still there with
    # its value, and nothing else was added.
    (listed,) = w.who.get(w.who.ws("/jobs")).json()
    # The list-only runner attribution (spec 024 US1) is not on the detail.
    assert listed.pop("runner")["source"] == "latest"
    assert {k: body[k] for k in listed} == listed
    assert set(body) == set(listed) | {"attempts", "actions", "timing", "spend"}
    assert body["state"] == "succeeded" and body["created_at"] == _at("12:00:00")
    assert set(attempt) == {
        "id",
        "ordinal",
        "runner_id",
        "state",
        "protocol",
        "runner_tag",
        "outcome",
        "service_info",
        "events",
        "runner_name",
        "started_at",
        "ended_at",
        "execution_seconds",
    }
    assert (attempt["ordinal"], attempt["state"]) == (1, "succeeded")
    assert [e["kind"] for e in attempt["events"]] == ["claimed", "terminal"]


def test_job_detail_timing_of_unclaimed_and_active_jobs(api, monkeypatch):
    w = World(api)
    active, _ = _noop(w)
    queued = w.who.post(
        w.who.ws(f"/projects/{w.project}/jobs"), json={"kind": "noop"}
    ).json()
    api.db.execute("UPDATE jobs SET created_at = %s", (_at("12:00:00"),))
    api.db.execute("UPDATE attempts SET created_at = %s", (_at("12:01:00"),))
    api.db.execute(
        "UPDATE leases SET heartbeat_at = %s, expires_at = %s",
        (_at("12:05:00"), _at("12:06:00")),
    )

    _plane_clock(monkeypatch, "12:05:20")
    waiting = _detail(w, queued["id"])
    assert waiting["attempts"] == []
    assert waiting["timing"] == {
        "as_of": _at("12:05:20"),
        "queued_seconds": 320,
        "first_started_at": None,
        "ended_at": None,
        "execution_seconds": None,
        "running": False,
        "heartbeat_at": None,
        "lease_expires_at": None,
    }
    body = _detail(w, active["id"])
    assert body["timing"] == {
        "as_of": _at("12:05:20"),
        "queued_seconds": 60,
        "first_started_at": _at("12:01:00"),
        "ended_at": None,
        "execution_seconds": 260,
        "running": True,
        "heartbeat_at": _at("12:05:00"),
        "lease_expires_at": _at("12:06:00"),
    }
    assert body["attempts"][0]["ended_at"] is None
    assert body["attempts"][0]["execution_seconds"] == 260

    # The lease ran out and the sweep has not fenced it yet.
    _plane_clock(monkeypatch, "12:07:00")
    assert _detail(w, queued["id"])["timing"]["queued_seconds"] == 420
    body = _detail(w, active["id"])
    assert body["timing"]["running"] is True
    assert body["timing"]["execution_seconds"] == 300
    assert body["attempts"][0]["execution_seconds"] == 300
    assert body["attempts"][0]["ended_at"] is None

    # Cancelled while queued: no start, and the end stays where it happened.
    cancel = w.who.ws(f"/jobs/{queued['id']}/cancel")
    assert w.who.post(cancel).json()["state"] == "cancelled"
    api.db.execute(
        "UPDATE jobs SET finished_at = %s WHERE id = %s",
        (_at("12:05:30"), queued["id"]),
    )
    w.who.post(cancel)
    assert _detail(w, queued["id"])["timing"] == {
        "as_of": _at("12:07:00"),
        "queued_seconds": 330,
        "first_started_at": None,
        "ended_at": _at("12:05:30"),
        "execution_seconds": None,
        "running": False,
        "heartbeat_at": None,
        "lease_expires_at": None,
    }


def test_timing_legacy_attempt_removed_runner_and_foreign_job(api, monkeypatch):
    w = World(api)
    job, lease = _noop(w)
    assert w.runner.lease(lease, "complete", outcome={}).status_code == 200
    assert _detail(w, job["id"])["attempts"][0]["runner_name"] == "mini"
    # An attempt that ended before the column existed, and a runner since removed.
    api.db.execute(
        "UPDATE attempts SET created_at = %s, updated_at = %s, "
        "execution_ended_at = NULL WHERE job_id = %s",
        (_at("12:00:30"), _at("12:01:10"), job["id"]),
    )
    api.db.execute("DELETE FROM runners")
    _plane_clock(monkeypatch, "12:10:00")

    (attempt,) = _detail(w, job["id"])["attempts"]

    assert attempt["ended_at"] == _at("12:01:10")
    assert attempt["execution_seconds"] == 40
    assert attempt["runner_name"] is None
    assert attempt["runner_id"]  # the stored id is still reported
    with api.db.transaction() as conn:
        stored = conn.execute("SELECT execution_ended_at FROM attempts").fetchone()
    assert stored["execution_ended_at"] is None  # read-time fallback, no rewrite

    api.fake.add_user("mallory", 66)
    mallory = api.sign_in("mallory")
    for path in (
        f"/api/v1/workspaces/{w.workspace_id}/jobs/{job['id']}",
        mallory.ws(f"/jobs/{job['id']}"),
    ):
        r = mallory.client.get(path, headers=mallory.headers)
        assert r.status_code == 404, (path, r.status_code)
        assert r.json() == {"detail": "not found"}


# ── job spend (spec 004 US5) ─────────────────────────────────────────────────


def _snapshot(input: int, output: int, usd: float) -> dict:
    """A final snapshot of one finished launch, as a protocol-8 runner sends it."""
    return {
        "version": 1,
        "final": True,
        "truncated": False,
        "invocations": [
            {
                "id": "i1",
                "runtime": "claude",
                "model": "claude-fable-5-1",
                "model_source": "actual",
                "effort": "high",
                "thinking_tokens": None,
                "reasoning_source": "configured",
                "turns": 3,
                "tokens": {
                    "input": input,
                    "output": output,
                    "cache_read": None,
                    "cache_creation": None,
                },
                "cost": {"usd": usd, "source": "provider_reported", "rate_date": None},
                "state": "finished",
            }
        ],
    }


def _reported(w: World, job_id: str, snapshot: dict, logs: int = 0) -> dict:
    """Claim `job_id` (protocol 8 or later), report `snapshot` and `logs` log lines,
    and complete it."""
    lease = w.runner.claim().json()["job"]
    assert lease["job_id"] == job_id and lease["protocol"] >= SERVICE_INFO
    usage = {"usage_reported": True, "service_info": snapshot}
    events = [{"sequence": 1, "kind": "detail", "detail": usage}]
    events += [_ev(n) for n in range(2, logs + 2)]
    for start in range(0, len(events), 200):
        r = w.runner.lease(lease, "events", events=events[start : start + 200])
        assert r.status_code == 200, r.text
    assert w.runner.lease(lease, "complete", outcome={}).status_code == 200
    return lease


def test_job_detail_spend_fields(api):
    w = World(api)
    job = w.who.post(
        w.who.ws(f"/projects/{w.project}/jobs"), json={"kind": "noop"}
    ).json()
    snapshot = _snapshot(100, 20, 0.0123)
    _reported(w, job["id"], snapshot)

    body = _detail(w, job["id"])

    assert body["state"] == "succeeded"
    (attempt,) = body["attempts"]
    assert attempt["service_info"] == snapshot
    assert body["spend"] == {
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
    # The snapshot is served from the attempt, never from the event that
    # carried it.
    assert all("service_info" not in e["detail"] for e in attempt["events"])


def test_spend_survives_pruning_rerun_is_separate_and_foreign_is_404(api, migrated_url):
    w = World(api)
    job = w.who.post(
        w.who.ws(f"/projects/{w.project}/jobs"), json={"kind": "noop"}
    ).json()
    lease = _reported(w, job["id"], _snapshot(100, 20, 0.0123), logs=520)
    before = _detail(w, job["id"])
    events = before["attempts"][0]["events"]
    # The response window no longer holds the event that carried the snapshot.
    assert len(events) == 500 and events[0]["sequence"] > 1
    assert before["spend"]["state"] == "final"
    assert before["spend"]["tokens"]["total"] == 120

    api.db.execute(
        "UPDATE job_events SET occurred_at = CURRENT_TIMESTAMP - INTERVAL '91 days' "
        "WHERE attempt_id = %s",
        (lease["attempt_id"],),
    )
    assert prune_event_details(api.db, retention_days=90, batch_size=1000) > 500
    after = _detail(w, job["id"])
    assert len(after["attempts"][0]["events"]) < 500
    assert after["spend"] == before["spend"]
    assert after["attempts"][0]["service_info"] == before["attempts"][0]["service_info"]
    # After a restart: a fresh pool derives the same summary (SC-006).
    fresh = Database(migrated_url, max_size=2)
    try:
        rows = JobStore(fresh, w.workspace_id).attempt_records_for_job(job["id"])
        assert job_spend(rows, running=False) == before["spend"]
    finally:
        fresh.close()

    rerun = w.who.post(w.who.ws(f"/jobs/{job['id']}/rerun"))
    assert rerun.status_code == 201, rerun.text
    again = rerun.json()["id"]
    assert _detail(w, again)["spend"]["state"] == "not_started"
    _reported(w, again, _snapshot(7, 3, 0.001))
    spend = _detail(w, again)["spend"]
    assert spend["state"] == "final"
    assert (spend["tokens"]["total"], spend["cost"]["usd"]) == (10, 0.001)
    assert _detail(w, job["id"])["spend"] == before["spend"]

    api.fake.add_user("mallory", 66)
    mallory = api.sign_in("mallory")
    for path in (
        f"/api/v1/workspaces/{w.workspace_id}/jobs/{job['id']}",
        mallory.ws(f"/jobs/{job['id']}"),
    ):
        r = mallory.client.get(path, headers=mallory.headers)
        assert r.status_code == 404, (path, r.status_code)
        assert r.json() == {"detail": "not found"}


# ── runner attribution of the job list (spec 024 US1) ────────────────────────


def _studio(w: World, name: str):
    info = w.who.post(w.who.ws("/runners"), json={"name": name}).json()
    runner = RunnerClient(w.api, info["enrollment_token"])
    ready = [APP["full_name"], CONTROL["full_name"]]
    assert runner.register(repos_ready=ready).status_code == 200
    return info["id"], runner


def _listed(w: World, **params) -> dict[str, dict]:
    r = w.who.get(w.who.ws("/jobs"), params=params)
    assert r.status_code == 200, r.text
    return {j["id"]: j for j in r.json()}


def _claim_noop(w: World, runner: RunnerClient):
    created = w.who.post(
        w.who.ws(f"/projects/{w.project}/jobs"), json={"kind": "noop"}
    ).json()
    claimed = runner.claim().json()["job"]
    assert claimed["job_id"] == created["id"]
    return created, claimed


def test_list_current_runner_safe_projection(api):
    w = World(api)
    studio, runner = _studio(w, "studio-2")
    job, lease = _claim_noop(w, runner)
    secret = "ghs_" + "B" * 36
    runner.lease(lease, "events", events=[_ev(1, line=secret)])

    row = _listed(w)[job["id"]]

    assert row["runner"] == {"id": studio, "name": "studio-2", "source": "current"}
    text = str(row)
    for leaked in (secret, runner.token, lease["attempt_id"], "outcome", "events"):
        assert leaked not in text
    assert "packet" not in row and "attempts" not in row


def test_list_latest_none_and_missing_runner(api):
    w = World(api)
    one, first = _studio(w, "studio-1")
    done, lease = _claim_noop(w, first)
    assert first.lease(lease, "complete", outcome={}).status_code == 200
    expired, _ = _claim_noop(w, first)
    api.db.execute(
        "UPDATE leases SET expires_at = CURRENT_TIMESTAMP - INTERVAL '1 second' "
        "WHERE job_id = %s",
        (expired["id"],),
    )
    queued = w.who.post(
        w.who.ws(f"/projects/{w.project}/jobs"), json={"kind": "noop"}
    ).json()

    rows = _listed(w)
    latest = {"id": one, "name": "studio-1", "source": "latest"}
    assert rows[done["id"]]["runner"] == latest
    # An expired lease is not current: the plane clock decides, not the row.
    assert rows[expired["id"]]["runner"] == latest
    assert rows[queued["id"]]["runner"] == {"id": None, "name": None, "source": "none"}

    # A retry by studio-2 (attempt 2) is latest; studio-1's attempt 1 is not.
    two, _ = _studio(w, "studio-2")
    api.db.execute(
        "INSERT INTO attempts (id, workspace_id, job_id, ordinal, runner_id, state) "
        "SELECT gen_random_uuid(), workspace_id, job_id, 2, %s, 'failed' "
        "FROM attempts WHERE job_id = %s",
        (two, done["id"]),
    )
    retried = _listed(w)[done["id"]]["runner"]
    assert retried == {"id": two, "name": "studio-2", "source": "latest"}

    # A removed runner keeps its id and reads as unavailable, never another.
    api.db.execute("DELETE FROM runners WHERE id = %s", (one,))
    gone = _listed(w)[expired["id"]]["runner"]
    assert gone == {"id": one, "name": None, "source": "latest"}


def test_existing_job_list_contract_unchanged(api):
    w = World(api)
    _, runner = _studio(w, "studio-2")
    older, lease = _claim_noop(w, runner)
    assert runner.lease(lease, "complete", outcome={}).status_code == 200
    newer = w.who.post(
        w.who.ws(f"/projects/{w.project}/jobs"), json={"kind": "noop"}
    ).json()
    api.db.execute(
        "UPDATE jobs SET created_at = created_at - INTERVAL '1 minute' WHERE id = %s",
        (older["id"],),
    )

    listed = w.who.get(w.who.ws("/jobs")).json()

    assert [j["id"] for j in listed] == [newer["id"], older["id"]]  # newest first
    detail = w.who.get(w.who.ws(f"/jobs/{older['id']}")).json()
    for row in listed:
        assert set(row) == set(newer) | {"runner"}
        reference = newer if row["id"] == newer["id"] else detail
        assert {k: row[k] for k in newer} == {k: reference[k] for k in newer}
    ids = lambda **q: list(_listed(w, **q))  # noqa: E731
    assert ids(state="succeeded") == [older["id"]]
    assert ids(kind="implement") == []
    assert ids(limit=1) == [newer["id"]]
    assert ids(project_id=w.project) == [newer["id"], older["id"]]
    # Runner messages carry no attribution: the claim body is unchanged.
    claimed = runner.claim().json()["job"]
    assert claimed["job_id"] == newer["id"]
    assert "runner" not in claimed and "runner_name" not in claimed
