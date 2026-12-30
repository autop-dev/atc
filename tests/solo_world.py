"""A Solo plane driven through its console and runner APIs with real Git refs."""

import os
import subprocess

from fastapi.testclient import TestClient

from atc import actions
from atc.app import create_app
from atc.auth import sessions
from atc.github import pulls
from atc.settings import Settings
from atc.solo import bootstrap, events, repos
from atc.store import WorkspaceStore
from tests.harness import SignedIn
from tests.runnerworld import _runner

REPO = "local/product"
CONTROL = "local/control"
GIT_IDENTITY = {"name": "Solo Operator", "email": "operator@example.test"}
SPEC = "### User Story 1 - Greet the operator\n\nReturn a greeting for the operator.\n"


def _git(directory, *args):
    result = subprocess.run(
        [
            "git",
            "-c",
            "user.name=Test Author",
            "-c",
            "user.email=author@example.test",
            *args,
        ],
        cwd=directory,
        env={**os.environ, "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull},
        check=True,
        capture_output=True,
        text=True,
    )
    return result.stdout.strip()


class SoloWorld:
    def __init__(self, app, directory, *, reviewer_rounds):
        self.app = app
        self.services = app.state.services
        self.forge = self.services.github
        self.db = self.services.database()
        self.worktree = directory / "worktree"
        self.worktree.mkdir()
        control_git = directory / "control.git"
        self.product_git = directory / "product.git"

        _git(self.worktree, "init", "-q", "-b", "main")
        spec = self.worktree / "specs" / "greeting" / "spec.md"
        spec.parent.mkdir(parents=True)
        spec.write_text(SPEC, encoding="utf-8")
        _git(self.worktree, "add", "specs")
        _git(self.worktree, "commit", "-qm", "Pin greeting specification")
        spec_sha = _git(self.worktree, "rev-parse", "HEAD")
        self.spec_pin = (
            f"Spec: {CONTROL}@{spec_sha}:specs/greeting/spec.md#user-story-1"
        )
        _git(directory, "clone", "-q", "--bare", str(self.worktree), str(control_git))
        _git(
            directory,
            "clone",
            "-q",
            "--bare",
            str(self.worktree),
            str(self.product_git),
        )

        # Bootstrap directly so the test owns the timer schedule. Project creation
        # requires an existing covered control repo before repos.register can attach one.
        bootstrap.ensure(self.services)
        control_id = 1
        with self.db.transaction() as conn:
            conn.execute(
                "INSERT INTO github_repos (id, account_id, full_name, private, default_branch) "
                "VALUES (%s, %s, %s, TRUE, 'main')",
                (control_id, bootstrap.LOCAL_ACCOUNT_ID, CONTROL),
            )
            conn.execute(
                "INSERT INTO installation_repos (installation_id, repo_id) "
                "SELECT installation_id, %s FROM app_installations WHERE account_id = %s",
                (control_id, bootstrap.LOCAL_ACCOUNT_ID),
            )
            conn.execute(
                "INSERT INTO forge_repos (repo_id, git_dir) VALUES (%s, %s)",
                (control_id, str(control_git)),
            )
        store = WorkspaceStore(self.db, bootstrap.WORKSPACE_ID)
        self.project = store.create_project(
            name="Greeting",
            slug="greeting",
            account_id=bootstrap.LOCAL_ACCOUNT_ID,
            board_number=1,
            board_node_id="local-board",
            control_repo_id=control_id,
            repo_ids=[control_id],
            config={
                "git_identity": GIT_IDENTITY,
                "agents": {
                    "flows": {
                        "pre_review": {"runtime": "codex", "model": "sol"},
                        "pr_review": {"runtime": "claude"},
                    }
                },
                "limits": {"reviewer_rounds": reviewer_rounds},
            },
        )
        self.repo_id = repos.register(
            self.services,
            store.workspace(),
            self.project.id,
            "product",
            str(self.product_git),
            "main",
        )

        token = sessions.new_token()
        assert self.services.identity.create_session(
            sessions.token_hash(token), bootstrap.TENANT_ID, 600
        )
        self.console = self.client()
        self.console.cookies.set(
            sessions.session_cookie_name(self.services.settings), token
        )
        me = self.console.get("/api/v1/me")
        assert me.status_code == 200, me.text
        self.who = SignedIn(self.console, me.json())
        self.tasks = self.who.ws(f"/projects/{self.project.id}/solo/tasks")
        _, self.runner = _runner(self, self.who)
        registered = self.runner.register(
            repos_ready=[REPO, CONTROL], runtimes_ready=["claude", "codex"]
        )
        assert registered.status_code == 200, registered.text

    def client(self):
        # Do not enter lifespan. The test drains actual actions and events explicitly.
        return TestClient(
            self.app, base_url=self.services.settings.public_url, follow_redirects=False
        )

    def create_task(self):
        response = self.who.post(
            self.tasks,
            json={
                "repo_id": self.repo_id,
                "title": "Greet the operator",
                "body": self.spec_pin,
            },
        )
        assert response.status_code == 201, response.text
        assert response.json()["repo"] == REPO
        return response.json()["number"]

    def task_state(self, number):
        response = self.who.get(f"{self.tasks}/{self.repo_id}/{number}")
        assert response.status_code == 200, response.text
        return response.json()

    def claim(self, kind):
        response = self.runner.claim()
        assert response.status_code == 200, response.text
        job = response.json()["job"]
        if kind is None:
            assert job is None, job
            with self.db.transaction() as conn:
                queued = conn.execute(
                    "SELECT kind, state, note FROM jobs WHERE workspace_id = %s "
                    "AND project_id = %s AND state = 'queued'",
                    (self.project.workspace_id, self.project.id),
                ).fetchall()
            assert queued == []
        else:
            assert job is not None, kind
            assert job["kind"] == kind, job
            assert job["repo"]["full_name"] == REPO
        return job

    def report(self, job, detail, *, expected="succeeded"):
        response = self.runner.lease(job, "complete", outcome=detail)
        assert response.status_code == 200, response.text
        assert response.json() == {"job_state": expected}

    def settle_plane(self):
        for _ in range(20):
            ran = actions.run_due(self.services)
            delivered = events.drain(self.services)
            assert self.forge.refused == []
            if not (ran or delivered):
                with self.db.transaction() as conn:
                    pending = conn.execute(
                        "SELECT event, action, attempts FROM forge_events "
                        "WHERE repo_id = %s AND delivered_at IS NULL ORDER BY id",
                        (self.repo_id,),
                    ).fetchall()
                    unfinished = conn.execute(
                        "SELECT kind, state, last_error FROM plane_actions "
                        "WHERE workspace_id = %s AND project_id = %s "
                        "AND state IN ('pending', 'failed') ORDER BY id",
                        (self.project.workspace_id, self.project.id),
                    ).fetchall()
                assert pending == []
                assert unfinished == []
                return
        raise AssertionError("Solo plane did not settle")

    def push(self, branch, text):
        (self.worktree / "greeting.txt").write_text(text + "\n", encoding="utf-8")
        _git(self.worktree, "add", "greeting.txt")
        _git(self.worktree, "commit", "-qm", text)
        _git(
            self.worktree,
            "push",
            "-q",
            str(self.product_git),
            f"HEAD:refs/heads/{branch}",
        )
        return _git(self.worktree, "rev-parse", "HEAD")

    def open_draft(self, number, branch):
        return pulls.create_pull(
            self.forge,
            self.services.apps["coder"].token,
            REPO,
            title="Greet the operator",
            body=f"Closes #{number}",
            head=branch,
            base="main",
            draft=True,
        )["number"]

    def pull(self, number):
        return pulls.pull(self.forge, self.services.apps["atc"].token, REPO, number)


def solo_app(clean_env, db):
    settings = Settings.from_env(
        {**clean_env, "ATC_PROFILE": "solo", "ATC_SOLO_USER": "operator"}
    )
    return create_app(settings, db=db)
