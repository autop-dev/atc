"""The console API of authoring sessions (control spec 042 US11,
`contracts/authoring-api.md`): list and create (S11.1), the full read
(S11.2), a person message and its turn (S11.3), retry, cancel, close,
confirm and discard (S11.4, S4.2, S4.3) and the refusals every console route
gives (S11.5, S4.4)."""

from __future__ import annotations

import json
import uuid

import pytest

from atc.api import v1_authoring
from atc.store import actions as outbox
from atc.store.authoring import AuthoringStore
from atc.store.project_members import ProjectMemberStore
from atc.store.workspace_access import WorkspaceAccessStore
from tests import factories as f
from tests.conftest import requires_db
from tests.harness import CONSOLE
from tests.test_authoring_filing import PATH, SHA, SPEC, SPEC_TEXT, _proposal
from tests.world import World

pytestmark = requires_db


@pytest.fixture
def w(api):
    world = World(api)
    api.fake.files[("acme/control", SHA, PATH)] = SPEC_TEXT
    return world


def _url(w, path: str = "") -> str:
    return w.who.ws(f"/projects/{w.project}/authoring{path}")


def _create(w) -> dict:
    r = w.who.post(_url(w), json={})
    assert r.status_code == 201, r.text
    return r.json()


def _say(w, sid: str, content: str = "Plan a login page"):
    return w.who.post(_url(w, f"/{sid}/messages"), json={"content": content})


def _sql(w, sql: str, *params) -> None:
    with w.api.db.transaction() as conn:
        conn.execute(sql, params)


AUTHORING_PROFILES = {
    "agents": {
        "profiles": {
            "a": {
                "runtime": "claude",
                "model": "opus",
                "thinking": "think-hard",
            },
            "b": {
                "runtime": "codex",
                "model": "gpt-6-astra",
                "effort": "high",
            },
            "c": {
                "runtime": "claude",
                "backend": "deepseek",
                "model": "fable",
            },
            "d": {"runtime": "gemini"},
            "e": {"runtime": "codex", "model": "gpt-6-luna"},
        },
        "defaults": {"runtime": "claude"},
    }
}


def _set_config(w, config: dict) -> None:
    _sql(
        w,
        "UPDATE projects SET config = %s::jsonb, config_version = config_version + 1 "
        "WHERE id = %s",
        json.dumps(config),
        w.project,
    )


def _turns(w) -> list[dict]:
    with w.api.db.transaction() as conn:
        return [
            dict(r)
            for r in conn.execute(
                "SELECT id, state, cancel_requested FROM jobs "
                "WHERE kind = 'authoring_turn' ORDER BY created_at"
            ).fetchall()
        ]


def _proposed(w, sid: str) -> None:
    _sql(
        w,
        "UPDATE authoring_sessions SET state = 'proposed', spec = %s::jsonb, "
        "proposal = %s::jsonb WHERE id = %s",
        json.dumps(SPEC),
        json.dumps(_proposal()),
        sid,
    )


def _sibling_project(w, name: str = "Beta") -> str:
    with w.api.db.transaction() as conn:
        return str(
            conn.execute(
                "INSERT INTO projects (workspace_id, account_id, name, slug, "
                "board_number, board_node_id, control_repo_id) SELECT workspace_id, "
                "account_id, %s, lower(%s), board_number + 1, board_node_id || '-b', "
                "control_repo_id FROM projects WHERE id = %s RETURNING id",
                (name, name, w.project),
            ).fetchone()["id"]
        )


def _delete(w, sid: str, project_id: str | None = None):
    project = project_id or w.project
    return w.who.delete(w.who.ws(f"/projects/{project}/authoring/{sid}"))


# ── S11.1: create and list ──────────────────────────────────────────────────


def test_create_answers_an_open_session_and_queues_no_turn(w):
    first = _create(w)
    assert first["state"] == "open" and first["title"] == ""
    assert first["messages"] == [] and first["live_turn"] is None
    assert first["created_by"] == {"login": "alice"}
    assert first["authoring_branch"] == f"authoring/{first['id']}"
    assert first["proposal"] is None and first["filing"] is None
    assert _turns(w) == []
    second = _create(w)

    listed = w.who.get(_url(w))
    assert listed.status_code == 200, listed.text
    body = listed.json()
    assert [s["id"] for s in body["sessions"]] == [second["id"], first["id"]]
    assert set(body["sessions"][0]) == {
        "id",
        "kind",
        "title",
        "state",
        "created_by",
        "created_at",
        "updated_at",
        "filed",
    }
    assert body["route"]["ok"] is True and body["route"]["reason"] is None
    assert body["route"]["provider"] == "claude" and body["route"]["model"]


REASON = "issue authoring requires a native Claude or Codex route"


