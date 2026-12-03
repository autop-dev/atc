"""Fenced label and pull-request writes for setup plans (spec 044 US6)."""

from __future__ import annotations

import json

import pytest

from atc.flows import setup_actions, setup_facts, setup_plan
from atc.github.client import GitHubError
from atc.store import actions as outbox
from atc.store.authoring import AuthoringStore
from atc.store.workspace import WorkspaceStore
from tests.conftest import requires_db
from tests.fakegithub import SCAFFOLD_FILES, SCAFFOLD_REF
from tests.world import APP, CONTROL, World

pytestmark = requires_db

BASE = "a" * 40


@pytest.fixture
def setup_world(api):
    world = World(api)
    store = AuthoringStore(api.db, world.workspace_id)
    project = WorkspaceStore(api.db, world.workspace_id).project(world.project)
    with api.db.transaction() as conn:
        account = str(
            conn.execute(
                "SELECT tenant_id FROM workspaces WHERE id = %s",
                (world.workspace_id,),
            ).fetchone()["tenant_id"]
        )
    api.fake.branch_heads[(APP["full_name"], "main")] = BASE
    api.fake.branch_heads[(CONTROL["full_name"], "main")] = BASE
    return world, api.app.state.services, store, project, account


def _pr(
    title: str = "docs: configure Autop", body: str = "Prepared by setup."
) -> dict[str, str]:
    return {"title": title, "body": body}


def _file(repo: str, path: str = "AGENTS.md") -> dict:
    return {
        "index": 0,
        "kind": "file",
        "repo": repo,
        "path": path,
        "content": f"# {repo}\n",
        "replaces": False,
        "verification": [
            {
                "name": "tests",
                "command": "pytest -q",
                "exit_status": 0,
                "seconds": 1.0,
                "note": "",
            }
        ],
        "pr": _pr(),
    }


def _proposed(setup_world, writes: list[dict]):
    _world, _svc, store, project, account = setup_world
    session = store.create(project.id, account, kind="setup")
    proposal = {
        "kind": "write_plan",
        "plan": 1,
        "writes": writes,
        "scaffold": {"ref": SCAFFOLD_REF, "version": 1},
        "discarded": False,
        "validation": [],
    }
    with store.db.transaction() as conn:
        conn.execute(
            "UPDATE authoring_sessions SET state = 'proposed', proposal = %s::jsonb "
            "WHERE workspace_id = %s AND id = %s",
            (json.dumps(proposal), store.workspace_id, session.id),
        )
    return store.get(session.id)


def _confirm(setup_world, writes: list[dict]):
    _world, svc, store, project, account = setup_world
    session = _proposed(setup_world, writes)
    setup_plan.confirm(svc, store, session, project, account)
    return session


def _rows(world):
    return world.actions()


def _filing_result(world, session_id, repo_id=APP["id"]):
    response = world.who.get(
        world.who.ws(f"/projects/{world.project}/authoring/{session_id}")
    )
    assert response.status_code == 200, response.text
    return response.json()["filing"]["repos"][str(repo_id)]


def _setup_audits(world):
    with world.api.db.transaction() as conn:
        rows = conn.execute(
            "SELECT detail FROM audit_log WHERE workspace_id = %s "
            "AND action = 'setup.action' ORDER BY id",
            (world.workspace_id,),
        ).fetchall()
    return [row["detail"] for row in rows]


def test_labels_are_atc_fenced_audited_and_recorded(setup_world, monkeypatch):
    world, _svc, store, _project, _account = setup_world
    world.api.fake.labels[APP["full_name"]] = {
        "autop": {"name": "autop", "color": "bad", "description": "old"}
    }
    checked = 0
    real = outbox.claim_current

    def fenced(*args, **kwargs):
        nonlocal checked
        checked += 1
        return real(*args, **kwargs)

    monkeypatch.setattr(outbox, "claim_current", fenced)
    session = _confirm(
        setup_world,
        [{"index": 0, "kind": "labels", "repo": APP["full_name"]}],
    )

    assert world.run_actions() == 1
    current = store.get(session.id)
    assert current.state == "filed"
    assert current.filing["repos"][str(APP["id"])] == {"labels": "done"}
    assert set(world.api.fake.labels[APP["full_name"]]) == set(setup_facts.LABEL_NAMES)
    assert world.api.fake.labels[APP["full_name"]]["autop"]["color"] == "1d76db"
    assert {write["app"] for write in world.api.fake.label_writes} == {"atc"}
    # The existing label's POST refusal and PATCH each need their own fence.
    assert checked == len(setup_facts.SETUP_LABELS) + 1
    row = _rows(world)[0]
    assert row["kind"] == "setup_labels" and row["state"] == "done"
    assert row["result"] == {"labels": list(setup_facts.LABEL_NAMES)}


