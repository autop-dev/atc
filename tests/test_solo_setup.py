"""Exercise Solo setup against temporary git directories and the real stores."""

import json
import logging
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from atc.auth.sessions import token_hash
from atc.flows import prepare
from atc.github import issues
from atc.github.client import GitHubRefused
from atc.protocol import PROTOCOL_MAX, PROTOCOL_MIN
from atc.solo import bootstrap, gitread, setup
from atc.store import JobStore, WorkspaceStore
from atc.store.runners import RunnerStore
from tests.solo_world import CONTROL, GIT_IDENTITY, REPO, _git, solo_app
from tests.test_solo_pulls import solo as solo
from tests.test_solo_tasks_api import _review
from tests.test_solo_tasks_api import api as api
from tests.test_solo_tasks_api import linked as linked


@pytest.fixture
def args(tmp_path):
    control = tmp_path / "control.git"
    product = tmp_path / "product.git"
    _git(tmp_path, "init", "-q", "--bare", "-b", "main", str(control))
    _git(tmp_path, "init", "-q", "--bare", "-b", "trunk", str(product))
    return [
        "init",
        "--project",
        "My Project",
        "--control",
        str(control),
        "--repo",
        f"product={product}",
        "--git-name",
        GIT_IDENTITY["name"],
        "--git-email",
        GIT_IDENTITY["email"],
        "--pre-review",
        "codex:sol",
        "--review",
        "claude",
    ]


@pytest.fixture
def solo_db(db, migrated_url, monkeypatch):
    monkeypatch.setenv("ATC_DATABASE_URL", migrated_url)
    monkeypatch.setenv("ATC_PROFILE", "solo")
    monkeypatch.setenv("ATC_SOLO_USER", "operator")
    return db


def _snapshot(db):
    with db.transaction() as conn:
        return {
            table: conn.execute(
                f"SELECT to_jsonb(t) AS row FROM {table} t ORDER BY to_jsonb(t)"
            ).fetchall()
            for table in (
                "tenants",
                "workspaces",
                "github_accounts",
                "workspace_orgs",
                "app_installations",
                "github_repos",
                "installation_repos",
                "forge_repos",
                "projects",
                "project_repos",
                "runners",
                "runner_enrollments",
            )
        }


def test_init_creates_project_repositories_and_identity(solo_db, args, capsys):
    assert setup.main(args) == 0
    assert capsys.readouterr() == ("", "")
    store = WorkspaceStore(solo_db, bootstrap.WORKSPACE_ID)
    (project,) = store.projects()
    assert (project.name, project.slug, project.status) == (
        "My Project",
        "my-project",
        "active",
    )
    assert (project.board_number, project.board_node_id) == (1, "local-board")
    assert project.config == {
        "git_identity": GIT_IDENTITY,
        "agents": {
            "flows": {
                "pre_review": {"runtime": "codex", "model": "sol"},
                "pr_review": {"runtime": "claude"},
            }
        },
    }
    with solo_db.transaction() as conn:
        rows = conn.execute(
            "SELECT g.id, g.full_name, g.default_branch, f.git_dir, "
            "array_agg(i.installation_id ORDER BY i.installation_id) AS installations "
            "FROM github_repos g JOIN forge_repos f ON f.repo_id = g.id "
            "JOIN installation_repos i ON i.repo_id = g.id GROUP BY g.id, f.git_dir "
            "ORDER BY g.full_name"
        ).fetchall()
    assert project.repo_ids == tuple(row["id"] for row in rows)
    assert project.control_repo_id == rows[0]["id"]
    assert [
        (row["full_name"], row["default_branch"], Path(row["git_dir"])) for row in rows
    ] == [
        ("local/control", "main", Path(args[4]).resolve()),
        ("local/product", "trunk", Path(args[6].partition("=")[2]).resolve()),
    ]
    assert all(
        row["installations"] == sorted(bootstrap.INSTALLATION_IDS.values())
        for row in rows
    )