def _no_route(monkeypatch):
    monkeypatch.setattr(v1_authoring, "purpose_config", lambda cfg, p: (None, REASON))


def test_the_list_carries_the_route_reason(w):
    _set_config(w, {"agents": {"defaults": {"runtime": "gemini"}}})
    route = w.who.get(_url(w)).json()["route"]
    assert route["ok"] is False and route["provider"] is None
    assert route == {
        "ok": False,
        "provider": None,
        "model": None,
        "reason": REASON,
        "choices": [],
    }


def test_the_list_carries_the_projects_choices(w):
    _set_config(w, AUTHORING_PROFILES)
    route = w.who.get(_url(w)).json()["route"]
    assert route == {
        "ok": True,
        "provider": "claude",
        "model": "fable",
        "reason": None,
        "choices": [
            {
                "id": "",
                "provider": "claude",
                "model": "fable",
                "reasoning": "think-hard",
                "default": True,
            },
            {
                "id": "a",
                "provider": "claude",
                "model": "opus",
                "reasoning": "think-hard",
                "default": False,
            },
            {
                "id": "b",
                "provider": "codex",
                "model": "gpt-6-astra",
                "reasoning": "high",
                "default": False,
            },
            {
                "id": "e",
                "provider": "codex",
                "model": "gpt-6-luna",
                "reasoning": "high",
                "default": False,
            },
        ],
    }


def test_workspace_authoring_history_scope_and_order(w):
    store = AuthoringStore(w.api.db, w.workspace_id)
    sibling = _sibling_project(w)
    account = w.who.me["tenant"]["id"]
    sessions = [
        store.create(w.project if i % 2 == 0 else sibling, account) for i in range(25)
    ]
    states = (
        "open",
        "turn_queued",
        "turn_running",
        "proposed",
        "filing",
        "filed",
        "failed",
        "closed",
    )
    with w.api.db.transaction() as conn:
        for i, session in enumerate(sessions):
            state = states[i % len(states)]
            conn.execute(
                "UPDATE authoring_sessions SET state = %s, title = %s, "
                "created_at = TIMESTAMPTZ '2026-01-01 00:00:00+00', "
                "updated_at = TIMESTAMPTZ '2026-01-02 00:00:00+00' WHERE id = %s",
                (state, "" if state == "open" else state, session.id),
            )
    foreign_ws, foreign_project, _ = f.workspace_with_project(
        w.api.db, "foreign-history", 99
    )
    AuthoringStore(w.api.db, foreign_ws).create(foreign_project.id, None)

    response = w.who.get(w.who.ws("/authoring"))
    assert response.status_code == 200, response.text
    rows = response.json()["sessions"]
    assert [row["id"] for row in rows] == sorted(s.id for s in sessions)
    assert {row["state"] for row in rows} == set(states)
    assert {row["project_id"] for row in rows} == {w.project, sibling}
    assert {row["project_name"] for row in rows} == {"P", "Beta"}
    assert any(row["title"] == "" for row in rows)
    assert all(
        set(row)
        == {
            "id",
            "project_id",
            "project_name",
            "title",
            "state",
            "created_at",
            "updated_at",
        }
        for row in rows
    )


# ── S11.2: the full read ────────────────────────────────────────────────────


def test_the_read_carries_every_field_of_the_contract(w):
    sid = _create(w)["id"]
    r = _say(w, sid)
    assert r.status_code == 201, r.text
    job_id = r.json()["job_id"]
    claimed = w.runner.claim(kinds=["authoring_turn"]).json()["job"]
    assert claimed["job_id"] == job_id
    with w.api.db.transaction() as conn:
        runner = conn.execute("SELECT id FROM runners").fetchone()["id"]
        tenant = conn.execute("SELECT id FROM tenants WHERE login = 'alice'")
        tenant = tenant.fetchone()["id"]
    filing = {"items": {"0": {"issue": "acme/app#7"}, "1": {"error": "boom"}}}
    _sql(
        w,
        "UPDATE authoring_sessions SET runner_id = %s, spec = %s::jsonb, "
        "proposal = %s::jsonb, validation = %s::jsonb, filing = %s::jsonb, "
        "confirmed_by = %s WHERE id = %s",
        runner,
        json.dumps(SPEC),
        json.dumps(_proposal()),
        json.dumps(["items[2]: size_over_300"]),
        json.dumps(filing),
        tenant,
        sid,
    )

    web = w.api.app.state.services.settings.github_web_url
    body = w.who.get(_url(w, f"/{sid}")).json()
    assert body["state"] == "turn_running" and body["title"] == "Plan a login page"
    [message] = body["messages"]
    assert message == {
        "seq": 1,
        "role": "person",
        "content": "Plan a login page",
        "choices": None,
        "job_id": None,
        "created_at": message["created_at"],
    }
    assert body["live_turn"] == {
        "job_id": job_id,
        "state": "running",
        "runner": {"id": str(runner), "name": "mini"},
        "runner_available": True,
    }
    assert body["pinned_runner"] == {"id": str(runner), "name": "mini"}
    assert body["spec"] == {
        **SPEC,
        "url": f"{web}/acme/control/blob/{SHA}/{PATH}",
    }
    proposal = body["proposal"]
    assert proposal["discarded"] is False
    assert proposal["validation"] == ["items[2]: size_over_300"]
    items = _proposal()["items"]
    assert [i["title"] for i in proposal["items"]] == [i["title"] for i in items]
    assert proposal["items"][0]["body"] == items[0]["body"]
    assert proposal["items"][0]["url"] == f"{web}/acme/app/issues/7"
    assert proposal["items"][1]["url"] is None
    assert body["filing"] == {
        "items": {
            "0": {"issue": "acme/app#7", "url": f"{web}/acme/app/issues/7"},
            "1": {"error": "boom"},
        },
        "merge": None,
        "confirmed_by": {"login": "alice"},
    }
    epic = items[0]["kind"] == "epic"
    assert body["filed"] == {
        "epic": "acme/app#7" if epic else None,
        "issues": [] if epic else ["acme/app#7"],
    }
    listed = w.who.get(_url(w)).json()["sessions"][0]
    assert listed["filed"] == body["filed"]


