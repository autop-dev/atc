from __future__ import annotations

import contextlib
import os
import subprocess

import pytest

from atc.github import pulls, queries, reads, refs
from atc.github.client import GitHubError, GitHubUnavailable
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
    (repo / "docs").mkdir()
    (repo / "docs" / "note.txt").write_text("note\n", encoding="utf-8")
    (repo / "readme-link").symlink_to("README.md")
    (tmp_path / "outside").write_text("outside\n", encoding="utf-8")
    (repo / "outside-link").symlink_to("../outside")
    _git(repo, "add", "README.md", "docs", "readme-link", "outside-link")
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
    _git(repo, "branch", "v2", ahead)
    _git(repo, "tag", "v2", root)

    other = tmp_path / "unrelated"
    other.mkdir()
    _git(other, "init", "-q", "-b", "main")
    (other / "unrelated.txt").write_text("unrelated\n", encoding="utf-8")
    _git(other, "add", "unrelated.txt")
    _git(
        other,
        "-c",
        "user.name=Solo Author",
        "-c",
        "user.email=solo@example.test",
        "commit",
        "-q",
        "-m",
        "unrelated commit",
        env=dates,
    )
    unrelated = _git(other, "rev-parse", "HEAD")
    _git(repo, "fetch", "-q", str(other), f"{unrelated}:refs/heads/unrelated")
    return LocalForge(_Database(str(repo / ".git"))), root, ahead, diverged, unrelated


def test_file_text_bytes_and_over_cap(local_repo):
    forge, root, _ahead, _diverged, _unrelated = local_repo

    assert queries.repo_file(None, forge, 1, REPO, "README.md", root) == "root\n"
    assert queries.repo_bytes(None, forge, 1, REPO, "README.md", root, 3) == b"root"
    assert queries.repo_file(None, forge, 1, REPO, "missing", root) is None
    assert queries.repo_file(None, forge, 1, REPO, "requirements.txt", root) is None


def test_file_reads_follow_only_in_tree_symlinks(local_repo):
    forge, root, _ahead, _diverged, _unrelated = local_repo

    assert queries.repo_file(None, forge, 1, REPO, "readme-link", root) == "root\n"
    assert (
        queries.repo_bytes(None, forge, 1, REPO, "readme-link", root, 20) == b"root\n"
    )
    assert queries.repo_file(None, forge, 1, REPO, "outside-link", root) is None
    assert queries.repo_bytes(None, forge, 1, REPO, "outside-link", root, 20) is None
    assert queries.repo_file(None, forge, 1, REPO, "docs", root) is None


def test_branch_head_and_missing_branch(local_repo):
    forge, _root, ahead, _diverged, _unrelated = local_repo

    assert refs.branch_sha(forge, "token", REPO, "ahead") == ahead
    assert refs.branch_status(forge, "token", REPO, "ahead").status_code == 200
    assert reads.branch_head(forge, "token", REPO, "ahead") == ahead
    assert (
        refs.branch_sha(client=forge, token="token", repo=REPO, branch="ahead") == ahead
    )
    assert refs.branch_sha(forge, "token", REPO, "missing") is None
    assert reads.branch_head(forge, "token", REPO, "missing") == ""
    _git(os.path.dirname(forge.db.git_dir), "branch", "missing/nested", ahead)
    assert refs.branch_sha(forge, "token", REPO, "missing") is None
    with pytest.raises(GitHubError) as missing:
        refs.branch_status(forge, "token", REPO, "missing")
    assert missing.value.status == 404


def test_missing_nested_branch_with_branch_parent_is_404(local_repo):
    forge, _root, ahead, _diverged, _unrelated = local_repo
    repo = os.path.dirname(forge.db.git_dir)
    _git(repo, "branch", "feat", ahead)

    assert refs.branch_sha(forge, "token", REPO, "feat/x") is None
    assert reads.branch_head(forge, "token", REPO, "feat/x") == ""
    with pytest.raises(GitHubError) as missing:
        refs.branch_status(forge, "token", REPO, "feat/x")
    assert type(missing.value) is GitHubError
    assert missing.value.status == 404


def test_missing_branch_that_differs_only_in_case_is_404(local_repo):
    forge, _root, _ahead, _diverged, _unrelated = local_repo

    assert refs.branch_sha(forge, "token", REPO, "Main") is None
    assert reads.branch_head(forge, "token", REPO, "Main") == ""
    with pytest.raises(GitHubError) as missing:
        refs.branch_status(forge, "token", REPO, "Main")
    assert type(missing.value) is GitHubError
    assert missing.value.status == 404


