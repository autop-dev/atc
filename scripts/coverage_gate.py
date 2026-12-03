#!/usr/bin/env python3
"""Coverage gate for CI: a ratchet on the total and floors on hazard modules.

Reads the `coverage.json` that `pytest --cov --cov-report=json` writes and
decides, one printed line per decision:

* ratchet — the total line percentage must not fall more than 0.5 points below
  `coverage-baseline.json` (`{"total_lines_percent": <number>}`); more than 1.0
  point above it prints a notice to raise the baseline in the same PR.
* floors — every module in `coverage-floors.json`
  (`[{"path": ..., "lines": <int>, "branches": <int|null>}]`) must be at or above
  its line floor and, when one is set, its branch floor; a branch floor fails
  when the report carries no branch data (`meta.branch_coverage` false).

Exit 0 when every decision passes, 1 otherwise. Standard library only, so CI
can run it before (or without) installing anything. Percentages are computed
from the raw counts, not coverage's `percent_covered`, which blends lines and
branches when branch coverage is on.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

RATCHET_TOLERANCE = 0.5
RAISE_NOTICE_ABOVE = 1.0


def _percent(covered: int, total: int) -> float:
    return 100.0 * covered / total if total else 100.0


def line_percent(summary: dict[str, Any]) -> float:
    return _percent(summary["covered_lines"], summary["num_statements"])


def branch_percent(summary: dict[str, Any]) -> float:
    return _percent(summary.get("covered_branches", 0), summary.get("num_branches", 0))


def ratchet(totals: dict[str, Any], baseline: float) -> tuple[bool, list[str]]:
    measured = line_percent(totals)
    if measured < baseline - RATCHET_TOLERANCE:
        return False, [
            f"FAIL total lines {measured:.2f}% is below baseline {baseline:.2f}% "
            f"minus {RATCHET_TOLERANCE} (shortfall {baseline - measured:.2f} points)"
        ]
    lines = [f"PASS total lines {measured:.2f}% (baseline {baseline:.2f}%)"]
    if measured > baseline + RAISE_NOTICE_ABOVE:
        lines.append(
            f"NOTICE total lines {measured:.2f}% exceeds baseline {baseline:.2f}% "
            f"by {measured - baseline:.2f} points: set total_lines_percent in "
            f"coverage-baseline.json to {measured:.2f} in this PR"
        )
    return True, lines


def floor(
    files: dict[str, Any], row: dict[str, Any], branch_data: bool
) -> tuple[bool, str]:
    # Every key is required: a misspelt "branches" must not drop the floor.
    path, line_floor, branch_floor = row["path"], row["lines"], row["branches"]
    if path not in files:
        return False, f"FAIL {path} was not measured (floor lines {line_floor})"
    if branch_floor is not None and not branch_data:
        # Without branch data every summary reads 0/0 branches, i.e. 100%.
        return False, f"FAIL {path} branches were not measured (floor {branch_floor})"
    summary = files[path]["summary"]
    lines = line_percent(summary)
    branches = branch_percent(summary)
    measured = f"lines {lines:.2f}% (floor {line_floor})"
    if branch_floor is not None:
        measured += f", branches {branches:.2f}% (floor {branch_floor})"
    ok = lines >= line_floor and (branch_floor is None or branches >= branch_floor)
    return ok, f"{'PASS' if ok else 'FAIL'} {path} {measured}"


def _load(path: str) -> Any:
    return json.loads(Path(path).read_text())


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Coverage gate: a ratchet on the total and floors on hazard modules."
    )
    parser.add_argument("--coverage", default="coverage.json")
    parser.add_argument("--baseline", default="coverage-baseline.json")
    parser.add_argument("--floors", default="coverage-floors.json")
    args = parser.parse_args(argv)

    data = _load(args.coverage)
    ok, lines = ratchet(
        data["totals"], float(_load(args.baseline)["total_lines_percent"])
    )
    branch_data = bool(data.get("meta", {}).get("branch_coverage"))
    for row in _load(args.floors):
        row_ok, line = floor(data["files"], row, branch_data)
        ok = ok and row_ok
        lines.append(line)
    for line in lines:
        print(line)
    print("coverage gate: " + ("passed" if ok else "FAILED"))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