def test_init_twice_changes_nothing(solo_db, args, capsys):
    args += ["--runner", "desktop"]
    assert setup.main(args) == 0
    assert capsys.readouterr().out.startswith("autop_enroll_")
    before = _snapshot(solo_db)

    assert setup.main(args) == 0
    assert capsys.readouterr() == ("", "")
    assert _snapshot(solo_db) == before


def test_repeat_init_updates_only_identity_and_supplied_flows(solo_db, args):
    setup.main(args)
    store = WorkspaceStore(solo_db, bootstrap.WORKSPACE_ID)
    (project,) = store.projects()
    store.update_project(
        project.id, config={**project.config, "limits": {"reviewer_rounds": 3}}
    )
    args[8] = "New Operator"
    del args[11:13]
    args[-1] = "codex"
    setup.main(args)
    (updated,) = store.projects()
    assert updated.id == project.id
    assert updated.repo_ids == project.repo_ids
    assert updated.config == {
        "git_identity": {**GIT_IDENTITY, "name": "New Operator"},
        "limits": {"reviewer_rounds": 3},
        "agents": {
            "flows": {
                "pre_review": {"runtime": "codex", "model": "sol"},
                "pr_review": {"runtime": "codex"},
            }
        },
    }


def test_printed_token_registers_a_runner(solo_db, args, clean_env, capsys):
    assert setup.main([*args, "--runner", "desktop"]) == 0
    output = capsys.readouterr()
    (token,) = output.out.splitlines()
    assert token.startswith("autop_enroll_")
    assert output.err == ""
    app = solo_app(clean_env, solo_db)
    client = TestClient(app, base_url=clean_env["ATC_PUBLIC_URL"])
    try:
        request = {
            "json": {"protocol_min": PROTOCOL_MIN, "protocol_max": PROTOCOL_MAX},
            "headers": {"Authorization": f"Bearer {token}"},
        }
        response = client.post("/api/runner/v1/register", **request)
        assert response.status_code == 200
        (runner,) = RunnerStore(solo_db, bootstrap.WORKSPACE_ID).runners()
        assert runner.id == response.json()["runner_id"]
        assert runner.name == "desktop"
        assert client.post("/api/runner/v1/register", **request).status_code == 401
    finally:
        client.close()
        app.state.services.close()


def test_init_plans_preparation_and_retries_after_identity_repair(
    solo_db, args, clean_env, capsys, tmp_path
):
    args += ["--runner", "desktop"]
    assert setup.main(args) == 0
    token = capsys.readouterr().out.strip()
    app = solo_app(clean_env, solo_db)
    client = TestClient(app, base_url=clean_env["ATC_PUBLIC_URL"])
    protocol = {"protocol_min": PROTOCOL_MIN, "protocol_max": PROTOCOL_MAX}
    try:
        registration = client.post(
            "/api/runner/v1/register",
            json={**protocol, "repos_ready": [CONTROL, REPO]},
            headers={"Authorization": f"Bearer {token}"},
        )
        assert registration.status_code == 200, registration.text
        runner = registration.json()
        client.headers["Authorization"] = f"Bearer {runner['credential']}"

        store = WorkspaceStore(solo_db, bootstrap.WORKSPACE_ID)
        (before,) = store.projects()
        extra = tmp_path / "extra.git"
        _git(tmp_path, "init", "-q", "--bare", "-b", "main", str(extra))
        args += ["--repo", f"extra={extra}"]
        assert setup.main(args) == 0
        assert capsys.readouterr() == ("", "")
        (project,) = store.projects()
        (extra_id,) = set(project.repo_ids) - set(before.repo_ids)
        jobs = JobStore(solo_db, bootstrap.WORKSPACE_ID)
        key = prepare.idempotency_key(runner["runner_id"], extra_id)
        original = jobs.get_job_by_idempotency_key(key)
        assert (original.kind, original.target, original.state) == (
            "prepare_repo",
            "local/extra",
            "queued",
        )

        config = dict(project.config)
        del config["git_identity"]
        store.update_project(project.id, config=config)
        claim = {**protocol, "wait_seconds": 0}
        refused = client.post("/api/runner/v1/claim", json=claim)
        assert refused.status_code == 200, refused.text
        assert refused.json()["job"] is None
        failed = jobs.get_job_by_idempotency_key(key)
        assert failed.state == "failed"
        assert failed.note == "solo: commit identity is not configured"

        args[args.index("--git-name") + 1] = "New Operator"
        assert setup.main(args) == 0
        response = client.post("/api/runner/v1/claim", json=claim)
        assert response.status_code == 200, response.text
        retry = response.json()["job"]
        assert retry["kind"] == "prepare_repo"
        assert retry["job_id"] != original.id
        assert retry["repo"]["git_dir"] == str(extra.resolve())
        assert retry["git_identity"] == {**GIT_IDENTITY, "name": "New Operator"}
    finally:
        client.close()
        app.state.services.close()


