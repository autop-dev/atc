"""Write-plan validation, settlement, confirmation and discard (spec 044 US5)."""

from __future__ import annotations

import copy
import json

import pytest

from atc.flows import authoring, setup, setup_facts, setup_plan
from atc.protocol import SETUP_TURN
from atc.store.authoring import AuthoringStore
from atc.store.workspace import WorkspaceStore
from tests.conftest import requires_db
from tests.world import APP, CONTROL, World

FACTS = {
    "control_repo": {
        "full_name": CONTROL["full_name"],
        "files": {
            "AGENTS.md": False,
            "CLAUDE.md": False,
            ".specify/scripts/bash/create-new-feature.sh": False,
        },
    },
    "repos": [
        {
            "full_name": APP["full_name"],
            "files": {"AGENTS.md": False, "CLAUDE.md": False},
        }
    ],
}


def _pr() -> dict:
    return {"title": "docs: configure Autop", "body": "Prepared by setup."}


def _writes() -> list[dict]:
    return [
        {"index": 0, "kind": "labels", "repo": APP["full_name"]},
        {
            "index": 1,
            "kind": "file",
            "repo": APP["full_name"],
            "path": "AGENTS.md",
            "content": "# Guide\n",
            "replaces": False,
            "commands": [{"name": "test", "command": "pytest -q"}],
            "verification": [
                {
                    "name": "test",
                    "command": "pytest -q",
                    "exit_status": 0,
                    "seconds": 1.5,
                    "note": "",
                }
            ],
            "pr": _pr(),
        },
        {"index": 2, "kind": "labels", "repo": CONTROL["full_name"]},
        {
            "index": 3,
            "kind": "control_bootstrap",
            "repo": CONTROL["full_name"],
            "files": {
                "AGENTS.md": "# Control\n",
                ".specify/memory/constitution.md": "# Constitution\n",
            },
            "pr": {"title": "chore: bootstrap control", "body": "Scaffold."},
        },
    ]


def _plan(writes=None) -> dict:
    return {
        "kind": "plan",
        "reply": "Here is the setup plan.",
        "writes": _writes() if writes is None else writes,
    }


def _check(plan, facts=FACTS) -> list[str]:
    return setup_plan.validate(
        plan,
        project_repos=[APP["full_name"]],
        control=CONTROL["full_name"],
        facts=facts,
    )


def test_validate_accepts_the_contract_plan_and_names_each_rule():
    assert _check(_plan()) == []
    cases = []

    def case(rule, change):
        plan, facts = _plan(), copy.deepcopy(FACTS)
        change(plan, facts)
        cases.append((rule, plan, facts))

    case(
        "repo_outside_project", lambda p, f: p["writes"][0].update(repo="elsewhere/app")
    )
    case("path_not_allowed", lambda p, f: p["writes"][1].update(path="README.md"))
    case(
        "claude_md_not_import",
        lambda p, f: p["writes"][1].update(path="CLAUDE.md", content="bad"),
    )
    case("content_too_large", lambda p, f: p["writes"][1].update(content="x" * 65_537))
    case(
        "labels_duplicate",
        lambda p, f: p["writes"].insert(
            1, {"index": 1, "kind": "labels", "repo": APP["full_name"]}
        ),
    )
    case(
        "bootstrap_not_control",
        lambda p, f: p["writes"][3].update(repo=APP["full_name"]),
    )
    case(
        "bootstrap_not_needed",
        lambda p, f: f["control_repo"]["files"].update(
            {".specify/scripts/bash/create-new-feature.sh": True}
        ),
    )
    case(
        "bootstrap_files",
        lambda p, f: p["writes"][3]["files"].update({"AGENTS.md": "{{org}}"}),
    )
    case("commands_missing", lambda p, f: p["writes"][1].pop("commands"))
    case(
        "commands_too_many",
        lambda p, f: p["writes"][1].update(
            commands=[{"name": "x", "command": "true"}] * 9
        ),
    )
    case(
        "command_invalid",
        lambda p, f: p["writes"][1].update(
            commands=[{"name": "x", "command": "x" * 201}]
        ),
    )
    case(
        "command_invalid",
        lambda p, f: p["writes"][1].update(commands=[{"name": "x", "command": "a\nb"}]),
    )
    case("pr_missing", lambda p, f: p["writes"][1].pop("pr"))
    case("pr_title", lambda p, f: p["writes"][1]["pr"].update(title=""))
    case("pr_title", lambda p, f: p["writes"][1]["pr"].update(title="x" * 121))
    case(
        "pr_body_too_large", lambda p, f: p["writes"][1]["pr"].update(body="x" * 16_385)
    )
    case("replaces_mismatch", lambda p, f: p["writes"][1].update(replaces=True))
    case("too_large", lambda p, f: p.update(reply="x" * (512 * 1024)))
    case(
        "redaction_would_alter",
        lambda p, f: p["writes"][1].update(content="ghp_" + "x" * 36),
    )
    for rule, plan, facts in cases:
        for index, write in enumerate(plan["writes"]):
            write["index"] = index
        assert any(error.endswith(rule) for error in _check(plan, facts)), rule