def test_session_read_shows_resolved_item_assignees(w):
    _set_config(w, {"issue_assignees": ["filer", "carol"]})
    sid = _create(w)["id"]
    proposal = _proposal()
    proposal["items"][1]["assignees"] = ["@bob"]
    proposal["items"][2]["assignees"] = []
    _sql(
        w,
        "UPDATE authoring_sessions SET state = 'proposed', proposal = %s::jsonb "
        "WHERE id = %s",
        json.dumps(proposal),
        sid,
    )
    items = w.who.get(_url(w, f"/{sid}")).json()["proposal"]["items"]
    assert items[0]["assignees"] == ["alice", "carol"]
    assert items[1]["assignees"] == ["bob"]
    assert items[2]["assignees"] == []
    assert items[3]["assignees"] == ["alice", "carol"]


def test_deleted_creator_preview_matches_the_requesters_confirmation(w):
    sid = _create(w)["id"]
    _proposed(w, sid)
    creator, _ = f.tenant(w.api.db, "deleted-creator", 44)
    _sql(
        w,
        "UPDATE authoring_sessions SET created_by = %s WHERE id = %s",
        creator.id,
        sid,
    )
    _sql(w, "DELETE FROM tenants WHERE id = %s", creator.id)
    w.api.fake.add_user("bob", 43)
    bob = w.api.sign_in("bob")
    ProjectMemberStore(w.api.db, w.workspace_id).grant(
        w.project,
        bob.me["tenant"]["id"],
        actor_tenant_id=w.who.me["tenant"]["id"],
    )
    url = _url(w, f"/{sid}")

    preview = bob.get(url)
    assert preview.status_code == 200, preview.text
    assert preview.json()["created_by"] is None
    assert preview.json()["filing"] is None
    assignees = [item["assignees"] for item in preview.json()["proposal"]["items"]]
    assert assignees == [["bob"]] * len(_proposal()["items"])

    confirmed = bob.post(f"{url}/confirm")
    assert confirmed.status_code == 202, confirmed.text
    assert confirmed.json()["filing"]["confirmed_by"] == {"login": "bob"}
    planned = [a for a in w.actions() if a["kind"] == "authoring_issue"]
    assert len(planned) == len(assignees)
    for action in planned:
        assert action["payload"]["assignees"] == assignees[action["payload"]["index"]]
    # Once confirmed, another reader still sees the recorded confirmer.
    after = w.who.get(url)
    assert after.status_code == 200, after.text
    assert [
        item["assignees"] for item in after.json()["proposal"]["items"]
    ] == assignees


def test_filed_names_every_filed_issue_and_is_null_before_one(w):
    sid = _create(w)["id"]
    items = [
        {"kind": "epic", "title": "A"},
        {"kind": "story", "title": "a1"},
        {"kind": "epic", "title": "B"},
    ]
    errors = {"items": {"0": {"error": "boom"}}}
    _sql(
        w,
        "UPDATE authoring_sessions SET state = 'filing', proposal = %s::jsonb, "
        "filing = %s::jsonb WHERE id = %s",
        json.dumps({"items": items}),
        json.dumps(errors),
        sid,
    )
    body = w.who.get(_url(w, f"/{sid}")).json()
    assert body["filed"] is None
    assert body["filing"]["merge"] is None  # no spec pin: nothing to merge
    filing = {"items": {str(i): {"issue": f"acme/app#{i + 1}"} for i in range(3)}}
    _sql(
        w,
        "UPDATE authoring_sessions SET filing = %s::jsonb WHERE id = %s",
        json.dumps(filing),
        sid,
    )
    body = w.who.get(_url(w, f"/{sid}")).json()
    assert body["filed"] == {
        "epic": "acme/app#1",
        "issues": ["acme/app#2", "acme/app#3"],
    }