def test_product_branch_files_and_pr_are_coder_idempotent(setup_world, monkeypatch):
    world, _svc, store, _project, _account = setup_world
    fake = world.api.fake
    checked = 0
    real = outbox.claim_current

    def fenced(*args, **kwargs):
        nonlocal checked
        checked += 1
        return real(*args, **kwargs)

    monkeypatch.setattr(outbox, "claim_current", fenced)
    session = _confirm(setup_world, [_file(APP["full_name"])])
    sid = session.id

    assert world.run_actions() == 1
    branch = f"autop/setup-{sid}"
    assert fake.branch_heads[(APP["full_name"], branch)] == BASE
    assert [write["path"] for write in fake.content_writes] == ["AGENTS.md"]
    assert {write["app"] for write in fake.content_writes} == {"coder"}
    assert {
        write["app"]
        for write in fake.writes
        if write["what"] in {"create_ref", "create_pull"}
    } == {"coder"}
    assert checked == 3  # branch, file and pull; each immediately before its write
    coder_mints = [m for m in fake.minted if m["installation_id"] == 8811]
    assert coder_mints[-1] == {
        "installation_id": 8811,
        "repository_ids": [APP["id"]],
        "permissions": {"contents": "write", "pull_requests": "write"},
    }
    (pull,) = fake.pulls.values()
    assert pull["head"]["ref"] == branch and pull["base"]["ref"] == "main"
    assert pull["labels"] == [] and "Closes" not in pull["body"]
    assert "| Command | Exit status |" in pull["body"]
    assert "| `pytest -q` | 0 |" in pull["body"]
    assert pull["body"].endswith(f"Autop-setup: {sid}/{APP['id']}")
    filing = store.get(sid).filing["repos"][str(APP["id"])]
    assert filing["pr"] == {
        "ref": "acme/app#1",
        "url": "https://github.test/acme/app/pull/1",
    }

    before = (len(fake.writes), len(fake.content_writes), len(fake.pulls))
    mints = len(coder_mints)
    with world.api.db.transaction() as conn:
        conn.execute(
            "UPDATE plane_actions SET state = 'pending', attempts = 1, "
            "not_before = CURRENT_TIMESTAMP WHERE workspace_id = %s "
            "AND group_key = %s AND kind = 'setup_pr'",
            (world.workspace_id, f"setup:{sid}"),
        )
    assert world.run_actions() == 1
    assert (len(fake.writes), len(fake.content_writes), len(fake.pulls)) == before
    assert len([m for m in fake.minted if m["installation_id"] == 8811]) == mints + 1


def test_setup_pr_body_removes_issue_closing_directives(setup_world):
    world, _svc, _store, _project, _account = setup_world
    write = _file(APP["full_name"])
    write["verification"][0]["command"] = "echo 'Fixes #123'"
    write["pr"] = _pr(
        body=(
            "Closes #123\n"
            "Fixes acme/other#456\n"
            "RESOLVED https://github.com/acme/other/issues/789"
        )
    )
    _confirm(setup_world, [write])

    assert world.run_actions() == 1
    body = next(iter(world.api.fake.pulls.values()))["body"]
    assert "Closes #123" not in body
    assert "Fixes acme/other#456" not in body
    assert "RESOLVED https://github.com/acme/other/issues/789" not in body
    assert "Addresses #123" in body
    assert "Addresses acme/other#456" in body
    assert "Addresses https://github.com/acme/other/issues/789" in body
    assert "| `echo 'Fixes #123'` | 0 |" in body
    assert "| echo 'Fixes #123' | 0 |" not in body
    assert "echo 'Addresses #123'" not in body


