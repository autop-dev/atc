from __future__ import annotations

import os
import subprocess

import pytest

from atc.db import Rejected
from atc.flows import pr_jobs, pr_linkage, review
from atc.github import issues, pulls, reads
from atc.github.client import GitHubError
from atc.solo import pulls as solo_pulls
from atc.solo.repos import register
from atc.store import WorkspaceStore
from tests.test_solo_repos import _solo

REPO = "local/product"


def _git(repo, *args) -> str:
    completed = subprocess.run(
        ["git", *args],
        cwd=repo,
        env={**os.environ, "GIT_CONFIG_NOSYSTEM": "1"},
        check=True,
        capture_output=True,
        text=True,
    )
    return completed.stdout.strip()


@pytest.fixture
def solo(clean_env, db, tmp_path):
    directory = tmp_path / "product"
    directory.mkdir()
    _git(directory, "init", "-q", "-b", "main")
    _git(directory, "config", "user.name", "Solo Author")
    _git(directory, "config", "user.email", "solo@example.test")
    (directory / "modified.txt").write_text("before\n", encoding="utf-8")
    (directory / "deleted.txt").write_text("one\ntwo\n", encoding="utf-8")
    (directory / "old-name.txt").write_text(
        "".join(f"rename line {n}\n" for n in range(10)), encoding="utf-8"
    )
    _git(directory, "add", ".")
    _git(directory, "commit", "-q", "-m", "base")
    base_sha = _git(directory, "rev-parse", "HEAD")

    _git(directory, "checkout", "-q", "-b", "work")
    (directory / "modified.txt").write_text("after\n", encoding="utf-8")
    (directory / "deleted.txt").unlink()
    _git(directory, "mv", "old-name.txt", "new-name.txt")
    (directory / "added.txt").write_text("alpha\nbeta\ngamma\n", encoding="utf-8")
    _git(directory, "add", "-A")
    _git(directory, "commit", "-q", "-m", "change")
    head_sha = _git(directory, "rev-parse", "HEAD")

    services, workspace, project = _solo(clean_env, db)
    repo_id = register(
        services,
        workspace,
        project.id,
        "product",
        str(directory / ".git"),
        "main",
    )
    store = WorkspaceStore(db, workspace.id)
    project = store.update_project(
        project.id,
        config={
            "agents": {"flows": {"pre_review": {"runtime": "codex", "model": "sol"}}}
        },
    )
    token = services.apps["atc"].installation_token(-1).token
    yield services, project, repo_id, token, base_sha, head_sha
    services.releases.close()


def _create(solo, **overrides):
    services, _project, _repo_id, token, _base, _head = solo
    fields = {
        "title": "Change",
        "body": "Body",
        "head": "work",
        "base": "main",
        "draft": True,
    }
    fields.update(overrides)
    return pulls.create_pull(services.github, token, REPO, **fields)


def test_create_draft_then_read_has_the_fields_callers_read(solo):
    services, _project, repo_id, token, _base, head_sha = solo
    created = _create(solo)

    expected = {
        "number": 1,
        "state": "open",
        "draft": True,
        "title": "Change",
        "body": "Body",
        "labels": [],
        "user": {"login": "autop-atc[bot]"},
        "node_id": f"solo-pull-{repo_id}-1",
        "merged": False,
        "head": {"ref": "work", "sha": head_sha, "repo": {"full_name": REPO}},
        "base": {
            "ref": "main",
            "repo": {"full_name": REPO, "default_branch": "main"},
        },
    }
    assert created == expected
    assert pulls.pull(services.github, token, REPO, 1) == expected

    pulls.set_base(services.github, token, REPO, 1, "release")
    assert pulls.pull(services.github, token, REPO, 1)["base"]["ref"] == "release"


def test_create_refuses_a_missing_branch(solo):
    with pytest.raises(GitHubError) as missing:
        _create(solo, head="missing")
    assert missing.value.status == 422


def test_changed_files_from_merge_base(solo):
    services, _project, _repo_id, token, _base, _head = solo
    created = _create(solo)

    assert pulls.changed_files(services.github, token, REPO, created["number"]) == [
        "added.txt",
        "deleted.txt",
        "modified.txt",
        "new-name.txt",
    ]
    records = {
        item["filename"]: item
        for item in solo_pulls._change_records(services.github, REPO, created["number"])
    }
    assert records == {
        "added.txt": {
            "filename": "added.txt",
            "status": "added",
            "additions": 3,
            "deletions": 0,
            "changes": 3,
        },
        "deleted.txt": {
            "filename": "deleted.txt",
            "status": "removed",
            "additions": 0,
            "deletions": 2,
            "changes": 2,
        },
        "modified.txt": {
            "filename": "modified.txt",
            "status": "modified",
            "additions": 1,
            "deletions": 1,
            "changes": 2,
        },
        "new-name.txt": {
            "filename": "new-name.txt",
            "previous_filename": "old-name.txt",
            "status": "renamed",
            "additions": 0,
            "deletions": 0,
            "changes": 0,
        },
    }


