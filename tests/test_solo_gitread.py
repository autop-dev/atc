from __future__ import annotations

import os
import subprocess

import pytest

from atc.github.client import GitHubError, GitHubRefused, GitHubUnavailable
from atc.solo import gitops, gitread


def _git(repo, *args) -> str:
    completed = subprocess.run(
        ["git", *args],
        cwd=repo,
        env={**os.environ, "GIT_TERMINAL_PROMPT": "0"},
        check=True,
        capture_output=True,
        text=True,
    )
    return completed.stdout.strip()


@pytest.mark.parametrize(
    "args",
    [
        ("rev-parse", "-branch"),
        ("rev-parse", "refs/heads/../branch"),
        ("rev-parse", "bad\0ref"),
        ("rev-parse", "bad\nref"),
        ("rev-parse", "bad:ref"),
    ],
)
def test_refuses_dash_dotdot_nul_newline_and_colon(tmp_path, monkeypatch, args):
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: pytest.fail("git ran"))

    with pytest.raises(GitHubRefused):
        gitread.run(str(tmp_path), *args)


def test_refuses_subcommands_outside_the_list(tmp_path, monkeypatch):
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: pytest.fail("git ran"))

    with pytest.raises(GitHubRefused):
        gitread.run(str(tmp_path), "status")


def test_missing_directory_is_unavailable(tmp_path, monkeypatch):
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: pytest.fail("git ran"))

    with pytest.raises(GitHubUnavailable):
        gitread.run(str(tmp_path / "missing"), "rev-parse", "main")


def test_runs_without_user_or_system_config(tmp_path, monkeypatch):
    seen = {}

    def completed(argv, **kwargs):
        seen.update(argv=argv, kwargs=kwargs)
        return subprocess.CompletedProcess(argv, 0, stdout=b"sha\n", stderr=b"")

    monkeypatch.setattr(subprocess, "run", completed)

    assert gitread.run(str(tmp_path), "rev-parse", "main") == b"sha\n"
    assert seen["argv"] == ["git", "--git-dir", str(tmp_path), "rev-parse", "main"]
    assert seen["kwargs"]["shell"] is False
    assert seen["kwargs"]["env"] == {
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_NO_LAZY_FETCH": "1",
        "GIT_TERMINAL_PROMPT": "0",
    }
    assert seen["kwargs"]["cwd"] == str(tmp_path)
    assert seen["kwargs"]["timeout"] == 20


@pytest.mark.parametrize(
    ("args", "stderr", "returncode"),
    [
        (
            ("cat-file", "blob", "deadbeef"),
            b"fatal: path 'README.md' exists on disk, but not in 'main'\n",
            128,
        ),
        (
            ("rev-parse", "refs/heads/missing"),
            b"fatal: ambiguous argument: unknown revision or path\n",
            128,
        ),
        (("merge-base", "a", "b"), b"", 1),
    ],
)
def test_permanent_git_misses_are_not_outages(
    tmp_path, monkeypatch, args, stderr, returncode
):
    def completed(argv, **kwargs):
        return subprocess.CompletedProcess(argv, returncode, stdout=b"", stderr=stderr)

    monkeypatch.setattr(subprocess, "run", completed)

    with pytest.raises(GitHubError) as missing:
        gitread.run(str(tmp_path), *args)
    assert type(missing.value) is GitHubError
    assert missing.value.status == 404


def test_open_error_wins_over_unknown_revision(tmp_path, monkeypatch):
    stderr = (
        b"error: unable to open loose object deadbeef: Permission denied\n"
        b"fatal: ambiguous argument 'deadbeef^{commit}': unknown revision\n"
    )

    def completed(argv, **kwargs):
        return subprocess.CompletedProcess(argv, 128, stdout=b"", stderr=stderr)

    monkeypatch.setattr(subprocess, "run", completed)

    with pytest.raises(GitHubUnavailable):
        gitread.run(str(tmp_path), "rev-parse", "deadbeef^{commit}")


def test_for_each_ref_stderr_is_unavailable(tmp_path, monkeypatch):
    def completed(argv, **kwargs):
        return subprocess.CompletedProcess(
            argv, 0, stdout=b"", stderr=b"warning: ref is unreadable\n"
        )

    monkeypatch.setattr(subprocess, "run", completed)

    with pytest.raises(GitHubUnavailable):
        gitread.run(str(tmp_path), "for-each-ref", "refs/heads/main")


def test_discovered_blob_missing_from_partial_clone_is_unavailable(tmp_path):
    source = tmp_path / "source"
    source.mkdir()
    _git(source, "init", "-q", "-b", "main")
    _git(source, "config", "user.name", "Solo Author")
    _git(source, "config", "user.email", "solo@example.test")
    (source / "README.md").write_text("partial\n", encoding="utf-8")
    _git(source, "add", "README.md")
    _git(source, "commit", "-q", "-m", "partial clone source")
    _git(source, "config", "uploadpack.allowFilter", "true")

    clone = tmp_path / "partial.git"
    _git(
        tmp_path, "clone", "-q", "--bare", "--filter=blob:none", source.as_uri(), clone
    )

    with pytest.raises(GitHubUnavailable):
        gitops._read_blob(str(clone), "main", "README.md")