@pytest.mark.parametrize(("profiles", "replaces"), [([], False), (["README"], True)])
def test_validate_resolves_control_profile_presence(profiles, replaces):
    facts = copy.deepcopy(FACTS)
    facts["control_repo"]["profiles"] = profiles
    writes = [
        {
            "index": 0,
            "kind": "file",
            "repo": CONTROL["full_name"],
            "path": "profile/README.md",
            "content": "# Project profiles\n",
            "replaces": replaces,
            "pr": _pr(),
        }
    ]

    assert _check(_plan(writes), facts) == []


def test_validate_enforces_plan_and_per_repository_caps():
    assert _check({"kind": "plan", "reply": "x", "writes": []}) == ["empty_plan"]
    assert _check({**_plan(), "choices": ["x"] * 7}) == ["choices_too_many"]

    writes = []
    for index in range(7):
        write = {
            "index": index,
            "kind": "file",
            "repo": APP["full_name"],
            "path": "CLAUDE.md",
            "content": setup_plan.CLAUDE_IMPORT,
            "replaces": False,
        }
        if index == 0:
            write["pr"] = _pr()
        writes.append(write)
    assert any(error.endswith("too_many_files") for error in _check(_plan(writes)))

    duplicate_pr = _writes()[:2]
    duplicate_pr.append(
        {
            "index": 2,
            "kind": "file",
            "repo": APP["full_name"],
            "path": "CLAUDE.md",
            "content": setup_plan.CLAUDE_IMPORT,
            "replaces": False,
            "pr": _pr(),
        }
    )
    assert any(error.endswith("pr_duplicate") for error in _check(_plan(duplicate_pr)))

    duplicate_bootstrap = _writes()
    duplicate_bootstrap.append({**copy.deepcopy(duplicate_bootstrap[-1]), "index": 4})
    assert any(
        error.endswith("bootstrap_duplicate")
        for error in _check(_plan(duplicate_bootstrap))
    )


def test_validate_accepts_more_than_64_writes_within_specified_caps():
    repos = [f"acme/app-{index}" for index in range(22)]
    writes = []
    for repo in repos:
        writes.extend(
            [
                {"kind": "labels", "repo": repo},
                {
                    "kind": "file",
                    "repo": repo,
                    "path": "AGENTS.md",
                    "content": "# Guide\n",
                    "replaces": False,
                    "commands": [{"name": "test", "command": "pytest -q"}],
                    "pr": _pr(),
                },
                {
                    "kind": "file",
                    "repo": repo,
                    "path": "CLAUDE.md",
                    "content": setup_plan.CLAUDE_IMPORT,
                    "replaces": False,
                },
            ]
        )
    for index, write in enumerate(writes):
        write["index"] = index
    facts = {
        "repos": [
            {
                "full_name": repo,
                "files": {"AGENTS.md": False, "CLAUDE.md": False},
            }
            for repo in repos
        ]
    }

    assert len(writes) == 66
    assert (
        setup_plan.validate(
            _plan(writes),
            project_repos=repos,
            control=CONTROL["full_name"],
            facts=facts,
        )
        == []
    )


@pytest.mark.parametrize("field", ["reply", "choices", "provider_session"])
def test_validate_rejects_credentials_outside_writes(field):
    plan = _plan()
    secret = "ghp_" + "x" * 36
    plan[field] = [secret] if field == "choices" else secret
    assert _check(plan) == ["redaction_would_alter"]


