"""`scripts/coverage_gate.py`: ratchet and floor decisions on synthetic data.

Each case writes a hand-made `coverage.json` (the shape `coverage json`
produces), a baseline and a floor table to `tmp_path` and runs the gate; nothing
touches CI, the network or a real coverage run (spec 007 S1.2 to S1.4).
"""

from __future__ import annotations

import configparser
import importlib.util
import json
import pathlib
import re
import subprocess
import sys

import pytest

ROOT = pathlib.Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "scripts" / "coverage_gate.py"

_spec = importlib.util.spec_from_file_location("coverage_gate", SCRIPT)
gate = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(gate)

HAZARD_MODULES = [
    "atc/tenancy.py",
    "atc/redact.py",
    "atc/protocol.py",
    "atc/github/webhooks.py",
    "atc/auth/sessions.py",
    "atc/api/deps.py",
]


def _summary(statements: int, covered: int, branches: int = 0, partial: int = 0):
    return {
        "covered_lines": covered,
        "num_statements": statements,
        "percent_covered": 0.0,  # blended lines+branches: the gate must not use it
        "missing_lines": statements - covered,
        "excluded_lines": 0,
        "num_branches": branches,
        "covered_branches": branches - partial,
        "missing_branches": partial,
        "num_partial_branches": partial,
    }


def _coverage(
    total: tuple[int, int], files: dict[str, dict], branch_coverage: bool = True
) -> dict:
    return {
        "meta": {"format": 3, "branch_coverage": branch_coverage},
        "files": {path: {"summary": s} for path, s in files.items()},
        "totals": _summary(*total),
    }


def _run(tmp_path, capsys, coverage: dict, baseline: float, floors: list[dict]):
    (tmp_path / "coverage.json").write_text(json.dumps(coverage))
    (tmp_path / "baseline.json").write_text(
        json.dumps({"total_lines_percent": baseline})
    )
    (tmp_path / "floors.json").write_text(json.dumps(floors))
    code = gate.main(
        [
            "--coverage",
            str(tmp_path / "coverage.json"),
            "--baseline",
            str(tmp_path / "baseline.json"),
            "--floors",
            str(tmp_path / "floors.json"),
        ]
    )
    return code, capsys.readouterr().out.splitlines()


FULL = _summary(50, 50, 20, 0)
FLOOR = [{"path": "atc/tenancy.py", "lines": 100, "branches": 100}]


def test_s1_2_ratchet_pass(tmp_path, capsys):
    # 885/1000 = 88.5%: exactly baseline 89.0 minus the 0.5 tolerance passes.
    code, out = _run(
        tmp_path, capsys, _coverage((1000, 885), {"atc/tenancy.py": FULL}), 89.0, FLOOR
    )
    assert code == 0
    assert out == [
        "PASS total lines 88.50% (baseline 89.00%)",
        "PASS atc/tenancy.py lines 100.00% (floor 100), branches 100.00% (floor 100)",
        "coverage gate: passed",
    ]


def test_s1_2_ratchet_fail(tmp_path, capsys):
    code, out = _run(
        tmp_path, capsys, _coverage((1000, 884), {"atc/tenancy.py": FULL}), 89.0, FLOOR
    )
    assert code == 1
    assert out[0] == (
        "FAIL total lines 88.40% is below baseline 89.00% minus 0.5 "
        "(shortfall 0.60 points)"
    )
    assert out[-1] == "coverage gate: FAILED"


def test_s1_2_raise_notice(tmp_path, capsys):
    # 90.1% is more than 1.0 above 89.0: still a pass, with a notice.
    code, out = _run(
        tmp_path, capsys, _coverage((1000, 901), {"atc/tenancy.py": FULL}), 89.0, FLOOR
    )
    assert code == 0
    assert out[0] == "PASS total lines 90.10% (baseline 89.00%)"
    assert out[1] == (
        "NOTICE total lines 90.10% exceeds baseline 89.00% by 1.10 points: set "
        "total_lines_percent in coverage-baseline.json to 90.10 in this PR"
    )
    assert out[-1] == "coverage gate: passed"


def test_s1_2_no_notice_within_one_point(tmp_path, capsys):
    code, out = _run(
        tmp_path, capsys, _coverage((1000, 900), {"atc/tenancy.py": FULL}), 89.0, FLOOR
    )
    assert code == 0
    assert not any(line.startswith("NOTICE") for line in out)


def test_s1_3_floor_fail_lines(tmp_path, capsys):
    # tenancy.py at 43/50 lines (86%) — the 2026-10-03 measurement.
    files = {"atc/tenancy.py": _summary(50, 43, 20, 0)}
    code, out = _run(tmp_path, capsys, _coverage((1000, 895), files), 89.0, FLOOR)
    assert code == 1
    assert out[1] == (
        "FAIL atc/tenancy.py lines 86.00% (floor 100), branches 100.00% (floor 100)"
    )
    assert out[-1] == "coverage gate: FAILED"


def test_s1_3_floor_fail_branches(tmp_path, capsys):
    # Every line run, one branch direction never taken.
    files = {"atc/tenancy.py": _summary(50, 50, 20, 1)}
    code, out = _run(tmp_path, capsys, _coverage((1000, 895), files), 89.0, FLOOR)
    assert code == 1
    assert out[1] == (
        "FAIL atc/tenancy.py lines 100.00% (floor 100), branches 95.00% (floor 100)"
    )


def test_s1_3_floor_fail_unmeasured_module(tmp_path, capsys):
    code, out = _run(tmp_path, capsys, _coverage((1000, 895), {}), 89.0, FLOOR)
    assert code == 1
    assert out[1] == "FAIL atc/tenancy.py was not measured (floor lines 100)"


