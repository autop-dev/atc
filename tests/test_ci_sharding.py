"""CI's shard split (spec 043): `sharding.assign` partitions the suite, the
conftest hook is inert without its two variables, and ci.yml's matrix agrees
with its shard count."""

from __future__ import annotations

import os
import pathlib
import random
import re
import subprocess
import sys

import pytest

from tests import conftest, harness, sharding
from tests.fakegithub import PRIVATE_KEYS, SIGNING_KEYS

ROOT = pathlib.Path(__file__).resolve().parent.parent
CI = ROOT / ".github" / "workflows" / "ci.yml"


def _real_counts() -> dict[str, int]:
    """Each test module's `def test_` count: the shape of the real collection."""
    return {
        str(path): max(
            1,
            len(
                re.findall(r"^\s*(?:async )?def test_", path.read_text(), re.MULTILINE)
            ),
        )
        for path in sorted((ROOT / "tests").glob("test_*.py"))
    }


SYNTHETIC = {
    "a.py": 89,
    "b.py": 1,
    "c.py": 40,
    "d.py": 40,
    "e.py": 7,
    "f.py": 7,
    "g.py": 3,
}


def _nodeids(counts: dict[str, int]) -> list[str]:
    return [f"{path}::test_{i}" for path, n in counts.items() for i in range(n)]


@pytest.mark.parametrize(
    "counts", [_real_counts(), SYNTHETIC], ids=["real", "synthetic"]
)
@pytest.mark.parametrize("shards", [1, 2, 3, 7])
def test_assign_partitions_every_test_once_and_balances(counts, shards):
    nodeids = _nodeids(counts)
    mapping = sharding.assign(nodeids, shards)
    assert set(mapping) == set(nodeids)
    assert all(shard in range(shards) for shard in mapping.values())
    loads = [list(mapping.values()).count(i) for i in range(shards)]
    assert sum(loads) == len(nodeids)
    assert max(loads) - min(loads) <= 1


@pytest.mark.parametrize(
    "counts", [_real_counts(), SYNTHETIC], ids=["real", "synthetic"]
)
def test_assign_deals_each_file_across_every_shard(counts):
    """Per-test cost differs between files by up to sixfold in CI, so a heavy
    file must not land whole in one shard (S043-5): a file's share of any
    shard is within one test of a third."""
    mapping = sharding.assign(_nodeids(counts), 3)
    for path, n in counts.items():
        per_shard = [
            sum(1 for k, v in mapping.items() if v == i and k.startswith(f"{path}::"))
            for i in range(3)
        ]
        assert sum(per_shard) == n
        assert max(per_shard) - min(per_shard) <= 1, path


@pytest.mark.parametrize(
    "counts", [_real_counts(), SYNTHETIC], ids=["real", "synthetic"]
)
def test_assign_ignores_input_order(counts):
    nodeids = _nodeids(counts)
    expected = sharding.assign(nodeids, 3)
    for seed in range(5):
        random.Random(seed).shuffle(nodeids)
        assert sharding.assign(nodeids, 3) == expected


def test_assign_deals_sorted_node_ids_round_robin():
    assert sharding.assign(["b::t", "a::t2", "a::t1", "c::t"], 2) == {
        "a::t1": 0,
        "a::t2": 1,
        "b::t": 0,
        "c::t": 1,
    }


@pytest.mark.parametrize("shards", [0, -1])
def test_assign_rejects_a_shard_count_below_one(shards):
    with pytest.raises(ValueError, match=str(shards)):
        sharding.assign(["a.py::t"], shards)


def test_shard_selection_is_off_without_either_variable():
    assert conftest._shard_selection({}) is None
    assert conftest._shard_selection(
        {"PYTEST_ATC_SHARD": "2", "PYTEST_ATC_SHARD_COUNT": "3"}
    ) == (2, 3)


def test_only_a_shard_signs_with_loaded_keys():
    """S043-7 is CI's: a local run keeps the plane signing from PEM text, so
    its wall clock is unchanged (SC-005)."""
    assert harness.plane_keys(None) is PRIVATE_KEYS
    assert harness.plane_keys((0, 3)) is SIGNING_KEYS


@pytest.mark.parametrize(
    "environ",
    [
        {"PYTEST_ATC_SHARD": "0"},
        {"PYTEST_ATC_SHARD_COUNT": "3"},
        {"PYTEST_ATC_SHARD": "x", "PYTEST_ATC_SHARD_COUNT": "3"},
        {"PYTEST_ATC_SHARD": "3", "PYTEST_ATC_SHARD_COUNT": "3"},
        {"PYTEST_ATC_SHARD": "-1", "PYTEST_ATC_SHARD_COUNT": "3"},
        {"PYTEST_ATC_SHARD": "0", "PYTEST_ATC_SHARD_COUNT": "0"},
    ],
)
def test_shard_selection_rejects_a_bad_pair(environ):
    with pytest.raises(pytest.UsageError, match="PYTEST_ATC_SHARD"):
        conftest._shard_selection(environ)


