"""Setup conversation transport (control spec 044 US2, S2.1-S2.7)."""

from __future__ import annotations

import json

import psycopg
import pytest

from atc.db import Rejected
from atc.db.migrate import load_migrations, migrate
from atc.flows import setup, setup_facts
from atc.github import queries
from atc.protocol import SETUP_TURN
from atc.store.authoring import AuthoringStore
from atc.store.workspace import WorkspaceStore
from tests.conftest import requires_db
from tests.harness import CANARIES, RunnerClient
from tests.test_migrate import scratch_url as scratch_url
from tests.world import CONTROL, World

pytestmark = requires_db


def _url(w: World, path: str = "") -> str:
    return w.who.ws(f"/projects/{w.project}/authoring{path}")


def _job(w: World) -> dict:
    with w.api.db.transaction() as conn:
        return dict(
            conn.execute(
                "SELECT * FROM jobs WHERE kind = 'setup_turn' ORDER BY created_at"
            ).fetchone()
        )


def _runner_id(w: World, name: str = "mini") -> str:
    with w.api.db.transaction() as conn:
        return str(
            conn.execute("SELECT id FROM runners WHERE name = %s", (name,)).fetchone()[
                "id"
            ]
        )


def test_migration_preserves_existing_sessions_and_is_checksum_idempotent(scratch_url):
    migrations = load_migrations()
    assert migrations[17].name == "authoring_session_kind"
    migrate(scratch_url, migrations=migrations[:17])
    with psycopg.connect(scratch_url, autocommit=True) as conn:
        tenant = conn.execute(
            "INSERT INTO tenants (github_user_id, login) VALUES (1, 'old') RETURNING id"
        ).fetchone()[0]
        workspace = conn.execute(
            "INSERT INTO workspaces (tenant_id, name) VALUES (%s, 'old') RETURNING id",
            (tenant,),
        ).fetchone()[0]
        conn.execute(
            "INSERT INTO github_accounts (id, login, type) "
            "VALUES (1, 'acme', 'Organization')"
        )
        conn.execute(
            "INSERT INTO github_repos (id, account_id, full_name) "
            "VALUES (1, 1, 'acme/control')"
        )
        conn.execute(
            "INSERT INTO workspace_orgs (workspace_id, account_id, role) "
            "VALUES (%s, 1, 'admin')",
            (workspace,),
        )
        project = conn.execute(
            "INSERT INTO projects (workspace_id, account_id, name, slug, "
            "board_number, board_node_id, control_repo_id) "
            "VALUES (%s, 1, 'P', 'p', 1, 'PVT_1', 1) RETURNING id",
            (workspace,),
        ).fetchone()[0]
        sid = conn.execute(
            "INSERT INTO authoring_sessions (workspace_id, project_id, branch) "
            "VALUES (%s, %s, 'authoring/old') RETURNING id",
            (workspace, project),
        ).fetchone()[0]

    assert migrate(scratch_url) == [m.version for m in migrations[17:]]
    assert migrate(scratch_url) == []
    with psycopg.connect(scratch_url) as conn:
        assert conn.execute(
            "SELECT kind FROM authoring_sessions WHERE id = %s", (sid,)
        ).fetchone() == ("authoring",)


def test_create_and_list_sessions_by_kind(api):
    w = World(api)
    store = AuthoringStore(api.db, w.workspace_id)
    project = WorkspaceStore(api.db, w.workspace_id).project(w.project)
    original = store.create(project.id, None)
    configured = store.create(project.id, None, kind="setup")
    assert original.kind == "authoring" and configured.kind == "setup"
    assert [s.id for s in store.list(project.id, kind="setup")] == [configured.id]
    with pytest.raises(Rejected, match="kind"):
        store.create(project.id, None, kind="foo")

    created = w.who.post(_url(w), json={"kind": "setup"})
    assert created.status_code == 201 and created.json()["kind"] == "setup"
    listed = w.who.get(_url(w) + "?kind=setup")
    assert listed.status_code == 200
    assert {s["kind"] for s in listed.json()["sessions"]} == {"setup"}
    defaulted = w.who.get(_url(w))
    assert defaulted.status_code == 200
    assert [s["id"] for s in defaulted.json()["sessions"]] == [original.id]
    assert {s["kind"] for s in defaulted.json()["sessions"]} == {"authoring"}
    assert w.who.post(_url(w), json={"kind": "foo"}).status_code == 422
    assert w.who.get(_url(w) + "?kind=foo").status_code == 422