@pytest.mark.parametrize(
    "command",
    [
        None,
        [
            "task",
            "--project",
            "solo",
            "--repo",
            "product",
            "--title",
            "Task",
            "--body-file",
            "missing.md",
        ],
        ["state", "--project", "solo", "--repo", "product", "--number", "1"],
    ],
    ids=["init", "task", "state"],
)
def test_cloud_profile_is_refused(solo_db, args, command, monkeypatch, capsys):
    monkeypatch.setenv("ATC_PROFILE", "cloud")
    before = _snapshot(solo_db)
    monkeypatch.setattr(setup, "migrate", lambda _: pytest.fail("unexpected migration"))
    with pytest.raises(SystemExit) as error:
        setup.main(command or args)
    assert error.value.code != 0
    assert "ATC_PROFILE=solo" in capsys.readouterr().err
    assert _snapshot(solo_db) == before


@pytest.mark.parametrize(
    ("flag", "value"),
    [
        ("--control", "relative.git"),
        ("--repo", "product=relative.git"),
        ("--repo", "product=missing"),
        ("--repo", "bad/name=product"),
        ("--project", "?!"),
        ("--git-email", "invalid"),
        ("--git-name", ""),
        ("--pre-review", "bad-runtime"),
        ("--review", "codex:"),
        ("--runner", "bad/name"),
    ],
)
def test_bad_arguments_are_named(args, tmp_path, flag, value, monkeypatch, capsys):
    monkeypatch.setenv("ATC_PROFILE", "solo")
    monkeypatch.setattr(setup, "migrate", lambda _: pytest.fail("unexpected migration"))
    if value == "product=missing":
        value = f"product={tmp_path / 'missing.git'}"
    elif value == "bad/name=product":
        value = f"bad/name={tmp_path / 'product.git'}"
    if flag in args:
        args[args.index(flag) + 1] = value
    else:
        args.extend([flag, value])
    with pytest.raises(SystemExit) as error:
        setup.main(args)
    assert error.value.code != 0
    output = capsys.readouterr()
    assert output.out == ""
    assert flag in output.err.partition("error:")[2]


@pytest.mark.parametrize("route", ["claude", "claude:opus"])
def test_pre_review_matching_implement_is_refused(solo_db, args, route, capsys):
    before = _snapshot(solo_db)
    args[args.index("--pre-review") + 1] = route
    with pytest.raises(SystemExit) as error:
        setup.main(args)
    assert error.value.code == 2
    output = capsys.readouterr()
    assert output.out == ""
    diagnostic = output.err.partition("error:")[2]
    assert "--pre-review" in diagnostic
    assert "same runtime and model as implement (claude/opus)" in diagnostic
    assert _snapshot(solo_db) == before


def test_token_is_not_logged(solo_db, args, capsys, caplog):
    caplog.set_level(logging.DEBUG)
    assert setup.main([*args, "--runner", "desktop"]) == 0
    output = capsys.readouterr()
    (token,) = output.out.splitlines()
    assert token.startswith("autop_enroll_")
    assert token not in output.err
    assert token not in caplog.text
    with solo_db.transaction() as conn:
        row = conn.execute("SELECT token_hash FROM runner_enrollments").fetchone()
        assert row == {"token_hash": token_hash(token)}
        assert not conn.execute("SELECT 1 FROM audit_log").fetchone()