# Three small, real modules: collected in a subprocess through the real
# conftest, so the hook, the environment read and the deselect report are
# exercised as CI runs them (serially; xdist workers run the same hook).
_MODULES = [
    "tests/test_lint_config.py",
    "tests/test_coverage_gate.py",
    "tests/test_ci_sharding.py",
]


def _collect(**shard_env: str) -> subprocess.CompletedProcess[str]:
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith(("PYTEST_ATC_SHARD", "PYTEST_XDIST", "COV_CORE_"))
    }
    env.update(shard_env)
    return subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-n",
            "0",
            "-p",
            "no:cacheprovider",
            "--co",
            "-q",
            *_MODULES,
        ],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )


def _selected(out: str) -> list[str]:
    return [ln for ln in out.splitlines() if "::" in ln]


def test_hook_is_inert_without_the_variables():
    run = _collect()
    assert run.returncode == 0, run.stdout + run.stderr
    assert "deselected" not in run.stdout
    assert {ln.split("::")[0] for ln in _selected(run.stdout)} == set(_MODULES)


def test_hook_deselects_the_complement_and_shards_partition_the_run():
    full = _selected(_collect().stdout)
    picked: list[str] = []
    for index in range(3):
        run = _collect(PYTEST_ATC_SHARD=str(index), PYTEST_ATC_SHARD_COUNT="3")
        assert run.returncode == 0, run.stdout + run.stderr
        kept = _selected(run.stdout)
        assert len(kept) in (len(full) // 3, -(-len(full) // 3))
        assert (
            f"{len(kept)}/{len(full)} tests collected ({len(full) - len(kept)} deselected)"
            in run.stdout
        )
        picked += kept
    assert sorted(picked) == sorted(full)


def test_one_variable_alone_is_a_usage_error():
    run = _collect(PYTEST_ATC_SHARD="0")
    assert run.returncode == pytest.ExitCode.USAGE_ERROR
    assert "PYTEST_ATC_SHARD and PYTEST_ATC_SHARD_COUNT" in run.stdout + run.stderr


def test_ci_matrix_lists_every_shard_of_the_count():
    ci = CI.read_text()
    (count,) = re.findall(r'^\s*PYTEST_SHARDS: "(\d+)"$', ci, re.MULTILINE)
    (matrix,) = re.findall(r"^\s*shard: \[([0-9, ]*)\]$", ci, re.MULTILINE)
    assert [int(s) for s in matrix.split(",")] == list(range(int(count)))
    assert "PYTEST_ATC_SHARD: ${{ matrix.shard }}" in ci
    assert "PYTEST_ATC_SHARD_COUNT: ${{ env.PYTEST_SHARDS }}" in ci


def _jobs() -> dict[str, str]:
    body = CI.read_text().split("\njobs:\n", 1)[1]
    parts = re.split(r"^  ([A-Za-z0-9_-]+):\n", body, flags=re.MULTILINE)
    return dict(zip(parts[1::2], parts[2::2], strict=True))


def test_a_failing_shard_blocks_the_gate():
    """Scenario 3: `coverage` needs `tests` and does not override Actions'
    default `success()` condition, so one red shard fails the PR's gate;
    nothing in the chain swallows a failure. (Since C80 the deploy runs on the
    merge to main, after the PR passed this gate, not after this run.)"""
    jobs = _jobs()
    tests, coverage = jobs["tests"], jobs["coverage"]
    assert re.search(r"^    needs: tests$", coverage, re.MULTILINE)
    assert re.findall(r"^    if: (.*)$", coverage, re.MULTILINE) == [
        "github.event_name != 'push'"
    ]
    for job in (tests, coverage):
        assert not re.search(r"always\(\)|failure\(\)|continue-on-error", job)
    # The shard's pytest step itself: no `|| true`, no `if:` of its own.
    (step,) = re.findall(r"- name: Run shard .*\n((?:        .*\n)+)", tests)
    assert "if:" not in step
    assert re.search(
        r"^        run: pytest -v --cov --cov-branch --cov-report=$", step, re.MULTILINE
    )
    # The gate step runs only on success; only the report upload survives a
    # failed gate, and it never turns the job green.
    (gate,) = re.findall(r"- name: Coverage gate .*\n((?:        .*\n)+)", coverage)
    assert "if:" not in gate


def test_a_shard_with_a_failing_test_exits_nonzero_and_names_it(tmp_path):
    """Scenario 3, behaviourally: a shard runs its files through the real hook,
    and a failure in one of them fails that shard's pytest with the test named,
    while the other shard passes."""
    (tmp_path / "conftest.py").write_text(
        "from tests.conftest import pytest_collection_modifyitems  # noqa: F401\n"
    )
    (tmp_path / "test_a.py").write_text("def test_this_passes():\n    pass\n")
    (tmp_path / "test_b.py").write_text("def test_this_fails():\n    assert False\n")
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith(("PYTEST_", "COV_CORE_"))
    }
    env["PYTHONPATH"] = str(ROOT)
    runs = {}
    for index in range(2):
        runs[index] = subprocess.run(
            [sys.executable, "-m", "pytest", "-n", "0", "-p", "no:cacheprovider"],
            cwd=tmp_path,
            env={**env, "PYTEST_ATC_SHARD": str(index), "PYTEST_ATC_SHARD_COUNT": "2"},
            capture_output=True,
            text=True,
            timeout=120,
        )
    passing, failing = (
        (runs[0], runs[1]) if runs[0].returncode == 0 else (runs[1], runs[0])
    )
    assert passing.returncode == pytest.ExitCode.OK, passing.stdout + passing.stderr
    assert "1 passed" in passing.stdout
    assert failing.returncode == pytest.ExitCode.TESTS_FAILED, failing.stdout
    assert "FAILED test_b.py::test_this_fails" in failing.stdout


