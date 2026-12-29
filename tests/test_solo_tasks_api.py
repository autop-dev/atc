import pytest
from fastapi.testclient import TestClient

from atc.app import create_app
from atc.auth import sessions
from atc.github import issues, pulls
from atc.redact import MARK
from atc.settings import Settings
from atc.solo import heads
from atc.solo.bootstrap import TENANT_ID
from atc.solo.repos import register
from atc.store import WorkspaceStore
from tests.test_solo_pulls import REPO, _create, _git
from tests.test_solo_pulls import solo as solo


@pytest.fixture
def api(solo, db):
    services, project, repo_id, *_ = solo
    settings = services.settings
    app = create_app(settings, db=db)
    token = sessions.new_token()
    assert services.identity.create_session(sessions.token_hash(token), TENANT_ID, 60)
    client = TestClient(app, base_url=settings.public_url)
    client.cookies.set(sessions.session_cookie_name(settings), token)
    client.headers.update(
        {
            "Origin": settings.web_origin,
            "X-CSRF-Token": sessions.csrf_token(settings, token),
        }
    )
    path = f"/api/v1/workspaces/{project.workspace_id}/projects/{project.id}/solo/tasks"
    yield client, path, {"repo_id": repo_id, "title": "Task", "body": "Description"}
    client.close()
    app.state.services.releases.close()


@pytest.fixture
def linked(api, solo):
    client, path, payload = api
    services, _, repo_id, token, _, _ = solo
    number = client.post(path, json=payload).json()["number"]
    issue = issues.issue(services.github, token, REPO, number)
    change = _create(solo)
    pulls.add_native_link(services.github, token, issue["node_id"], change["node_id"])
    return f"{path}/{repo_id}/{number}", change["number"]


def _review(solo, number, *, event="APPROVE", sha=None, human=False):
    services, _, _, _, _, head = solo
    token = "" if human else services.apps["reviewer"].token
    return pulls.post_review(
        services.github,
        token,
        REPO,
        number,
        commit_id=sha or head,
        event=event,
        body="",
    )


def test_create_task_stores_labels_author_and_returns_number(api, solo):
    client, path, payload = api
    services, _, repo_id, token, _, _ = solo
    secret = "ghp_" + "a" * 24
    created = client.post(path, json={**payload, "body": f"Description {secret}"})
    assert created.status_code == 201
    assert created.json() == {"repo": REPO, "number": 1}
    issue = issues.issue(services.github, token, REPO, 1)
    assert issue["user"] == {"login": "operator"}
    assert {label["name"] for label in issue["labels"]} == {"P0", "autop"}
    state = client.get(f"{path}/{repo_id}/1").json()
    assert set(state["task"].pop("labels")) == {"P0", "autop"}
    assert state == {
        "task": {
            "number": 1,
            "title": "Task",
            "body": f"Description {MARK}",
            "state": "open",
        },
        "change": None,
        "reviews": [],
        "approved_sha": None,
    }


def test_paused_project_refuses_task_creation_without_writes(api, solo, db):
    client, path, payload = api
    _, project, repo_id, *_ = solo
    created = client.post(path, json=payload)
    assert created.status_code == 201
    number = created.json()["number"]
    WorkspaceStore(db, project.workspace_id).update_project(project.id, status="paused")

    refused = client.post(path, json={**payload, "title": "Refused task"})
    assert refused.status_code == 422
    assert refused.json() == {"detail": "the project is paused"}

    state = client.get(f"{path}/{repo_id}/{number}")
    assert state.status_code == 200
    assert state.json()["task"]["title"] == payload["title"]
    with db.transaction() as conn:
        items = conn.execute(
            "SELECT number FROM forge_items WHERE repo_id = %s", (repo_id,)
        ).fetchall()
        events = conn.execute(
            "SELECT event, action FROM forge_events WHERE repo_id = %s", (repo_id,)
        ).fetchall()
    assert items == [{"number": number}]
    assert events == [{"event": "issues", "action": "opened"}]


def test_state_has_task_change_reviews_and_approved_sha(api, solo, linked):
    path, number = linked
    head = solo[-1]
    review = _review(solo, number)
    response = api[0].get(path)
    assert response.status_code == 200
    state = response.json()
    assert set(state["task"].pop("labels")) == {"P0", "autop"}
    assert state == {
        "task": {
            "number": 1,
            "title": "Task",
            "body": "Description",
            "state": "open",
        },
        "change": {
            "number": number,
            "branch": "work",
            "base": "main",
            "head_sha": head,
            "draft": True,
            "state": "open",
        },
        "reviews": [
            {
                "id": review["id"],
                "author": "autop-reviewer[bot]",
                "state": "APPROVED",
                "commit_id": head,
                "submitted_at": review["submitted_at"],
            }
        ],
        "approved_sha": head,
    }
    assert api[0].get(f"{api[1]}/{solo[2]}/{number}").status_code == 404