@pytest.mark.parametrize(
    ("row", "error", "merge"),
    [
        ("pending", None, "pending"),
        ("running", None, "pending"),
        (
            "failed",
            "attempts exhausted without an outcome",
            "refused: attempts exhausted without an outcome",
        ),
        (
            "skipped",
            "an earlier action of this group failed",
            "refused: an earlier action of this group failed",
        ),
    ],
)
def test_a_merge_that_ends_without_an_outcome_is_refused_not_pending(
    w, row, error, merge
):
    sid = _create(w)["id"]
    _proposed(w, sid)
    _sql(w, "UPDATE authoring_sessions SET state = 'filed' WHERE id = %s", sid)
    with w.api.db.transaction() as conn:
        ws = conn.execute(
            "SELECT workspace_id FROM authoring_sessions WHERE id = %s", (sid,)
        ).fetchone()["workspace_id"]
        payload = {"session_id": sid, "repo": "acme/control", "branch": "b"}
        outbox.plan(
            conn,
            str(ws),
            w.project,
            f"authoring:{sid}",
            [
                outbox.Planned(
                    "authoring_merge", f"authoring:{sid}:merge", None, None, payload
                )
            ],
        )
    _sql(
        w,
        "UPDATE plane_actions SET state = %s, last_error = %s WHERE dedup_key = %s",
        row,
        error,
        f"authoring:{sid}:merge",
    )
    body = w.who.get(_url(w, f"/{sid}")).json()
    assert body["state"] == "filed"
    assert body["filing"]["merge"] == merge


# ── S11.3: a person message ─────────────────────────────────────────────────


def test_a_message_queues_one_turn_and_a_second_is_refused_naming_it(w):
    sid = _create(w)["id"]
    r = _say(w, sid)
    assert r.status_code == 201, r.text
    created = r.json()
    assert created["message"]["role"] == "person"
    assert created["message"]["content"] == "Plan a login page"
    [turn] = _turns(w)
    assert str(turn["id"]) == created["job_id"] and turn["state"] == "queued"
    read = w.who.get(_url(w, f"/{sid}")).json()
    assert read["state"] == "turn_queued"
    assert read["live_turn"]["job_id"] == created["job_id"]
    assert (
        read["live_turn"]["state"] == "queued" and read["live_turn"]["runner"] is None
    )

    again = _say(w, sid, "and a logout")
    assert again.status_code == 409
    assert again.json()["error"] == "turn_live"
    assert again.json()["job_id"] == created["job_id"]
    assert len(w.who.get(_url(w, f"/{sid}")).json()["messages"]) == 1


@pytest.mark.parametrize("state", ["proposed", "filing", "filed", "closed"])
def test_a_message_in_a_wrong_state_is_refused_naming_it(w, state):
    sid = _create(w)["id"]
    _sql(w, "UPDATE authoring_sessions SET state = %s WHERE id = %s", state, sid)
    r = _say(w, sid)
    assert r.status_code == 409, r.text
    assert r.json()["error"] == "state" and r.json()["state"] == state
    assert _turns(w) == []


@pytest.mark.parametrize(
    ("content", "problem"),
    [("", "empty"), ("x" * 65_537, "oversized"), ("é" * 32_769, "oversized")],
    ids=["empty", "ascii-over", "utf8-over"],
)
def test_empty_or_oversized_content_is_refused(w, content, problem):
    sid = _create(w)["id"]
    r = _say(w, sid, content)
    assert r.status_code == 422, r.text
    assert r.json()["error"] == "content" and r.json()["problem"] == problem
    assert _turns(w) == []


def test_a_nul_character_is_refused_as_content(w):
    sid = _create(w)["id"]
    r = _say(w, sid, "a\x00b")
    assert r.status_code == 422, r.text
    assert r.json()["error"] == "content" and r.json()["problem"] == "invalid"


def test_a_state_refusal_comes_before_a_content_or_route_one(w, monkeypatch):
    sid = _create(w)["id"]
    _sql(w, "UPDATE authoring_sessions SET state = 'closed' WHERE id = %s", sid)
    _no_route(monkeypatch)
    r = _say(w, sid, "")
    assert r.status_code == 409 and r.json()["state"] == "closed"


