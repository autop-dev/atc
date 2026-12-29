"""The test session removes only the outer Autop job's git shims."""

from __future__ import annotations

import json
import os
import pathlib
import subprocess
import sys
import textwrap

from tests.conftest import undone


def test_undone_drops_job_bin_and_git_core_wherever_they_sit():
    job = os.path.join(os.sep, "tmp", "autop-job")
    job_bin = os.path.join(job, "bin")
    git_core = os.path.join(job, "git-core")
    fake_bin = os.path.join(os.sep, "test", "fake-bin")
    system_bin = os.path.join(os.sep, "usr", "bin")
    env = {
        "AUTOP_TOKEN_SOCKET": os.path.join(job, "token.sock"),
        "PATH": os.pathsep.join(
            [job_bin, fake_bin, job, git_core, job_bin, system_bin]
        ),
        "GIT_EXEC_PATH": git_core,
        "KEEP": "yes",
    }

    clean = undone(env)

    assert clean["PATH"] == os.pathsep.join([fake_bin, system_bin])
    assert "GIT_EXEC_PATH" not in clean
    assert clean["KEEP"] == "yes"


def test_undone_matches_the_resolved_path_form(tmp_path):
    real_root = tmp_path / "real"
    real_root.mkdir()
    alias_root = tmp_path / "alias"
    alias_root.symlink_to(real_root, target_is_directory=True)
    keep = tmp_path / "keep"

    alias_job = alias_root / "job"
    real_job = real_root / "job"
    from_alias = undone(
        {
            "AUTOP_TOKEN_SOCKET": str(alias_job / "token.sock"),
            "PATH": os.pathsep.join([os.path.realpath(alias_job / "bin"), str(keep)]),
            "GIT_EXEC_PATH": os.path.realpath(alias_job / "git-core"),
        }
    )
    from_real = undone(
        {
            "AUTOP_TOKEN_SOCKET": str(real_job / "token.sock"),
            "PATH": os.pathsep.join([str(alias_job / "bin"), str(keep)]),
        }
    )

    assert from_alias["PATH"] == str(keep)
    assert "GIT_EXEC_PATH" not in from_alias
    assert from_real["PATH"] == str(keep)


def test_undone_is_a_no_op_without_a_socket():
    env = {
        "PATH": os.pathsep.join(["/job/bin", "/usr/bin"]),
        "GIT_EXEC_PATH": "/job/git-core",
    }

    clean = undone(env)

    assert clean == env
    assert clean is not env


def test_undone_keeps_a_foreign_git_exec_path():
    job = os.path.join(os.sep, "tmp", "autop-job")
    foreign = os.path.join(os.sep, "opt", "git", "libexec")
    clean = undone(
        {
            "AUTOP_TOKEN_SOCKET": os.path.join(job, "token.sock"),
            "PATH": os.path.join(os.sep, "usr", "bin"),
            "GIT_EXEC_PATH": foreign,
        }
    )

    assert clean["GIT_EXEC_PATH"] == foreign


def test_undone_filters_a_job_dir_that_no_longer_exists(tmp_path):
    job = tmp_path / "does-not-exist" / "job"
    env = {
        "AUTOP_TOKEN_SOCKET": str(job / "token.sock"),
        "PATH": os.pathsep.join([str(job / "bin"), "/usr/bin"]),
        "GIT_EXEC_PATH": str(job / "git-core"),
    }
    assert not job.exists()

    clean = undone(env)

    assert clean["PATH"] == "/usr/bin"
    assert "GIT_EXEC_PATH" not in clean
    assert not job.exists()


def test_job_directory_metadata_reaches_an_xdist_worker(tmp_path):
    job = tmp_path / "job"
    job_bin = job / "bin"
    worker = textwrap.dedent(
        """
        import json
        import os

        from tests.conftest import UNDONE_JOB_DIR

        print(json.dumps({"job_dir": UNDONE_JOB_DIR, "path": os.environ["PATH"]}))
        """
    )
    controller = textwrap.dedent(
        f"""
        import os
        import subprocess
        import sys

        import tests.conftest

        result = subprocess.run(
            [sys.executable, "-c", {worker!r}],
            check=True,
            capture_output=True,
            text=True,
            env=os.environ,
        )
        print(result.stdout, end="")
        """
    )
    env = dict(os.environ)
    env.pop("PYTEST_ATC_UNDONE_JOB_DIR", None)
    env["AUTOP_TOKEN_SOCKET"] = str(job / "token.sock")
    env["PATH"] = os.pathsep.join([str(job_bin), env["PATH"]])

    result = subprocess.run(
        [sys.executable, "-c", controller],
        check=True,
        capture_output=True,
        text=True,
        env=env,
    )

    worker_env = json.loads(result.stdout)
    assert worker_env["job_dir"] == str(job)
    assert str(job_bin) not in worker_env["path"].split(os.pathsep)


def test_undone_drops_the_codex_shim_beside_the_job_dir(tmp_path):
    job = tmp_path / "autop-job-a"
    codex = tmp_path / "autop-codex-b" / "bin"
    unrelated = tmp_path / "elsewhere" / "autop-codex-c" / "bin"
    env = {
        "PATH": os.pathsep.join(
            [str(codex), str(job / "bin"), str(unrelated), "/usr/bin"]
        ),
        "AUTOP_TOKEN_SOCKET": str(job / "token.sock"),
    }

    assert undone(env)["PATH"] == os.pathsep.join([str(unrelated), "/usr/bin"])


def _runner_seen_by_a_worker(env):
    """RUNNER_CHECKOUT as an xdist worker sees it: imported twice, scrubbed once."""
    show = "from tests.conftest import RUNNER_CHECKOUT as r; print(r)"
    controller = (
        "import os, subprocess, sys; import tests.conftest; "
        "assert 'AUTOP_READ_REPO_RUNNER' not in os.environ; "
        f"subprocess.run([sys.executable, '-c', {show!r}], check=True)"
    )
    return subprocess.run(
        [sys.executable, "-c", controller],
        check=True,
        capture_output=True,
        text=True,
        env=env,
    ).stdout.strip()


def test_the_jobs_pinned_runner_checkout_reaches_an_xdist_worker(tmp_path):
    env = dict(os.environ)
    env.pop("PYTEST_ATC_RUNNER_CHECKOUT", None)
    sibling = pathlib.Path(__file__).resolve().parents[2] / "runner"

    assert _runner_seen_by_a_worker(env) == str(sibling)

    env["AUTOP_READ_REPO_RUNNER"] = str(tmp_path / "pinned")
    assert _runner_seen_by_a_worker(env) == str(tmp_path / "pinned")