def test_setup_message_queues_the_pinned_packet(api, monkeypatch):
    w = World(api)
    ref = "a" * 40
    reads: list[tuple[str, str, str]] = []
    collected: list[dict] = []
    real_collect = setup_facts.collect

    def collect(*args):
        facts = real_collect(*args)
        collected.append(facts)
        return facts

    def repo_file(_apps, _client, _installation, repo, path, got_ref):
        reads.append((repo, path, got_ref))
        return f"template:{path}"

    setup._template_cache.clear()
    monkeypatch.setattr(setup_facts, "SETUP_SCAFFOLD_REF", ref)
    monkeypatch.setattr(setup_facts, "collect", collect)
    monkeypatch.setattr(queries, "repo_file", repo_file)
    created = w.who.post(_url(w), json={"kind": "setup"})
    sid = created.json()["id"]
    runner_id = _runner_id(w)
    AuthoringStore(api.db, w.workspace_id).record_result(
        sid, runner_id=runner_id, provider_session="setup-provider-25"
    )
    sent = w.who.post(_url(w, f"/{sid}/messages"), json={"content": "Set us up"})
    assert sent.status_code == 201, sent.text

    row = _job(w)
    packet = row["packet"]
    assert row["idempotency_key"] == f"setup:{sid}:1"
    assert row["target"] == f"setup:{sid}"
    assert row["priority"] == "P1" and row["mutating"] is True
    assert row["repo_id"] == CONTROL["id"]
    assert row["runtime"] == packet["route"]["full"]["provider"]
    assert packet["min_protocol"] == SETUP_TURN
    assert packet["kind"] == "setup" and packet["prompt_append"] == ""
    assert packet["runner_id"] == runner_id
    assert packet["provider_session"] == "setup-provider-25"
    assert "authoring_branch" not in packet and "discarded_proposal" not in packet
    assert packet["discarded_plan"] is False
    assert packet["facts"] == collected[0]
    assert packet["scaffold"] == {
        "ref": ref,
        "version": setup_facts.SETUP_SCAFFOLD_VERSION,
        "templates": {path: f"template:{path}" for path in setup.TEMPLATE_PATHS},
    }
    assert reads == [(setup.SKILLS_REPO, path, ref) for path in setup.TEMPLATE_PATHS]
    rendered = json.dumps(packet)
    for secret in (*CANARIES.values(), *api.fake.inst_tokens):
        assert secret not in rendered
    assert "https://x-access-token:" not in rendered

    claimed = w.runner.claim(
        protocol_min=SETUP_TURN,
        protocol_max=SETUP_TURN,
        kinds=["authoring_turn", "setup_turn"],
    ).json()["job"]
    assert claimed["job_id"] == str(row["id"])
    assert claimed["kind"] == "setup_turn" and claimed["protocol"] == SETUP_TURN
    live = w.who.get(_url(w, f"/{sid}")).json()
    assert live["state"] == "turn_running"
    assert live["live_turn"] == {
        "job_id": str(row["id"]),
        "state": "running",
        "runner": {"id": runner_id, "name": "mini"},
        "runner_available": True,
    }


def test_setup_message_drops_a_pin_below_the_feature_protocol(api, monkeypatch):
    w = World(api)
    ref = "b" * 40
    setup._template_cache.clear()
    monkeypatch.setattr(setup_facts, "SETUP_SCAFFOLD_REF", ref)
    setup._template_cache[ref] = {
        path: f"template:{path}" for path in setup.TEMPLATE_PATHS
    }
    info = w.who.post(w.who.ws("/runners"), json={"name": "old-setup"}).json()
    old = RunnerClient(api, info["enrollment_token"])
    registered = old.register(
        protocol_max=SETUP_TURN - 1,
        repos_ready=["acme/app", "acme/control"],
        runtimes_ready=["claude", "codex"],
    )
    assert registered.status_code == 200, registered.text

    sid = w.who.post(_url(w), json={"kind": "setup"}).json()["id"]
    AuthoringStore(api.db, w.workspace_id).record_result(
        sid, runner_id=info["id"], provider_session="old-provider-session"
    )
    sent = w.who.post(_url(w, f"/{sid}/messages"), json={"content": "Set us up"})
    assert sent.status_code == 201, sent.text
    row = _job(w)
    assert row["packet"]["min_protocol"] == SETUP_TURN
    assert "runner_id" not in row["packet"]
    assert "provider_session" not in row["packet"]
    assert old.claim(protocol_max=SETUP_TURN - 1).json()["job"] is None
    refused = old.claim(
        protocol_max=SETUP_TURN - 1,
        kinds=["authoring_turn", "setup_turn"],
    )
    assert refused.status_code == 422
    assert AuthoringStore(api.db, w.workspace_id).get(sid).state == "turn_queued"


def test_setup_message_reports_the_route_reason(api, monkeypatch):
    from atc.api import v1_authoring

    w = World(api)
    reason = "issue_authoring needs a configured model"
    monkeypatch.setattr(
        v1_authoring, "purpose_config", lambda _cfg, _purpose: (None, reason)
    )
    sid = w.who.post(_url(w), json={"kind": "setup"}).json()["id"]
    sent = w.who.post(_url(w, f"/{sid}/messages"), json={"content": "Set us up"})
    assert sent.status_code == 422 and sent.json()["reason"] == reason
    assert AuthoringStore(api.db, w.workspace_id).get(sid).messages == ()