def test_the_largest_message_is_accepted(w):
    sid = _create(w)["id"]
    assert _say(w, sid, "x" * 65_536).status_code == 201


def test_a_route_reason_refuses_the_message(w, monkeypatch):
    _no_route(monkeypatch)
    sid = _create(w)["id"]
    r = _say(w, sid)
    assert r.status_code == 422, r.text
    assert r.json()["error"] == "route" and r.json()["reason"] == REASON
    assert w.who.get(_url(w, f"/{sid}")).json()["messages"] == []


# ── S11.4: retry, cancel, close ─────────────────────────────────────────────


def test_retry_requeues_the_last_person_message_of_a_failed_session(w):
    sid = _create(w)["id"]
    assert w.who.post(_url(w, f"/{sid}/retry")).json()["error"] == "state"
    first = _say(w, sid).json()["job_id"]
    _sql(w, "UPDATE jobs SET state = 'failed' WHERE id = %s", first)
    _sql(w, "UPDATE authoring_sessions SET state = 'failed' WHERE id = %s", sid)

    r = w.who.post(_url(w, f"/{sid}/retry"))
    assert r.status_code == 202, r.text
    job_id = r.json()["job_id"]
    assert job_id != first
    read = w.who.get(_url(w, f"/{sid}")).json()
    assert read["state"] == "turn_queued" and read["live_turn"]["job_id"] == job_id
    assert len(read["messages"]) == 1  # the same person message, no new one

    again = w.who.post(_url(w, f"/{sid}/retry"))
    assert again.status_code == 409
    assert again.json() == {
        "error": "state",
        "state": "turn_queued",
        "detail": "session is turn_queued",
    }


def test_retry_with_a_route_reason_is_refused_naming_it(w, monkeypatch):
    sid = _create(w)["id"]
    first = _say(w, sid).json()["job_id"]
    _sql(w, "UPDATE jobs SET state = 'failed' WHERE id = %s", first)
    _sql(w, "UPDATE authoring_sessions SET state = 'failed' WHERE id = %s", sid)
    _no_route(monkeypatch)
    r = w.who.post(_url(w, f"/{sid}/retry"))
    assert r.status_code == 422
    assert r.json() == {"error": "route", "reason": REASON}


def test_cancel_requests_the_live_turns_cancel(w):
    sid = _create(w)["id"]
    none = w.who.post(_url(w, f"/{sid}/cancel"))
    assert none.status_code == 409 and none.json()["state"] == "open"
    job_id = _say(w, sid).json()["job_id"]
    r = w.who.post(_url(w, f"/{sid}/cancel"))
    assert r.status_code == 202, r.text
    [turn] = _turns(w)
    assert str(turn["id"]) == job_id
    assert turn["cancel_requested"] or turn["state"] == "cancelled"
    read = w.who.get(_url(w, f"/{sid}")).json()
    assert read["live_turn"] is None and read["state"] == "open"


@pytest.mark.parametrize("start", ["open", "failed"])
def test_close_moves_an_open_or_failed_session_to_closed(w, start):
    sid = _create(w)["id"]
    _sql(w, "UPDATE authoring_sessions SET state = %s WHERE id = %s", start, sid)
    r = w.who.post(_url(w, f"/{sid}/close"))
    assert r.status_code == 200, r.text
    assert r.json()["state"] == "closed"
    again = w.who.post(_url(w, f"/{sid}/close"))
    assert again.status_code == 409 and again.json()["state"] == "closed"


@pytest.mark.parametrize("state", ["proposed", "filing", "filed"])
def test_close_from_any_other_state_is_refused(w, state):
    sid = _create(w)["id"]
    _sql(w, "UPDATE authoring_sessions SET state = %s WHERE id = %s", state, sid)
    r = w.who.post(_url(w, f"/{sid}/close"))
    assert r.status_code == 409 and r.json()["state"] == state


def test_close_while_a_turn_is_live_names_the_turn(w):
    sid = _create(w)["id"]
    job_id = _say(w, sid).json()["job_id"]
    r = w.who.post(_url(w, f"/{sid}/close"))
    assert r.status_code == 409
    assert r.json()["error"] == "turn_live" and r.json()["job_id"] == job_id


# ── S4.2, S4.3: confirm and discard through the routes ──────────────────────


def test_confirm_plans_the_filing_and_a_wrong_state_is_refused(w):
    sid = _create(w)["id"]
    refused = w.who.post(_url(w, f"/{sid}/confirm"))
    assert refused.status_code == 409 and refused.json()["state"] == "open"
    _proposed(w, sid)
    r = w.who.post(_url(w, f"/{sid}/confirm"))
    assert r.status_code == 202, r.text
    body = r.json()
    assert body["state"] in ("filing", "filed")
    assert body["filing"]["confirmed_by"] == {"login": "alice"}
    assert w.actions()  # the filing was planned