def test_changed_files_over_compare_cap_are_complete(solo):
    services, _project, _repo_id, token, _base, _head = solo
    git_dir = solo_pulls.gitops._directory(services.github, REPO)
    worktree = os.path.dirname(git_dir)
    for number in range(301):
        with open(
            os.path.join(worktree, f"bulk-{number:03}.txt"),
            "w",
            encoding="utf-8",
        ) as file:
            file.write(f"{number}\n")
    _git(worktree, "add", ".")
    _git(worktree, "commit", "-q", "-m", "bulk change")
    created = _create(solo)

    files = pulls.changed_files(services.github, token, REPO, created["number"])

    assert files is not None
    assert len(files) == 305
    assert "bulk-000.txt" in files and "bulk-300.txt" in files
    comparison = pulls.compare(services.github, token, REPO, "main", "work")
    assert len(comparison["files"]) == 300


def test_lookup_by_head_branch(solo):
    services, _project, _repo_id, token, _base, _head = solo
    created = _create(solo)

    assert pulls.open_by_head(services.github, token, REPO, "work") == created
    assert reads.pr_for_branch(services.github, token, REPO, "work") == 1
    assert pulls.open_by_head(services.github, token, REPO, "missing") is None
    assert reads.pr_for_branch(services.github, token, REPO, "missing") is None


def test_native_link_is_idempotent(solo):
    services, _project, _repo_id, token, _base, _head = solo
    task = issues.create_issue(
        services.github, token, REPO, title="Task", body="", labels=[]
    )
    change = _create(solo)

    pulls.add_native_link(services.github, token, task["node_id"], change["node_id"])
    pulls.add_native_link(services.github, token, task["node_id"], change["node_id"])

    assert pulls.native_links(services.github, token, REPO, task["number"]) == (
        task["node_id"],
        [{"repo": REPO, "number": 2, "state": "OPEN", "draft": True}],
        True,
    )

    pulls.mark_ready(services.github, token, change["node_id"])
    pr_linkage.require(
        services.github,
        token,
        REPO,
        task["number"],
        change["number"],
        ready=True,
    )


def test_mark_ready_by_node_id(solo):
    services, _project, _repo_id, token, _base, _head = solo
    created = _create(solo)

    pulls.mark_ready(services.github, token, created["node_id"])

    assert pulls.pull(services.github, token, REPO, 1)["draft"] is False


def test_status_latest_per_context(solo, db):
    services, _project, repo_id, token, _base, head = solo
    issues.set_status(
        services.github,
        token,
        REPO,
        head,
        context="Autop / review",
        state="pending",
        description="first",
    )
    issues.set_status(
        services.github,
        token,
        REPO,
        head,
        context="Autop / review",
        state="success",
        description="latest",
    )
    issues.set_status(
        services.github,
        token,
        REPO,
        head,
        context="ci/test",
        state="failure",
        description="failed",
    )

    assert (
        issues.status_state(
            services.github, token, REPO, head, context="Autop / review"
        )
        == "success"
    )
    assert (
        issues.status_state(services.github, token, REPO, head, context="absent") == ""
    )
    with db.transaction() as conn:
        rows = conn.execute(
            "SELECT context, state, description FROM forge_statuses "
            "WHERE repo_id = %s AND sha = %s ORDER BY context",
            (repo_id, head),
        ).fetchall()
    assert rows == [
        {"context": "Autop / review", "state": "success", "description": "latest"},
        {"context": "ci/test", "state": "failure", "description": "failed"},
    ]


@pytest.mark.parametrize(
    ("description", "secret"),
    [
        ("x" * 129 + " ghp_" + "A" * 36, "ghp_"),
        ("x" * 120 + " https://user:supersecretpassword@host", "supersecretpassword"),
    ],
)
def test_status_redacts_credentials_crossing_description_limit(
    solo, db, description, secret
):
    services, _project, repo_id, token, _base, head = solo
    issues.set_status(
        services.github,
        token,
        REPO,
        head,
        context="boundary",
        state="failure",
        description=description,
    )

    with db.transaction() as conn:
        stored = conn.execute(
            "SELECT description FROM forge_statuses "
            "WHERE repo_id = %s AND sha = %s AND context = 'boundary'",
            (repo_id, head),
        ).fetchone()["description"]
    assert secret not in stored
    assert "[redacted]" in stored
    assert len(stored) <= issues.STATUS_DESCRIPTION_MAX


def test_default_branch_head_is_refused_for_coder_job(solo):
    services, project, repo_id, _token, _base, _head = solo
    created = _create(solo, head="main", base="work", draft=False)

    with pytest.raises(Rejected, match="the PR head is the default branch main"):
        pr_jobs.build_conflict_fix_job(services, project, repo_id, created["number"])


def test_pre_review_builder_accepts_a_local_draft(solo):
    services, project, repo_id, token, _base, head = solo
    created = _create(solo)
    pulls.add_labels(services.github, token, REPO, created["number"], ["autop"])

    job = review.build_pre_review_job(services, project, repo_id, created["number"])

    assert job.kind == "pre_review"
    assert job.packet["pr"] == {
        "number": 1,
        "head_sha": head,
        "branch": "work",
        "base": "main",
    }
    assert job.packet["files"] == [
        "added.txt",
        "deleted.txt",
        "modified.txt",
        "new-name.txt",
    ]
