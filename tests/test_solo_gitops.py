from __future__ import annotations

import contextlib
import os
import subprocess

import pytest

from atc.github import pulls, queries, reads, refs
from atc.github.client import GitHubError
from atc.solo.client import LocalForge

REPO = "local/product"


class _Result:
    def __init__(self, row):
        self.row = row

    def fetchone(self):
        return self.row


class _Database:
    def __init__(self, git_dir):
        self.git_dir = git_dir

    @contextlib.contextmanager
    def transaction(self):
        yield self

    def execute(self, _statement, params):
        return _Result({"git_dir": self.git_dir} if params == (REPO,) else None)


def _git(repo, *args, env=None) -> str:
    completed = subprocess.run(
        ["git", *args],
        cwd=repo,
        env={**os.environ, **(env or {})},
        check=True,
        capture_output=True,
        text=True,
    )
    return completed.stdout.strip()


@pytest.fixture
def local_repo(tmp_path):
    repo = tmp_path / "product"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.name", "Solo Author")
    _git(repo, "config", "user.email", "solo@example.test")
    (repo / "README.md").write_text("root\n", encoding="utf-8")
    _git(repo, "add", "README.md")
    dates = {
        "GIT_AUTHOR_DATE": "2025-01-02T03:04:05Z",
        "GIT_COMMITTER_DATE": "2025-01-02T03:04:06Z",
    }
    _git(repo, "commit", "-q", "-m", "root commit", env=dates)
    root = _git(repo, "rev-parse", "HEAD")

    _git(repo, "checkout", "-q", "-b", "ahead")
    (repo / "ahead.txt").write_text("one\ntwo\n", encoding="utf-8")
    _git(repo, "add", "ahead.txt")
    _git(repo, "commit", "-q", "-m", "ahead commit", env=dates)
    ahead = _git(repo, "rev-parse", "HEAD")

    _git(repo, "checkout", "-q", "-b", "diverged", root)
    (repo / "other.txt").write_text("other\n", encoding="utf-8")
    _git(repo, "add", "other.txt")
    _git(repo, "commit", "-q", "-m", "diverged commit", env=dates)
    diverged = _git(repo, "rev-parse", "HEAD")
    return LocalForge(_Database(str(repo / ".git"))), root, ahead, diverged


def test_file_text_bytes_and_over_cap(local_repo):
    forge, root, _ahead, _diverged = local_repo

    assert queries.repo_file(None, forge, 1, REPO, "README.md", root) == "root\n"
    assert queries.repo_bytes(None, forge, 1, REPO, "README.md", root, 3) == b"root"
    assert queries.repo_file(None, forge, 1, REPO, "missing", root) is None


def test_branch_head_and_missing_branch(local_repo):
    forge, _root, ahead, _diverged = local_repo

    assert refs.branch_sha(forge, "token", REPO, "ahead") == ahead
    assert refs.branch_status(forge, "token", REPO, "ahead").status_code == 200
    assert reads.branch_head(forge, "token", REPO, "ahead") == ahead
    assert (
        refs.branch_sha(client=forge, token="token", repo=REPO, branch="ahead") == ahead
    )
    assert refs.branch_sha(forge, "token", REPO, "missing") is None
    assert reads.branch_head(forge, "token", REPO, "missing") == ""
    with pytest.raises(GitHubError) as missing:
        refs.branch_status(forge, "token", REPO, "missing")
    assert missing.value.status == 404


def test_compare_merge_base_counts_status_and_files(local_repo):
    forge, root, ahead, diverged = local_repo

    forward = pulls.compare(forge, "token", REPO, root, ahead)
    assert forward["merge_base_commit"] == {"sha": root}
    assert (forward["ahead_by"], forward["behind_by"], forward["status"]) == (
        1,
        0,
        "ahead",
    )
    assert forward["commits"] == [{"sha": ahead}]
    assert forward["files"] == [
        {
            "filename": "ahead.txt",
            "status": "added",
            "additions": 2,
            "deletions": 0,
            "changes": 2,
        }
    ]

    assert pulls.compare(forge, "token", REPO, ahead, root)["status"] == "behind"
    split = pulls.compare(forge, "token", REPO, ahead, diverged)
    assert (split["ahead_by"], split["behind_by"], split["status"]) == (
        1,
        1,
        "diverged",
    )
    same = pulls.compare(forge, "token", REPO, root, root)
    assert (
        same["ahead_by"],
        same["behind_by"],
        same["status"],
        same["files"],
    ) == (0, 0, "identical", [])


def test_commit_fields(local_repo):
    forge, root, ahead, _diverged = local_repo

    result = pulls.commit(forge, "token", REPO, ahead)
    assert result == {
        "sha": ahead,
        "parents": [{"sha": root}],
        "commit": {
            "message": "ahead commit",
            "author": {"date": "2025-01-02T03:04:05Z"},
            "committer": {"date": "2025-01-02T03:04:06Z"},
        },
    }
