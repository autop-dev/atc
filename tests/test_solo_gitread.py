from __future__ import annotations

import subprocess

import pytest

from atc.github.client import GitHubRefused, GitHubUnavailable
from atc.solo import gitread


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
        "GIT_TERMINAL_PROMPT": "0",
    }
    assert seen["kwargs"]["timeout"] == 20