def test_non_json_pull_response_records_filing_error(setup_world):
    world, _svc, store, _project, _account = setup_world
    world.api.fake.pull_list_non_json = True
    session = _confirm(setup_world, [_file(APP["full_name"])])

    assert world.run_actions() == 1
    current = store.get(session.id)
    result = current.filing["repos"][str(APP["id"])]
    assert current.state == "filing"
    assert "malformed response" in result["error"]
    assert "JSONDecodeError" not in result["error"]
    assert _setup_audits(world)[-1]["outcome"] == {"error": result["error"]}


def test_non_json_contents_put_records_error_and_reconciles(setup_world):
    world, _svc, store, _project, _account = setup_world
    fake = world.api.fake
    session = _confirm(setup_world, [_file(APP["full_name"])])
    branch = f"autop/setup-{session.id}"
    fake.content_write_non_json_once.add((APP["full_name"], branch, "AGENTS.md"))

    assert world.run_actions() == 1
    row = _rows(world)[0]
    assert row["state"] == "pending" and row["attempts"] == 1
    result = store.get(session.id).filing["repos"][str(APP["id"])]
    assert "malformed response" in result["error"]
    assert "JSONDecodeError" not in result["error"]
    assert _setup_audits(world)[-1]["outcome"] == {"error": result["error"]}
    assert len(fake.content_writes) == 1

    with world.api.db.transaction() as conn:
        conn.execute(
            "UPDATE plane_actions SET not_before = CURRENT_TIMESTAMP "
            "WHERE workspace_id = %s AND group_key = %s",
            (world.workspace_id, f"setup:{session.id}"),
        )
    assert world.run_actions() == 1
    assert len(fake.content_writes) == 1
    assert len(fake.pulls) == 1
    assert store.get(session.id).state == "filed"


def test_superseded_claim_stops_before_first_github_write(setup_world, monkeypatch):
    world, _svc, store, _project, _account = setup_world
    real = outbox.claim_current

    def supersede(db, action, **kwargs):
        db.execute(
            "UPDATE plane_actions SET attempts = attempts + 1 WHERE id = %s",
            (action.id,),
        )
        return real(db, action, **kwargs)

    monkeypatch.setattr(outbox, "claim_current", supersede)
    session = _confirm(setup_world, [_file(APP["full_name"])])

    assert world.run_actions() == 1
    assert world.api.fake.writes == []
    assert world.api.fake.content_writes == []
    assert world.api.fake.pulls == {}
    assert store.get(session.id).filing is None
    assert _setup_audits(world) == []


def test_superseded_claim_stops_result_persistence(setup_world, monkeypatch):
    world, _svc, store, _project, _account = setup_world
    real = setup_actions._record

    def supersede(ctx, action, **result):
        ctx.svc.database().execute(
            "UPDATE plane_actions SET attempts = attempts + 1 WHERE id = %s",
            (action.id,),
        )
        return real(ctx, action, **result)

    monkeypatch.setattr(setup_actions, "_record", supersede)
    session = _confirm(setup_world, [_file(APP["full_name"])])

    assert world.run_actions() == 1
    assert [write["what"] for write in world.api.fake.writes] == [
        "create_ref",
        "create_pull",
    ]
    assert [write["path"] for write in world.api.fake.content_writes] == ["AGENTS.md"]
    assert store.get(session.id).filing is None
    assert _setup_audits(world) == []


def test_lost_pull_response_is_reconciled_without_duplicate(setup_world):
    world, _svc, store, _project, _account = setup_world
    fake = world.api.fake
    fake.fail_pull_creates = 1
    session = _confirm(setup_world, [_file(APP["full_name"])])

    assert world.run_actions() == 1
    row = _rows(world)[0]
    assert row["state"] == "pending" and row["attempts"] == 1
    assert "503" in row["last_error"]
    assert "error" in store.get(session.id).filing["repos"][str(APP["id"])]
    written = len(fake.content_writes)
    with world.api.db.transaction() as conn:
        conn.execute(
            "UPDATE plane_actions SET not_before = CURRENT_TIMESTAMP "
            "WHERE workspace_id = %s AND group_key = %s",
            (world.workspace_id, f"setup:{session.id}"),
        )
    assert world.run_actions() == 1
    assert len(fake.pulls) == 1 and len(fake.content_writes) == written
    assert store.get(session.id).state == "filed"