def test_discard_reopens_the_session_and_a_wrong_state_is_refused(w):
    sid = _create(w)["id"]
    refused = w.who.post(_url(w, f"/{sid}/discard"))
    assert refused.status_code == 409 and refused.json()["state"] == "open"
    _proposed(w, sid)
    r = w.who.post(_url(w, f"/{sid}/discard"))
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["state"] == "open" and body["proposal"]["discarded"] is True
    assert body["messages"][-1]["role"] == "plane"
    assert [a["kind"] for a in w.actions()] == ["authoring_branch_delete"]
    again = w.who.post(_url(w, f"/{sid}/discard"))
    assert again.status_code == 409 and again.json()["state"] == "open"


def test_setup_session_serializes_plan_and_repository_filing(w):
    created = w.who.post(_url(w), json={"kind": "setup"})
    assert created.status_code == 201, created.text
    sid = created.json()["id"]
    assert created.json()["kind"] == "setup"
    assert created.json()["plan"] is None and "proposal" not in created.json()
    assert w.who.post(_url(w, f"/{sid}/confirm")).status_code == 409
    assert w.who.post(_url(w, f"/{sid}/discard")).status_code == 409

    plan = {
        "plan": 1,
        "writes": [{"index": 0, "kind": "labels", "repo": "acme/app"}],
        "discarded": False,
        "validation": [],
    }
    filing = {
        "repos": {
            "8801": {
                "labels": "done",
                "pr": {
                    "ref": "acme/app#9",
                    "url": "https://github.test/acme/app/pull/9",
                },
            },
            "8802": {"error": "coverage missing"},
        }
    }
    with w.api.db.transaction() as conn:
        account = conn.execute(
            "SELECT tenant_id FROM workspaces WHERE id = %s", (w.workspace_id,)
        ).fetchone()["tenant_id"]
        conn.execute(
            "UPDATE authoring_sessions SET state = 'filing', proposal = %s::jsonb, "
            "filing = %s::jsonb, confirmed_by = %s WHERE id = %s",
            (json.dumps(plan), json.dumps(filing), account, sid),
        )
    body = w.who.get(_url(w, f"/{sid}")).json()
    assert body["plan"] == plan and "proposal" not in body
    assert body["filing"] == {
        "repos": filing["repos"],
        "confirmed_by": {"login": "alice"},
    }
    assert body["authoring_branch"] is None


@pytest.mark.parametrize("state", ["open", "failed", "proposed", "filed", "closed"])
def test_delete_idle_authoring_cascades_and_audits(w, state):
    sid = _create(w)["id"]
    _sql(
        w,
        "UPDATE authoring_sessions SET state = %s, title = 'private title', "
        'proposal = \'{"items":[{"body":"private proposal"}]}\'::jsonb '
        "WHERE id = %s",
        state,
        sid,
    )

    response = _delete(w, sid)

    assert response.status_code == 204 and response.content == b""
    assert w.who.get(_url(w, f"/{sid}")).status_code == 404
    assert sid not in {row["id"] for row in w.who.get(_url(w)).json()["sessions"]}
    assert sid not in {
        row["id"] for row in w.who.get(w.who.ws("/authoring")).json()["sessions"]
    }
    with w.api.db.transaction() as conn:
        audit = conn.execute(
            "SELECT detail FROM audit_log WHERE action = 'authoring.deleted' "
            "AND detail->>'session_id' = %s",
            (sid,),
        ).fetchone()["detail"]
    assert audit == {
        "session_id": sid,
        "project_id": w.project,
        "account_id": w.who.me["tenant"]["id"],
    }


@pytest.mark.parametrize("state", ["turn_queued", "turn_running", "filing"])
def test_delete_busy_authoring_refused(w, state):
    sid = _create(w)["id"]
    _sql(w, "UPDATE authoring_sessions SET state = %s WHERE id = %s", state, sid)
    before = w.who.get(_url(w, f"/{sid}")).json()

    response = _delete(w, sid)

    assert response.status_code == 409
    assert response.json()["error"] == "busy"
    assert "finish or stop" in response.json()["detail"]
    assert w.who.get(_url(w, f"/{sid}")).json() == before
    assert not any(a["action"] == "authoring.deleted" for a in _authoring_audits(w))


def test_delete_busy_authoring_refuses_a_live_job_despite_stale_state(w):
    sid = _create(w)["id"]
    job_id = _say(w, sid).json()["job_id"]
    _sql(w, "UPDATE authoring_sessions SET state = 'open' WHERE id = %s", sid)

    response = _delete(w, sid)

    assert response.status_code == 409 and response.json()["error"] == "busy"
    assert w.who.get(_url(w, f"/{sid}")).json()["state"] == "open"
    assert (
        next(turn for turn in _turns(w) if str(turn["id"]) == job_id)["state"]
        == "queued"
    )