def test_repository_conflict_rolls_back_project_and_control(
    solo_db, args, tmp_path, capsys
):
    setup.main(args)
    before = _snapshot(solo_db)
    other = tmp_path / "other.git"
    _git(tmp_path, "init", "-q", "--bare", "-b", "main", str(other))
    args[2], args[4], args[6] = "Other Project", str(other), f"product={other}"
    with pytest.raises(SystemExit):
        setup.main(args)
    assert "repository with this name already exists" in capsys.readouterr().err
    assert _snapshot(solo_db) == before


def test_setup_git_head_read_cannot_write(args):
    with pytest.raises(GitHubRefused):
        gitread.run(args[4], "symbolic-ref", "HEAD", "refs/heads/other")
    assert gitread.run(args[4], "symbolic-ref", "HEAD") == b"refs/heads/main\n"


def test_task_is_stored_like_the_route_stores_it(solo_db, solo, api, tmp_path, capsys):
    client, path, payload = api
    services, project, repo_id, token, *_ = solo
    body_file = tmp_path / "task.md"
    body = "Describe the change.\r\n\r\nKeep the café example.\r\n"
    body_file.write_bytes(body.encode("utf-8"))
    command = ["task", "--project", project.slug, "--repo", "product"]
    assert (
        setup.main(
            [*command, "--title", payload["title"], "--body-file", str(body_file)]
        )
        == 0
    )
    assert capsys.readouterr() == ("1\n", "")
    response = client.post(path, json={**payload, "body": body})
    assert response.status_code == 201
    assert response.json()["number"] == 2
    from_command = issues.issue(services.github, token, REPO, 1)
    from_route = issues.issue(services.github, token, REPO, 2)
    for key in ("title", "body", "state", "labels", "user"):
        assert from_command[key] == from_route[key]
    assert from_command["body"] == body
    assert from_command["user"] == {"login": "operator"}
    assert {label["name"] for label in from_command["labels"]} == {"P0", "autop"}
    with solo_db.transaction() as conn:
        opened = conn.execute(
            "SELECT payload->'issue' AS issue FROM forge_events "
            "WHERE repo_id = %s AND event = 'issues' AND action = 'opened' ORDER BY id",
            (repo_id,),
        ).fetchall()
    assert opened == [{"issue": from_command}, {"issue": from_route}]


def test_state_prints_the_state_document(solo_db, solo, api, linked, capsys):
    path, change = linked
    _review(solo, change)
    command = ["state", "--project", solo[1].slug, "--repo", "product"]
    assert setup.main([*command, "--number", path.rsplit("/", 1)[-1]]) == 0
    output = capsys.readouterr()
    assert output.err == ""
    response = api[0].get(path)
    assert response.status_code == 200
    data = json.loads(output.out)
    assert data == response.json()
    assert data["approved_sha"] == solo[-1]


@pytest.mark.parametrize(
    ("command", "repo", "expected"),
    [
        ("task", "missing", "repository does not exist in the project"),
        ("state", "missing", "repository does not exist in the project"),
        ("state", "product", "task does not exist"),
    ],
)
def test_unknown_repository_or_number_exits_nonzero(
    solo_db, args, tmp_path, capsys, command, repo, expected
):
    assert setup.main(args) == 0
    args = [command, "--project", "my-project", "--repo", repo]
    if command == "task":
        body_file = tmp_path / "task.md"
        body_file.write_text("Description", encoding="utf-8")
        args += ["--title", "Task", "--body-file", str(body_file)]
    else:
        args += ["--number", "99"]
    with pytest.raises(SystemExit) as error:
        setup.main(args)
    assert error.value.code != 0
    output = capsys.readouterr()
    assert output.out == ""
    (reason,) = output.err.splitlines()
    assert reason.endswith(f"error: {expected}")