def test_coder_token_mint_failure_is_recorded(setup_world):
    world, _svc, store, _project, _account = setup_world
    world.api.fake.installations[8811].suspended = True
    session = _confirm(setup_world, [_file(APP["full_name"])])

    assert world.run_actions() == 1
    row = _rows(world)[0]
    assert row["state"] == "pending" and "403" in row["last_error"]
    current = store.get(session.id)
    assert current.state == "filing"
    assert "403" in current.filing["repos"][str(APP["id"])]["error"]
    rendered = _filing_result(world, session.id)
    assert rendered["pr"] == {"error": rendered["error"]}
    assert "labels" not in rendered


def test_mixed_repository_steps_keep_each_error_until_that_step_succeeds(
    setup_world, monkeypatch
):
    world, _svc, store, _project, _account = setup_world
    real = setup_actions.issues.ensure_label
    failing = True

    def fail_labels(*args, **kwargs):
        if failing:
            raise GitHubError(503, "POST /repos/{repo}/labels")
        return real(*args, **kwargs)

    monkeypatch.setattr(setup_actions.issues, "ensure_label", fail_labels)
    session = _confirm(
        setup_world,
        [
            {"index": 0, "kind": "labels", "repo": APP["full_name"]},
            _file(APP["full_name"]),
        ],
    )

    assert world.run_actions() == 1
    with world.api.db.transaction() as conn:
        conn.execute(
            "UPDATE plane_actions SET state = 'failed' WHERE workspace_id = %s "
            "AND group_key = %s AND kind = 'setup_labels'",
            (world.workspace_id, f"setup:{session.id}"),
        )
    failing = False
    assert world.run_actions() == 1
    mixed = store.get(session.id)
    result = mixed.filing["repos"][str(APP["id"])]
    assert result["pr"] and "503" in result["error"]
    assert mixed.state == "filing"
    rendered = _filing_result(world, session.id)
    assert rendered["labels"] == {"error": result["error"]}
    assert rendered["pr"] == result["pr"]

    with world.api.db.transaction() as conn:
        conn.execute(
            "UPDATE plane_actions SET state = 'pending', "
            "not_before = CURRENT_TIMESTAMP WHERE workspace_id = %s "
            "AND group_key = %s AND kind = 'setup_labels'",
            (world.workspace_id, f"setup:{session.id}"),
        )
    assert world.run_actions() == 1
    complete = store.get(session.id)
    assert complete.state == "filed"
    assert complete.filing["repos"][str(APP["id"])] == {
        "labels": "done",
        "pr": result["pr"],
    }
    assert _filing_result(world, session.id) == {
        "labels": "done",
        "pr": result["pr"],
    }


def test_scaffold_is_hash_checked_before_copying(setup_world):
    world, _svc, store, _project, _account = setup_world
    fake = world.api.fake
    write = {
        "index": 0,
        "kind": "control_bootstrap",
        "repo": CONTROL["full_name"],
        "files": {
            "AGENTS.md": "# Control\n",
            ".specify/memory/constitution.md": "# Constitution\n",
        },
        "pr": _pr("chore: bootstrap control"),
    }
    session = _confirm(setup_world, [write])
    assert world.run_actions() == 1
    tree_write = next(w for w in fake.writes if w["what"] == "create_tree")
    assert {item["path"] for item in tree_write["body"]["tree"]} == set(SCAFFOLD_FILES)
    assert [item["path"] for item in fake.content_writes] == [
        "AGENTS.md",
        ".specify/memory/constitution.md",
    ]
    pull = next(iter(fake.pulls.values()))
    assert "Scaffold version: 1" in pull["body"]
    assert store.get(session.id).state == "filed"

    fake.scaffold_corrupt = True
    before = (len(fake.content_writes), len(fake.git_commits))
    failed = _confirm(setup_world, [write])
    assert world.run_actions() == 1
    row = next(r for r in _rows(world) if r["group_key"] == f"setup:{failed.id}")
    assert row["state"] == "pending" and "scaffold_hash" in row["last_error"]
    assert (len(fake.content_writes), len(fake.git_commits)) == before
    result = store.get(failed.id).filing["repos"][str(CONTROL["id"])]
    assert "scaffold_hash" in result["error"]