@pytest.fixture
def setup_chat(api, monkeypatch):
    w = World(api)
    api.fake.trees[(APP["full_name"], "main")] = []
    api.fake.trees[(CONTROL["full_name"], "main")] = []
    ref = "b" * 40
    monkeypatch.setattr(setup_facts, "SETUP_SCAFFOLD_REF", ref)
    setup._template_cache[ref] = {
        path: f"template:{path}" for path in setup.TEMPLATE_PATHS
    }
    store = AuthoringStore(api.db, w.workspace_id)
    project = WorkspaceStore(api.db, w.workspace_id).project(w.project)
    with api.db.transaction() as conn:
        account = str(
            conn.execute(
                "SELECT tenant_id FROM workspaces WHERE id = %s", (w.workspace_id,)
            ).fetchone()["tenant_id"]
        )
    return w, api.app.state.services, store, project, account


def _queue(setup_chat, kind="setup"):
    w, svc, store, project, account = setup_chat
    session = store.create(project.id, account, kind=kind)
    if kind == "setup":
        response = w.who.post(
            w.who.ws(f"/projects/{w.project}/authoring/{session.id}/messages"),
            json={"content": "Set us up"},
        )
        assert response.status_code == 201, response.text
        claimed = w.runner.claim(
            protocol_min=SETUP_TURN, protocol_max=SETUP_TURN, kinds=["setup_turn"]
        ).json()["job"]
    else:
        _, job = authoring.send_message(svc, store, session, project, "Plan work")
        claimed = w.runner.claim(kinds=["authoring_turn"]).json()["job"]
        assert claimed["job_id"] == job.id
    return session, claimed


@requires_db
def test_setup_settle_shares_ask_and_failure_and_dispatches_by_kind(setup_chat):
    w, _, store, _, _ = setup_chat
    asked, job = _queue(setup_chat)
    w.report(job, {"turn": {"kind": "ask", "reply": "Which one?", "choices": ["app"]}})
    current = store.get(asked.id)
    assert current.state == "open" and current.messages[-1].choices == ("app",)

    failed, job = _queue(setup_chat)
    w.report(job, {"note": "agent crashed"}, "fail")
    current = store.get(failed.id)
    assert current.state == "open" and current.messages[-1].role == "plane"

    mismatch, job = _queue(setup_chat)
    w.report(job, {"turn": {"kind": "propose", "reply": "wrong"}})
    assert "unknown_kind" in store.get(mismatch.id).messages[-1].content
    authoring_session, job = _queue(setup_chat, "authoring")
    w.report(job, {"turn": {"kind": "plan", "reply": "wrong", "writes": []}})
    assert "unknown_kind" in store.get(authoring_session.id).messages[-1].content


@requires_db
def test_valid_and_invalid_plans_settle_without_planning_writes(setup_chat):
    w, _, store, _, _ = setup_chat
    valid, job = _queue(setup_chat)
    with w.api.db.transaction() as conn:
        facts = conn.execute(
            "SELECT packet->'facts' AS facts FROM jobs WHERE id = %s", (job["job_id"],)
        ).fetchone()["facts"]
    writes = _writes()[:2]
    writes[1]["replaces"] = facts["repos"][0]["files"]["AGENTS.md"]
    w.report(job, {"turn": _plan(writes)})
    current = store.get(valid.id)
    assert current.state == "proposed" and current.proposal["plan"] == 1
    assert current.proposal["kind"] == "write_plan"
    assert current.proposal["writes"] == writes and not w.actions()
    assert current.proposal["scaffold"] == {"ref": "b" * 40, "version": 1}

    invalid, job = _queue(setup_chat)
    bad = _plan(_writes()[:2])
    bad["writes"][1]["path"] = "README.md"
    w.report(job, {"turn": bad})
    current = store.get(invalid.id)
    assert current.state == "open" and current.proposal is None
    assert "writes[1]: path_not_allowed" in current.messages[-1].content

    malformed, job = _queue(setup_chat)
    bad = _plan(_writes()[:2])
    bad["writes"][1]["verification"] = True
    w.report(job, {"turn": bad})
    current = store.get(malformed.id)
    assert current.state == "open" and current.proposal is None
    assert "writes[1]: invalid_json" in current.messages[-1].content


def _proposed(setup_chat, writes=None):
    w, _, store, project, account = setup_chat
    session = store.create(project.id, account, kind="setup")
    proposal = {
        "plan": 1,
        "writes": _writes() if writes is None else writes,
        "scaffold": {"ref": "b" * 40, "version": 1},
        "discarded": False,
        "validation": [],
    }
    with w.api.db.transaction() as conn:
        conn.execute(
            "UPDATE authoring_sessions SET state = 'proposed', proposal = %s::jsonb WHERE id = %s",
            (json.dumps(proposal), session.id),
        )
    return store.get(session.id)


