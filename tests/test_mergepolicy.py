"""Declared CI gates in the pure merge decision (spec 059 US3)."""

import pytest

from atc.flows import gatedecl
from atc.flows import mergepolicy as mp

SHA = "a" * 40
RULE = {"base": "main", "bot_reviewer_approve_needed": False}
POLICY = {"target": [RULE], "restricted_paths": []}
DECLARED = gatedecl.Declaration(
    (
        gatedecl.Gate("lint", "ruff check .", "local", None, None),
        gatedecl.Gate(
            "functions", "pytest tests/functions", "ci", "Functions tests", None
        ),
    )
)


def _pr(*checks):
    return {
        "number": 21,
        "state": "OPEN",
        "baseRefName": "main",
        "headRefName": "feat/x",
        "headRefOid": SHA,
        "labels": [{"name": "autop"}],
        "reviews": [],
        "statusCheckRollup": list(checks),
        "mergeable": "MERGEABLE",
        "mergeStateStatus": "CLEAN",
        "files": [{"path": "app.py"}],
    }


def _evaluate(pr, declared=DECLARED):
    return mp.evaluate(
        pr,
        policy=POLICY,
        rule=RULE,
        reviewer_bot="autop-reviewer[bot]",
        declared=declared,
    )


def test_declared_check_missing_holds():
    green_other = {"name": "Unit tests", "status": "COMPLETED", "conclusion": "SUCCESS"}
    assert _evaluate(_pr(green_other)) == (
        "wait",
        ["declared-check-missing:Functions tests"],
    )
    # Matching is exact and every matching entry must have succeeded.
    wrong_case = green_other | {"name": "functions tests"}
    failed = green_other | {"name": "Functions tests", "conclusion": "FAILURE"}
    assert _evaluate(_pr(wrong_case))[1] == ["declared-check-missing:Functions tests"]
    assert _evaluate(_pr(green_other, failed)) == (
        "refuse",
        ["checks-failing", "declared-check-missing:Functions tests"],
    )


@pytest.mark.parametrize(
    ("check", "expected"),
    [
        (
            {"context": "Functions tests", "state": "PENDING"},
            ["checks-pending:Functions tests"],
        ),
        (
            {"name": "Functions tests", "status": "COMPLETED", "conclusion": "SKIPPED"},
            ["declared-check-missing:Functions tests"],
        ),
        (
            {"name": "Functions tests", "status": "COMPLETED", "conclusion": "NEUTRAL"},
            ["declared-check-missing:Functions tests"],
        ),
    ],
    ids=("pending", "skipped", "neutral"),
)
def test_declared_check_pending_or_skipped(check, expected):
    assert _evaluate(_pr(check))[1] == expected


def test_declared_check_success_passes():
    run = {"name": "Functions tests", "status": "COMPLETED", "conclusion": "SUCCESS"}
    status = {"context": "Functions tests", "state": "SUCCESS"}
    assert _evaluate(_pr(run, status)) == ("merge", [])


def test_no_or_invalid_declaration_is_unchanged():
    pr = _pr({"name": "Unit tests", "status": "COMPLETED", "conclusion": "SUCCESS"})
    baseline = mp.evaluate(
        pr, policy=POLICY, rule=RULE, reviewer_bot="autop-reviewer[bot]"
    )
    invalid = gatedecl.parse("version = 2")
    assert isinstance(invalid, str)
    assert _evaluate(pr, declared=None) == baseline == ("merge", [])


def test_release_flag_applies_the_epic_finalize_overlay():
    policy = {
        "target": [{"base": "main"}],
        "epic_finalize": {
            "base": "main",
            "head": "epic/*",
            "repos": ["acme/docs"],
            "human_reviewer_approve_needed": True,
            "human_reviewer": "@carol",
        },
    }
    ordinary = mp.effective_rule(policy, "main", "feat/issue-5", repo="acme/docs")
    release = mp.effective_rule(
        policy, "main", "feat/issue-5", repo="acme/docs", release=True
    )
    foreign = mp.effective_rule(
        policy, "main", "feat/issue-5", repo="acme/api", release=True
    )
    assert ordinary.get("human_reviewer_approve_needed") is None
    assert release["human_reviewer_approve_needed"] is True
    assert release["human_reviewer"] == "@carol"
    assert foreign.get("human_reviewer_approve_needed") is None
