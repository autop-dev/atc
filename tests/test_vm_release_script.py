"""deploy/vm-release.sh retries only a proved pre-session auth refusal."""

import os
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "deploy" / "vm-release.sh"


def _lines(path):
    return path.read_text().splitlines() if path.exists() else []


@pytest.fixture
def vm_release(tmp_path):
    binaries = tmp_path / "bin"
    binaries.mkdir()
    calls = tmp_path / "calls"
    sleeps = tmp_path / "sleeps"
    vm_ssh = binaries / "vm-ssh.sh"
    vm_ssh.write_text(
        """#!/bin/bash
printf '%s\\n' "$*" >> "$CALLS"
n=$(wc -l < "$CALLS" | tr -d " ")
if [ "$n" -le "${AUTH_FAILURES:-0}" ]; then
  if [ -n "${AUTH_STDOUT:-}" ]; then echo "$AUTH_STDOUT"; fi
  if [ -n "${AUTH_PREFIX:-}" ]; then echo "$AUTH_PREFIX" >&2; fi
  if [ -n "${AUTH_LOG_PREFIX:-}" ]; then echo "$AUTH_LOG_PREFIX" >> "$ATC_VM_SSH_LOG_FILE"; fi
  if [ -n "${AUTH_LOG_CRLF:-}" ]; then
    printf 'No more authentication methods to try.\r\n' >> "$ATC_VM_SSH_LOG_FILE"
    printf 'sa_123456@127.0.0.1: Permission denied (publickey).\r\n' >> "$ATC_VM_SSH_LOG_FILE"
  else
    echo "No more authentication methods to try." >> "$ATC_VM_SSH_LOG_FILE"
    echo "sa_123456@127.0.0.1: Permission denied (publickey)." >> "$ATC_VM_SSH_LOG_FILE"
  fi
  echo "sa_123456@127.0.0.1: Permission denied (publickey)." >&2
  exit 255
fi
echo "Authenticated to 127.0.0.1 ([127.0.0.1]:2200) using publickey." >> "$ATC_VM_SSH_LOG_FILE"
if [ -n "${REMOTE_STDOUT:-}" ]; then echo "$REMOTE_STDOUT"; fi
if [ -n "${REMOTE_STDERR:-}" ]; then echo "$REMOTE_STDERR" >&2; fi
exit "${REMOTE_STATUS:-0}"
"""
    )
    (binaries / "sleep").write_text('#!/bin/bash\necho "$1" >> "$SLEEPS"\n')
    for path in binaries.iterdir():
        path.chmod(0o755)

    def run(*args, **env):
        result = subprocess.run(
            ["bash", str(SCRIPT), *args],
            env=dict(
                os.environ,
                PATH=f"{binaries}:{os.environ['PATH']}",
                CALLS=str(calls),
                SLEEPS=str(sleeps),
                ATC_VM_SSH_SCRIPT=str(vm_ssh),
                RUNNER_TEMP=str(tmp_path),
                **env,
            ),
            text=True,
            capture_output=True,
        )
        return result, _lines(calls), _lines(sleeps)

    return run


def test_a_first_attempt_success_runs_once(vm_release):
    result, calls, sleeps = vm_release("sudo systemd-run release", REMOTE_STDOUT="ok")
    assert result.returncode == 0, result.stderr
    assert result.stdout == "ok\n"
    assert calls == ["sudo systemd-run release"]
    assert sleeps == []


def test_exact_auth_refusals_are_retried_with_backoff(vm_release):
    result, calls, sleeps = vm_release(
        "sudo systemd-run release", AUTH_FAILURES="2", REMOTE_STDOUT="started"
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout == "started\n"
    assert len(calls) == 3
    assert sleeps == ["10", "20"]
    assert result.stderr.count("Permission denied (publickey)") == 2
    assert "attempt 1 was refused" in result.stderr


def test_crlf_auth_refusals_are_retried(vm_release):
    result, calls, sleeps = vm_release(
        "sudo systemd-run release",
        AUTH_FAILURES="1",
        AUTH_LOG_CRLF="1",
        REMOTE_STDOUT="started",
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout == "started\n"
    assert len(calls) == 2
    assert sleeps == ["10"]


def test_it_gives_up_after_the_auth_attempt_budget(vm_release):
    result, calls, sleeps = vm_release(
        "release", AUTH_FAILURES="9", ATC_VM_RELEASE_ATTEMPTS="3"
    )
    assert result.returncode == 255
    assert len(calls) == 3
    assert sleeps == ["10", "20"]
    assert "failed after 3 attempts" in result.stderr


@pytest.mark.parametrize(
    "env",
    [
        {"AUTH_FAILURES": "1", "AUTH_STDOUT": "remote started"},
        {
            "AUTH_FAILURES": "1",
            "AUTH_LOG_PREFIX": "Authenticated to 127.0.0.1",
        },
        {
            "REMOTE_STATUS": "255",
            "REMOTE_STDERR": "sa_123456@127.0.0.1: Permission denied (publickey).",
        },
    ],
)
def test_ambiguous_or_remote_failures_are_never_retried(vm_release, env):
    result, calls, sleeps = vm_release("release", **env)
    assert result.returncode == 255
    assert calls == ["release"]
    assert sleeps == []


def test_a_leading_zero_budget_is_decimal(vm_release):
    result, calls, sleeps = vm_release(
        "release",
        AUTH_FAILURES="2",
        ATC_VM_RELEASE_ATTEMPTS="03",
        ATC_VM_RELEASE_DELAY="08",
    )
    assert result.returncode == 0, result.stderr
    assert len(calls) == 3
    assert sleeps == ["8", "16"]


@pytest.mark.parametrize(
    "env",
    [
        {"ATC_VM_RELEASE_ATTEMPTS": "four"},
        {"ATC_VM_RELEASE_DELAY": "1.5"},
        {"ATC_VM_RELEASE_ATTEMPTS": "0"},
    ],
)
def test_it_rejects_an_invalid_budget(vm_release, env):
    result, calls, _ = vm_release("release", **env)
    assert result.returncode == 2
    assert calls == []


def test_it_requires_exactly_one_command(vm_release):
    result, calls, _ = vm_release()
    assert result.returncode == 2
    assert calls == []