SHARD_CHECK = ROOT / "scripts" / "ci_coverage_shards.sh"


def _check_shards(directory: pathlib.Path, *present: int):
    if present:
        directory.mkdir()
    for index in present:
        (directory / f".coverage.shard-{index}").write_bytes(b"")
    return subprocess.run(
        ["bash", str(SHARD_CHECK), str(directory), "3"],
        capture_output=True,
        text=True,
        timeout=30,
    )


def test_the_shard_check_passes_with_every_shard(tmp_path):
    run = _check_shards(tmp_path / "coverage-data", 0, 1, 2)
    assert run.returncode == 0, run.stdout + run.stderr
    assert "all 3 shards" in run.stdout


def test_the_shard_check_names_every_shard_when_none_reported(tmp_path):
    """Scenario 4: no artifact downloaded means no directory at all."""
    run = _check_shards(tmp_path / "coverage-data")
    assert run.returncode == 1
    assert (
        "::error::coverage data from 0 of 3 shards; missing shard(s): 0 1 2"
        in run.stdout
    ), run.stdout + run.stderr


def test_the_shard_check_names_the_one_missing_shard(tmp_path):
    """Scenario 4: a cancelled shard 1 leaves a partial total, never gated."""
    run = _check_shards(tmp_path / "coverage-data", 0, 2)
    assert run.returncode == 1
    assert (
        "::error::coverage data from 2 of 3 shards; missing shard(s): 1" in run.stdout
    ), run.stdout + run.stderr


def test_the_coverage_job_runs_the_shard_check_before_combining():
    coverage = _jobs()["coverage"]
    check = coverage.index(
        'run: bash scripts/ci_coverage_shards.sh coverage-data "$PYTEST_SHARDS"'
    )
    assert check < coverage.index("coverage combine")
    assert "path: coverage-data\n" in coverage


def _job_if(job: str) -> str:
    """A job's `if:`, a folded `>-` block joined to one line; "" when none."""
    m = re.search(r"^    if: (>-\n(?:      .*\n)+|.*\n)", job, re.MULTILINE)
    if not m:
        return ""
    return " ".join(line.strip() for line in m.group(1).splitlines() if line != ">-")


GATES = ("tests", "coverage", "lint", "deployment-checks")


def test_a_push_to_main_runs_only_the_deploy():
    """C80: the PR into main runs the gates; the merge runs only the release.
    Every gate job excludes `push` outright, and `deploy` has no `needs`, so
    the gates' absence on a push never skips it."""
    jobs = _jobs()
    assert set(jobs) == {*GATES, "deploy"}
    for name in GATES:
        assert "github.event_name != 'push'" in _job_if(jobs[name]), name
    for name in ("tests", "lint", "deployment-checks"):
        # Drafts still run nothing (spend review 2026-10-18).
        assert "github.event.pull_request.draft == false" in _job_if(jobs[name])
    deploy = jobs["deploy"]
    assert not re.search(r"^    needs:", deploy, re.MULTILINE)
    deploy_if = _job_if(deploy)
    assert "github.event_name == 'push'" in deploy_if
    assert "github.ref == 'refs/heads/main'" in deploy_if
    # Job level only: the journal step's own `always()` is deliberate.
    assert not re.search(r"always\(\)|failure\(\)", deploy_if)
    assert "continue-on-error" not in deploy
    # The release itself never reruns the gates.
    assert not re.search(r"\b(pytest|ruff|coverage)\b", deploy)


def test_ci_triggers_and_main_concurrency_are_unchanged():
    """PRs into main (drafts become ready), pushes to main for the release,
    and manual dispatch; an in-flight production release is never cancelled."""
    ci = CI.read_text()
    on = ci.split("\non:\n", 1)[1].split("\nconcurrency:\n", 1)[0]
    assert re.search(r"^  pull_request:\n    branches: \[main\]$", on, re.MULTILINE)
    assert re.search(r"^  push:\n    branches: \[main\]$", on, re.MULTILINE)
    assert re.search(r"^  workflow_dispatch:$", on, re.MULTILINE)
    assert "cancel-in-progress: ${{ github.ref != 'refs/heads/main' }}" in ci