def test_existing_branch_with_missing_commit_is_unavailable(tmp_path):
    repo = tmp_path / "broken"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _git(
        repo,
        "-c",
        "user.name=Solo Author",
        "-c",
        "user.email=solo@example.test",
        "commit",
        "--allow-empty",
        "-q",
        "-m",
        "root",
    )
    commit = _git(repo, "rev-parse", "HEAD")
    object_path = repo / ".git" / "objects" / commit[:2] / commit[2:]
    object_path.rename(object_path.with_suffix(".missing"))
    forge = LocalForge(_Database(str(repo / ".git")))

    with pytest.raises(GitHubUnavailable):
        refs.branch_sha(forge, "token", REPO, "main")


def test_broken_branch_ref_is_unavailable(local_repo):
    forge, _root, _ahead, _diverged, _unrelated = local_repo
    ref = os.path.join(forge.db.git_dir, "refs", "heads", "main")
    with open(ref, "w", encoding="ascii") as broken:
        broken.write("broken\n")

    with pytest.raises(GitHubUnavailable):
        refs.branch_sha(forge, "token", REPO, "main")
    with pytest.raises(GitHubUnavailable):
        refs.branch_status(forge, "token", REPO, "main")
    assert reads.branch_head(forge, "token", REPO, "main") is None
    with pytest.raises(GitHubUnavailable):
        queries.repo_file(None, forge, 1, REPO, "README.md", "main")


def test_unreadable_branch_ref_is_unavailable(local_repo):
    forge, root, _ahead, _diverged, _unrelated = local_repo
    repo = os.path.dirname(forge.db.git_dir)
    _git(repo, "branch", "epic/1", root)
    directory = os.path.join(forge.db.git_dir, "refs", "heads", "epic")
    original_mode = os.stat(directory).st_mode
    os.chmod(directory, 0)
    try:
        with pytest.raises(GitHubUnavailable):
            refs.branch_sha(forge, "token", REPO, "epic/1")
    finally:
        os.chmod(directory, original_mode)


def test_full_sha_with_unreadable_commit_is_unavailable(local_repo):
    forge, root, _ahead, _diverged, _unrelated = local_repo
    object_path = os.path.join(forge.db.git_dir, "objects", root[:2], root[2:])
    original_mode = os.stat(object_path).st_mode
    os.chmod(object_path, 0)
    try:
        with pytest.raises(GitHubUnavailable):
            queries.repo_file(None, forge, 1, REPO, "README.md", root)
        with pytest.raises(GitHubUnavailable):
            queries.repo_bytes(None, forge, 1, REPO, "README.md", root, 20)
    finally:
        os.chmod(object_path, original_mode)


def test_compare_merge_base_counts_status_and_files(local_repo):
    forge, root, ahead, diverged, _unrelated = local_repo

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


def test_branch_names_win_over_same_named_tags(local_repo):
    forge, root, ahead, _diverged, _unrelated = local_repo

    result = pulls.compare(forge, "token", REPO, root, "v2")
    assert (result["ahead_by"], result["behind_by"]) == (1, 0)
    assert queries.repo_file(None, forge, 1, REPO, "ahead.txt", "v2") == "one\ntwo\n"
    assert (
        queries.repo_bytes(None, forge, 1, REPO, "ahead.txt", "v2", 20) == b"one\ntwo\n"
    )
    assert refs.branch_sha(forge, "token", REPO, "v2") == ahead


def test_permanent_compare_and_file_misses_are_not_outages(local_repo):
    forge, root, _ahead, _diverged, unrelated = local_repo

    assert queries.repo_file(None, forge, 1, REPO, "README.md", "missing") is None
    assert queries.repo_bytes(None, forge, 1, REPO, "README.md", "missing", 20) is None
    for base, head in (
        ("missing", root),
        ("0" * 40, root),
        (root, unrelated),
    ):
        with pytest.raises(GitHubError) as missing:
            pulls.compare(forge, "token", REPO, base, head)
        assert type(missing.value) is GitHubError
        assert missing.value.status == 404


def test_commit_fields(local_repo):
    forge, root, ahead, _diverged, _unrelated = local_repo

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
