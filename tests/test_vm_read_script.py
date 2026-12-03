"""deploy/vm-read.sh retries read-only VM commands without live SSH (#72)."""

import os
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "deploy" / "vm-read.sh"
CI = ROOT / ".github" / "workflows" / "ci.yml"


def _lines(path):
    return path.read_text().splitlines() if path.exists() else []


@pytest.fixture
def vm_read(tmp_path):
    binaries = tmp_path / "bin"
    binaries.mkdir()
    calls = tmp_path / "calls"
    sleeps = tmp_path / "sleeps"
    # A fake transport that fails its first $FAILURES calls the way OS Login did.
    vm_ssh = binaries / "vm-ssh.sh"
    vm_ssh.write_text(
        """#!/bin/bash
printf '%s\\n' "$*" >> "$CALLS"
n=$(wc -l < "$CALLS" | tr -d " ")
if [ "$n" -le "${FAILURES:-0}" ]; then
  echo "partial $n"
  echo "Permission denied (publickey)." >&2
  exit "${STATUS:-1}"
fi
echo "autop/atc:sha healthy"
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
                **env,
            ),
            text=True,
            capture_output=True,
        )
        return result, _lines(calls), _lines(sleeps)

    return run


def test_a_first_attempt_success_runs_once(vm_read):
    result, calls, sleeps = vm_read("sudo cat /srv/atc/deployed-sha")
    assert result.returncode == 0, result.stderr
    assert result.stdout == "autop/atc:sha healthy\n"
    assert calls == ["sudo cat /srv/atc/deployed-sha"]
    assert sleeps == []


def test_a_refused_key_is_retried_with_backoff_and_only_success_printed(vm_read):
    result, calls, sleeps = vm_read("true", FAILURES="2")
    assert result.returncode == 0, result.stderr
    assert result.stdout == "autop/atc:sha healthy\n"
    assert len(calls) == 3
    assert sleeps == ["10", "20"]
    assert "attempt 1 failed (exit 1)" in result.stderr
    assert "partial" not in result.stdout + result.stderr


def test_it_gives_up_after_the_attempt_budget_with_the_last_status(vm_read):
    result, calls, sleeps = vm_read(
        "true", FAILURES="9", STATUS="255", ATC_VM_READ_ATTEMPTS="3"
    )
    assert result.returncode == 255
    assert result.stdout == ""
    assert len(calls) == 3
    assert sleeps == ["10", "20"]
    assert "failed after 3 attempts (exit 255)" in result.stderr
    # Only the last failed attempt's output, kept on stderr for diagnosis.
    assert "partial 3" in result.stderr
    assert "partial 1" not in result.stderr


def test_a_failing_remote_command_is_retried_too(vm_read):
    """The retry wrapper treats every nonzero transport result alike."""
    result, calls, _ = vm_read("true", FAILURES="1", ATC_VM_READ_DELAY="2")
    assert result.returncode == 0, result.stderr
    assert len(calls) == 2


def test_a_leading_zero_budget_is_read_as_decimal(vm_read):
    """08 and 09 are not octal numbers; Bash arithmetic must not abort on them."""
    result, calls, sleeps = vm_read(
        "true", FAILURES="2", ATC_VM_READ_ATTEMPTS="03", ATC_VM_READ_DELAY="08"
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout == "autop/atc:sha healthy\n"
    assert len(calls) == 3
    assert sleeps == ["8", "16"]


def test_it_requires_exactly_one_command(vm_read):
    result, calls, _ = vm_read()
    assert result.returncode == 2
    assert calls == []


@pytest.mark.parametrize(
    "env",
    [{"ATC_VM_READ_ATTEMPTS": "four"}, {"ATC_VM_READ_DELAY": "1.5"}],
)
def test_it_rejects_a_non_numeric_budget(vm_read, env):
    result, calls, _ = vm_read("true", **env)
    assert result.returncode == 2
    assert calls == []


def test_ci_uses_the_scoped_vm_retry_wrappers():
    steps = CI.read_text().split("      - name: ")
    by_name = {s.splitlines()[0]: s for s in steps}
    for name in ("Read the release journal", "Verify the running release"):
        assert "bash deploy/vm-read.sh " in by_name[name]
        assert "gcloud compute ssh" not in by_name[name]
    assert "set -o pipefail" in by_name["Verify the running release"]
    release = by_name["Release on the VM"]
    assert "bash deploy/vm-release.sh" in release
    assert "gcloud compute ssh" not in release
    assert "bash deploy/vm-read.sh" not in release