def test_s1_3_branch_floor_fails_without_branch_data(tmp_path, capsys):
    """A run without branch coverage reports 0/0 branches; the floor must not
    read that as 100%."""
    files = {"atc/tenancy.py": _summary(50, 50)}
    coverage = _coverage((1000, 895), files, branch_coverage=False)
    code, out = _run(tmp_path, capsys, coverage, 89.0, FLOOR)
    assert code == 1
    assert out[1] == "FAIL atc/tenancy.py branches were not measured (floor 100)"


def test_s1_3_floor_row_without_a_branches_key_is_an_error(tmp_path, capsys):
    """A typo such as "branch" must fail the step, not silently drop the floor."""
    floors = [{"path": "atc/tenancy.py", "lines": 100, "branch": 100}]
    coverage = _coverage((1000, 895), {"atc/tenancy.py": FULL})
    with pytest.raises(KeyError, match="branches"):
        _run(tmp_path, capsys, coverage, 89.0, floors)


def test_s1_3_floor_without_branch_floor_ignores_branches(tmp_path, capsys):
    files = {"atc/github/reads.py": _summary(100, 96, 40, 30)}
    floors = [{"path": "atc/github/reads.py", "lines": 95, "branches": None}]
    code, out = _run(tmp_path, capsys, _coverage((1000, 895), files), 89.0, floors)
    assert code == 0
    assert out[1] == "PASS atc/github/reads.py lines 96.00% (floor 95)"


def test_s1_3_module_without_statements_or_branches_is_full(tmp_path, capsys):
    files = {"atc/__init__.py": _summary(0, 0)}
    floors = [{"path": "atc/__init__.py", "lines": 100, "branches": 100}]
    code, out = _run(tmp_path, capsys, _coverage((1000, 895), files), 89.0, floors)
    assert code == 0
    assert out[1] == (
        "PASS atc/__init__.py lines 100.00% (floor 100), branches 100.00% (floor 100)"
    )


def test_ratchet_and_floor_failures_are_all_reported(tmp_path, capsys):
    files = {"atc/tenancy.py": _summary(50, 43), "atc/redact.py": FULL}
    floors = [*FLOOR, {"path": "atc/redact.py", "lines": 100, "branches": 100}]
    code, out = _run(tmp_path, capsys, _coverage((1000, 800), files), 89.0, floors)
    assert code == 1
    assert [line.split()[0] for line in out[:-1]] == ["FAIL", "FAIL", "PASS"]


def test_cli_exit_status(tmp_path):
    """The CI step relies on the process exit status, not on parsing output."""
    (tmp_path / "coverage.json").write_text(
        json.dumps(_coverage((1000, 500), {"atc/tenancy.py": FULL}))
    )
    (tmp_path / "coverage-baseline.json").write_text('{"total_lines_percent": 89.0}')
    (tmp_path / "coverage-floors.json").write_text(json.dumps(FLOOR))
    proc = subprocess.run(
        [sys.executable, str(SCRIPT)],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 1
    assert "FAIL total lines 50.00%" in proc.stdout


# ── the committed configuration ──────────────────────────────────────────────


def test_s1_3_floor_table_names_the_hazard_modules_at_full_coverage():
    floors = json.loads((ROOT / "coverage-floors.json").read_text())
    assert floors == [
        {"path": p, "lines": 100, "branches": 100} for p in HAZARD_MODULES
    ]
    for row in floors:
        assert (ROOT / row["path"]).is_file(), row["path"]


def test_s1_2_baseline_is_a_total_line_percentage():
    baseline = json.loads((ROOT / "coverage-baseline.json").read_text())
    assert set(baseline) == {"total_lines_percent"}
    assert 0 < baseline["total_lines_percent"] <= 100


def test_s1_1_coveragerc_measures_branches_of_the_package():
    rc = configparser.ConfigParser()
    rc.read(ROOT / ".coveragerc")
    assert rc.getboolean("run", "branch")
    assert rc.get("run", "source") == "atc"
    assert rc.get("run", "omit") == "atc/serve.py"
    assert rc.getboolean("report", "show_missing")
    assert rc.get("json", "output") == "coverage.json"


@pytest.mark.parametrize(
    "fragment",
    [
        "pytest -v --cov --cov-branch --cov-report=\n",
        "coverage combine coverage-data/.coverage.shard-*",
        "coverage report\n",
        "coverage json\n",
        "python scripts/coverage_gate.py --coverage coverage.json",
        "--baseline coverage-baseline.json --floors coverage-floors.json",
        "name: coverage-atc",
        "retention-days: 7",
        "include-hidden-files: true",
        "-c fsync=off -c synchronous_commit=off -c full_page_writes=off",
    ],
)
def test_s1_1_ci_runs_coverage_gate_and_uploads_report(fragment):
    assert fragment in (ROOT / ".github" / "workflows" / "ci.yml").read_text()


def test_s1_1_ci_coverage_report_is_not_filtered():
    """FR-003: the shards' data and the report reach the gate and the job log
    whole: no pipe or redirect (spec 043 FR-008)."""
    ci = (ROOT / ".github" / "workflows" / "ci.yml").read_text()
    (pytest_line,) = [ln for ln in ci.splitlines() if "pytest" in ln and "--cov" in ln]
    (report_line,) = [ln for ln in ci.splitlines() if "coverage report" in ln]
    for line in (pytest_line, report_line):
        assert not re.search(r"[|>]|\b(tail|head|grep)\b", line), line
    assert re.search(r"uses: actions/upload-artifact@[0-9a-f]{40} ", ci)
    assert re.search(r"uses: actions/download-artifact@[0-9a-f]{40} ", ci)