def test_only_failed_repository_is_replanned_and_filed_last(setup_world):
    world, svc, store, project, account = setup_world
    writes = [_file(APP["full_name"]), _file(CONTROL["full_name"])]
    writes[1]["index"] = 1
    with world.api.db.transaction() as conn:
        coder = conn.execute(
            "SELECT installation_id FROM app_installations WHERE app = 'coder' "
            "AND account_id = %s",
            (project.account_id,),
        ).fetchone()["installation_id"]
        conn.execute(
            "DELETE FROM installation_repos WHERE installation_id = %s AND repo_id = %s",
            (coder, CONTROL["id"]),
        )
    session = _confirm(setup_world, writes)

    assert world.run_actions() == 2
    current = store.get(session.id)
    assert current.state == "filing"
    assert current.filing["repos"][str(APP["id"])]["pr"]
    reason = current.filing["repos"][str(CONTROL["id"])]["error"]
    assert CONTROL["full_name"] in reason
    with world.api.db.transaction() as conn:
        conn.execute(
            "INSERT INTO installation_repos (installation_id, repo_id) VALUES (%s, %s)",
            (coder, CONTROL["id"]),
        )
    setup_plan.confirm(svc, store, current, project, account)
    rows = _rows(world)
    assert [(row["repo_id"], row["state"]) for row in rows] == [
        (APP["id"], "done"),
        (CONTROL["id"], "pending"),
    ]
    assert world.run_actions() == 1
    assert store.get(session.id).state == "filed"


def test_lost_coder_installation_skip_names_repository(setup_world):
    world, _svc, store, project, _account = setup_world
    with world.api.db.transaction() as conn:
        conn.execute(
            "UPDATE app_installations SET status = 'deleted' "
            "WHERE app = 'coder' AND account_id = %s",
            (project.account_id,),
        )
    session = _confirm(setup_world, [_file(APP["full_name"])])

    assert world.run_actions() == 1
    result = store.get(session.id).filing["repos"][str(APP["id"])]
    assert APP["full_name"] in result["error"]
    assert "not installed on the organisation" in result["error"]


def test_setup_results_and_audits_never_store_tokens(setup_world, caplog):
    world, _svc, _store, _project, _account = setup_world
    session = _confirm(
        setup_world,
        [
            {"index": 0, "kind": "labels", "repo": APP["full_name"]},
            _file(APP["full_name"]),
        ],
    )
    assert world.run_actions() == 2
    writes = [*world.api.fake.label_writes, *world.api.fake.content_writes]
    writes += [item for item in world.api.fake.writes if item["what"] == "create_pull"]
    assert {item["app"] for item in writes} == {"atc", "coder"}
    assert all(item["app"] != "reviewer" for item in writes)
    with world.api.db.transaction() as conn:
        action_text = " ".join(
            f"{row['payload']} {row['result']} {row['last_error']}"
            for row in conn.execute(
                "SELECT payload, result, last_error FROM plane_actions "
                "WHERE workspace_id = %s AND group_key = %s",
                (world.workspace_id, f"setup:{session.id}"),
            ).fetchall()
        )
        audit_text = " ".join(
            str(row["detail"])
            for row in conn.execute(
                "SELECT detail FROM audit_log WHERE workspace_id = %s",
                (world.workspace_id,),
            ).fetchall()
        )
    exposed = (
        action_text + audit_text + " ".join(record.message for record in caplog.records)
    )
    assert all(token not in exposed for token in world.api.fake.inst_tokens)
    rows = _rows(world)
    assert len(rows) == 2
    assert {row["state"] for row in rows} == {"done"}
    assert _setup_audits(world) == [
        {
            "action_id": rows[0]["id"],
            "project_id": str(rows[0]["project_id"]),
            "session_id": session.id,
            "repo_id": APP["id"],
            "kind": "setup_labels",
            "outcome": {"labels": "done"},
        },
        {
            "action_id": rows[1]["id"],
            "project_id": str(rows[1]["project_id"]),
            "session_id": session.id,
            "repo_id": APP["id"],
            "kind": "setup_pr",
            "outcome": {
                "pr": {
                    "ref": "acme/app#1",
                    "url": "https://github.test/acme/app/pull/1",
                }
            },
        },
    ]
    assert setup_actions.SETUP_SCAFFOLD_REF == SCAFFOLD_REF