def test_approved_only_for_reviewer_approval_of_the_current_head(api, solo, linked):
    path, number = linked
    client = api[0]
    for fields, expected in [
        ({"human": True}, None),
        ({"sha": solo[-2]}, None),
        ({}, solo[-1]),
        ({"human": True, "event": "REQUEST_CHANGES"}, solo[-1]),
        ({"event": "REQUEST_CHANGES"}, None),
        ({}, solo[-1]),
        ({"event": "COMMENT"}, None),
    ]:
        _review(solo, number, **fields)
        assert client.get(path).json()["approved_sha"] == expected


def test_approval_lapses_when_the_head_moves(api, solo, linked, tmp_path):
    path, number = linked
    _review(solo, number)
    assert api[0].get(path).json()["approved_sha"] == solo[-1]
    worktree = tmp_path / "product"
    _git(worktree, "commit", "--allow-empty", "-qm", "revision")
    heads.observe(solo[0], solo[2])
    state = api[0].get(path).json()
    assert state["change"]["head_sha"] == _git(worktree, "rev-parse", "HEAD")
    assert state["reviews"][0]["commit_id"] == solo[-1]
    assert state["approved_sha"] is None


def test_routes_are_404_in_cloud(clean_env):
    app = create_app(Settings.from_env(clean_env))
    path = "/api/v1/workspaces/ws/projects/project/solo/tasks"
    with TestClient(app) as client:
        assert (
            client.post(
                path, json={"repo_id": 1, "title": "Task", "body": ""}
            ).status_code
            == 404
        )
        assert client.get(f"{path}/1/1").status_code == 404


def test_foreign_workspace_and_foreign_repo_are_404(api, solo, db, tmp_path):
    client, path, payload = api
    services, project, repo_id, *_ = solo
    assert client.post(path, json=payload).json()["number"] == 1
    _, workspace = services.identity.upsert_tenant(github_user_id=123, login="foreign")
    store = WorkspaceStore(db, workspace.id)
    store.link_org(project.account_id, "admin")
    other = store.create_project(
        name="Foreign",
        slug="foreign",
        account_id=project.account_id,
        board_number=2,
        board_node_id="foreign-board",
        control_repo_id=project.control_repo_id,
        repo_ids=[project.control_repo_id],
        config={},
    )
    foreign_repo = register(
        services, workspace, other.id, "foreign", str(tmp_path), "main"
    )
    foreign_task = issues.create_issue(
        services.github, "", "local/foreign", title="Foreign task", body="", labels=[]
    )
    assert foreign_task["number"] == 1
    for target, repo in [
        (path.replace(project.workspace_id, workspace.id), repo_id),
        (path.replace(project.id, other.id), repo_id),
        (path, foreign_repo),
    ]:
        assert client.post(target, json={**payload, "repo_id": repo}).status_code == 404
        assert client.get(f"{target}/{repo}/1").status_code == 404


def test_mutation_needs_csrf_and_origin(api):
    client, path, payload = api
    for header in ("X-CSRF-Token", "Origin"):
        trusted = client.headers.pop(header)
        assert client.post(path, json=payload).status_code == 403
        assert (
            client.post(path, json=payload, headers={header: "invalid"}).status_code
            == 403
        )
        client.headers[header] = trusted
    assert client.post(path, json=payload).json()["number"] == 1
    client.cookies.clear()
    assert client.get(f"{path}/{payload['repo_id']}/1").status_code == 401


def test_title_and_body_limits(api):
    client, path, payload = api
    secret = "ghp_" + "a" * 24
    for fields in (
        {"title": secret + "a" * 256},
        {"body": secret + "é" * 32_768},
        {"body": "\0"},
    ):
        response = client.post(path, json={**payload, **fields})
        assert response.status_code == 422
        assert secret not in response.text
    rejected = client.get(f"{path}/{secret}/1")
    assert rejected.status_code == 422
    assert secret not in rejected.text
    at_limit = client.post(
        path, json={**payload, "title": "é" * 256, "body": "é" * 32_768}
    )
    assert at_limit.status_code == 201
    assert at_limit.json()["number"] == 1