@requires_db
def test_confirm_plans_ordered_payloads_once_and_records_confirmer(setup_chat):
    w, svc, store, project, account = setup_chat
    session = _proposed(setup_chat)
    done = setup_plan.confirm(svc, store, session, project, account)
    assert (done.state, done.confirmed_by) == ("filing", account)
    with w.api.db.transaction() as conn:
        audit = conn.execute(
            "SELECT action, detail FROM audit_log WHERE workspace_id = %s "
            "AND action = 'authoring.filing' AND detail->>'session_id' = %s",
            (w.workspace_id, session.id),
        ).fetchall()
    assert [dict(row) for row in audit] == [
        {
            "action": "authoring.filing",
            "detail": {
                "session_id": session.id,
                "from": "proposed",
                "project_id": str(project.id),
            },
        }
    ]
    actions = w.actions()
    assert [action["kind"] for action in actions] == [
        "setup_labels",
        "setup_labels",
        "setup_pr",
        "setup_pr",
    ]
    assert [action["dedup_key"] for action in actions] == [
        f"setup:{session.id}:{APP['id']}:labels",
        f"setup:{session.id}:{CONTROL['id']}:labels",
        f"setup:{session.id}:{APP['id']}:pr",
        f"setup:{session.id}:{CONTROL['id']}:pr",
    ]
    assert {action["group_key"] for action in actions} == {f"setup:{session.id}"}
    app_pr = actions[2]["payload"]
    assert app_pr["files"][0]["verification"][0]["exit_status"] == 0
    assert app_pr["pr"] == _pr() and app_pr["bootstrap"] is None
    control_pr = actions[3]["payload"]
    assert control_pr["bootstrap"]["scaffold_ref"] == "b" * 40
    assert control_pr["scaffold"] == {"ref": "b" * 40, "version": 1}

    with w.api.db.transaction() as conn:
        conn.execute(
            "DELETE FROM plane_actions WHERE group_key = %s", (f"setup:{session.id}",)
        )
        conn.execute(
            "UPDATE authoring_sessions SET filing = %s::jsonb WHERE id = %s",
            (json.dumps({"repos": {str(APP["id"]): {"labels": "done"}}}), session.id),
        )
    setup_plan.confirm(svc, store, store.get(session.id), project, account)
    assert [action["repo_id"] for action in w.actions()] == [
        CONTROL["id"],
        APP["id"],  # Ensured labels do not imply that its PR was written.
        CONTROL["id"],
    ]


@requires_db
def test_control_file_only_pr_keeps_the_reviewed_scaffold_reference(
    setup_chat, monkeypatch
):
    w, svc, store, project, account = setup_chat
    writes = [
        {
            "index": 0,
            "kind": "file",
            "repo": CONTROL["full_name"],
            "path": "AGENTS.md",
            "content": "# Control\n",
            "replaces": False,
            "pr": _pr(),
        }
    ]
    session = _proposed(setup_chat, writes)
    monkeypatch.setattr(setup_facts, "SETUP_SCAFFOLD_REF", "c" * 40)

    setup_plan.confirm(svc, store, session, project, account)

    (action,) = w.actions()
    assert action["kind"] == "setup_pr"
    assert action["payload"]["bootstrap"] is None
    assert action["payload"]["scaffold"] == {"ref": "b" * 40, "version": 1}


@requires_db
def test_setup_confirmation_plans_registered_handlers(setup_chat):
    from atc import actions

    w, svc, store, project, account = setup_chat
    session = _proposed(setup_chat)

    setup_plan.confirm(svc, store, session, project, account)

    rows = w.actions()
    assert {row["state"] for row in rows} == {"pending"}
    assert {row["attempts"] for row in rows} == {0}
    assert {"setup_labels", "setup_pr"} <= actions.HANDLERS.keys()


@requires_db
def test_discard_reopens_marks_plan_and_plans_nothing(setup_chat):
    w, svc, store, _, account = setup_chat
    session = _proposed(setup_chat)
    done = setup_plan.discard(svc, store, session, account)
    assert done.state == "open" and done.proposal["discarded"] is True
    assert (done.messages[-1].role, done.messages[-1].content) == (
        "plane",
        "plan discarded",
    )
    assert w.actions() == []