def _authoring_audits(w) -> list[dict]:
    with w.api.db.transaction() as conn:
        return [
            dict(row)
            for row in conn.execute(
                "SELECT action, detail FROM audit_log "
                "WHERE action LIKE 'authoring.%%' ORDER BY id"
            ).fetchall()
        ]


def test_delete_filed_authoring_preserves_work_and_repeat_404(w):
    sid = _create(w)["id"]
    job_id = _say(w, sid, "File durable work").json()["job_id"]
    dedup = f"authoring:{sid}:merge"
    with w.api.db.transaction() as conn:
        conn.execute(
            "UPDATE jobs SET state = 'succeeded', finished_at = CURRENT_TIMESTAMP "
            "WHERE id = %s",
            (job_id,),
        )
        conn.execute(
            "UPDATE authoring_sessions SET state = 'filed', "
            "proposal = '{\"items\":[]}'::jsonb, "
            'filing = \'{"items":{"0":{"issue":"acme/app#7"}}}\'::jsonb '
            "WHERE id = %s",
            (sid,),
        )
        outbox.plan(
            conn,
            w.workspace_id,
            w.project,
            f"authoring:{sid}",
            [outbox.Planned("authoring_merge", dedup)],
            job_id=job_id,
        )
        conn.execute(
            "UPDATE plane_actions SET state = 'done' WHERE dedup_key = %s", (dedup,)
        )
    actions_before = w.actions()
    audits_before = _authoring_audits(w)
    writes_before = list(w.api.fake.writes)

    assert _delete(w, sid).status_code == 204
    assert _delete(w, sid).status_code == 404

    assert w.actions() == actions_before
    assert w.api.fake.writes == writes_before
    with w.api.db.transaction() as conn:
        job = conn.execute("SELECT state FROM jobs WHERE id = %s", (job_id,)).fetchone()
    assert job["state"] == "succeeded"
    assert _authoring_audits(w)[:-1] == audits_before


def test_authoring_management_guards_and_foreign_ids(w):
    sid = _create(w)["id"]
    history = w.who.ws("/authoring")
    deletion = _url(w, f"/{sid}")
    before = _authoring_audits(w)
    anon = w.api.client()
    assert anon.get(history).status_code == 401
    assert anon.delete(deletion).status_code in (401, 403)
    assert w.who.client.delete(deletion, headers={"Origin": CONSOLE}).status_code == 403
    foreign = {"Origin": "https://evil.example", "X-CSRF-Token": w.who.csrf}
    assert w.who.client.delete(deletion, headers=foreign).status_code == 403

    w.api.fake.add_user("bob", 43)
    viewer = w.api.sign_in("bob")
    assert WorkspaceAccessStore(w.api.db).grant_viewer(
        w.workspace_id,
        viewer.me["tenant"]["id"],
        owner_github_user_id=42,
        operator="acceptance-test",
        reason="authoring management guard",
    )
    shared = f"/api/v1/workspaces/{w.workspace_id}"
    assert viewer.get(f"{shared}/authoring").status_code == 403
    assert (
        viewer.delete(f"{shared}/projects/{w.project}/authoring/{sid}").status_code
        == 403
    )

    w.api.fake.add_user("mallory", 66)
    mallory = w.api.sign_in("mallory")
    assert mallory.get(history).status_code == 404
    assert mallory.delete(deletion).status_code == 404
    assert _delete(w, str(uuid.uuid4())).status_code == 404
    assert _delete(w, sid, str(uuid.uuid4())).status_code == 404
    assert w.who.get(_url(w, f"/{sid}")).status_code == 200
    assert _authoring_audits(w) == before


# ── S11.5, S4.4: the refusals of every console route ────────────────────────

MUTATIONS = ["", "/{sid}/messages", "/{sid}/retry", "/{sid}/cancel", "/{sid}/close"]
MUTATIONS += ["/{sid}/confirm", "/{sid}/discard"]


def test_signed_out_csrf_less_and_foreign_origin_requests_are_refused(w):
    sid = _create(w)["id"]
    _proposed(w, sid)
    anon = w.api.client()
    assert anon.get(_url(w)).status_code == 401
    assert anon.get(_url(w, f"/{sid}")).status_code == 401
    body = {"content": "hi"}
    for path in MUTATIONS:
        url = _url(w, path.format(sid=sid))
        # Signed out: refused (the Origin/CSRF guard may answer first).
        signed_out = anon.post(url, json=body, headers=w.who.headers)
        assert signed_out.status_code in (401, 403), (path, signed_out.text)
        no_csrf = w.who.client.post(url, json=body, headers={"Origin": CONSOLE})
        assert no_csrf.status_code == 403, (path, no_csrf.text)
        foreign = {"Origin": "https://evil.example", "X-CSRF-Token": w.who.csrf}
        assert w.who.client.post(url, json=body, headers=foreign).status_code == 403
    after = w.who.get(_url(w, f"/{sid}")).json()
    assert after["state"] == "proposed" and after["messages"] == []
    assert len(w.who.get(_url(w)).json()["sessions"]) == 1
    assert w.actions() == []


def test_a_foreign_workspace_or_project_answers_404(w):
    sid = _create(w)["id"]
    w.api.fake.add_user("mallory", 66)
    mallory = w.api.sign_in("mallory")
    base = f"/api/v1/workspaces/{w.workspace_id}/projects/{w.project}/authoring"
    assert mallory.get(base).status_code == 404
    assert mallory.get(f"{base}/{sid}").status_code == 404
    for path in MUTATIONS:
        url = base + path.format(sid=sid)
        r = mallory.post(url, json={"content": "hi"})
        assert r.status_code == 404, (path, r.text)
    # Mallory's own workspace does not reach alice's session either.
    own = mallory.ws(f"/projects/{w.project}/authoring/{sid}")
    assert mallory.get(own).status_code == 404
    # Alice's session under another project id of hers is a 404 too.
    other = w.who.ws(f"/projects/{'0' * 8}-0000-4000-8000-{'0' * 12}/authoring/{sid}")
    assert w.who.get(other).status_code == 404
    assert w.who.get(_url(w, "/not-a-uuid")).status_code == 404
    assert w.who.get(_url(w, f"/{sid}")).json()["state"] == "open"


@pytest.mark.parametrize(
    ("model", "provider", "wire_model"),
    [
        ("b", "codex", "gpt-6-astra"),
        ("a", "claude", "opus"),
        ("fable", "claude", "fable"),
        ("astra", "codex", "gpt-6-astra"),
    ],
)
def test_model_choice_is_persisted_and_controls_the_queued_route(
    w, model, provider, wire_model
):
    _set_config(w, AUTHORING_PROFILES)
    sid = _create(w)["id"]
    _sql(
        w,
        "UPDATE authoring_sessions SET provider_session = 'previous-provider-session' "
        "WHERE id = %s",
        sid,
    )
    reply = w.who.post(
        _url(w, f"/{sid}/messages"), json={"content": "Plan search", "model": model}
    )
    assert reply.status_code == 201, reply.text
    view = w.who.get(_url(w, f"/{sid}")).json()
    assert view["model"] == model
    with w.api.db.transaction() as conn:
        job = conn.execute(
            "SELECT runtime, packet FROM jobs WHERE workspace_id = %s AND id = %s",
            (w.workspace_id, reply.json()["job_id"]),
        ).fetchone()
        session = conn.execute(
            "SELECT provider_session FROM authoring_sessions WHERE workspace_id = %s AND id = %s",
            (w.workspace_id, sid),
        ).fetchone()
    route = job["packet"]["route"]
    assert job["runtime"] == provider
    assert route["full"]["model"] == wire_model
    assert route["full"]["effort"] == ("high" if provider == "codex" else None)
    assert route["full"]["thinking_tokens"] == (10000 if provider == "claude" else 0)
    assert route["cheap"] is None and route["fallbacks"] == []
    assert session["provider_session"] is None
    assert "provider_session" not in job["packet"]
    # A racing second message cannot change the model of the live turn.
    other = "a" if model != "a" else "b"
    assert (
        w.who.post(
            _url(w, f"/{sid}/messages"), json={"content": "again", "model": other}
        ).status_code
        == 409
    )
    assert w.who.get(_url(w, f"/{sid}")).json()["model"] == model


def test_unknown_backend_or_unsupported_profiles_are_refused_without_queuing(w):
    _set_config(w, AUTHORING_PROFILES)
    sid = _create(w)["id"]
    expected = {
        "zzz": "unknown authoring profile 'zzz'",
        "c": (
            "unknown authoring profile 'c': issue authoring requires a native "
            "Claude or Codex route"
        ),
        "d": (
            "unknown authoring profile 'd': issue authoring requires a native "
            "Claude or Codex route"
        ),
    }
    for model in ("zzz", "c", "d", ""):
        response = w.who.post(
            _url(w, f"/{sid}/messages"), json={"content": "hello", "model": model}
        )
        assert response.status_code == 422
        if model:
            assert response.json() == {"error": "route", "reason": expected[model]}
    assert _turns(w) == []
    assert w.who.get(_url(w, f"/{sid}")).json()["messages"] == []
