from __future__ import annotations

import pytest

from atc.flows import review_context as rc
from atc.flows import review_range

REVIEWER = "autop-reviewer[bot]"
CONTINUITY = rc.ReviewContinuity("main", "9" * 40)
FIRST = "a" * 40
SECOND = "b" * 40


def _review(body: str, commit: str, at: str, **extra):
    return {
        "user": {"login": extra.pop("user", REVIEWER)},
        "state": extra.pop("state", "CHANGES_REQUESTED"),
        "body": rc.with_review_continuity(
            body,
            extra.pop("continuity", CONTINUITY),
            reviewed_commit=commit,
            full_scope=body.startswith(review_range.FULL_SCOPE_LINE),
        ),
        "submitted_at": at,
        **extra,
    }


def _compare(*files, status="ahead"):
    return {"status": status, "files": list(files)}


def _file(name, additions, deletions=0):
    return {"filename": name, "additions": additions, "deletions": deletions}


def test_last_full_review_commit_picks_newest_full_scope_with_continuity():
    reviews = [
        _review(review_range.FULL_SCOPE_LINE, FIRST, "2026-01-01T00:00:00Z"),
        _review(review_range.FULL_SCOPE_LINE, SECOND, "2026-01-02T00:00:00Z"),
        _review(
            "Reviewed commit range: `b...c`.",
            "c" * 40,
            "2026-01-03T00:00:00Z",
        ),
        _review(
            review_range.FULL_SCOPE_LINE,
            "d" * 40,
            "2026-01-04T00:00:00Z",
            continuity=rc.ReviewContinuity("dev", "8" * 40),
        ),
        _review(
            review_range.FULL_SCOPE_LINE,
            "e" * 40,
            "2026-01-05T00:00:00Z",
            user="mallory",
        ),
    ]
    assert review_range.last_full_review_commit(reviews, REVIEWER, CONTINUITY) == SECOND


def test_last_full_review_commit_ignores_quoted_full_scope_in_range_review():
    reviews = [
        _review(review_range.FULL_SCOPE_LINE, FIRST, "2026-01-01T00:00:00Z"),
        _review(
            "Reviewed commit range: `a...b`.\n\nQuoted prior finding:\n"
            + review_range.FULL_SCOPE_LINE,
            SECOND,
            "2026-01-02T00:00:00Z",
        ),
    ]

    assert review_range.last_full_review_commit(reviews, REVIEWER, CONTINUITY) == FIRST


def test_last_full_review_commit_empty_without_continuity_or_full_review():
    ranged = [_review("Reviewed commit range: `a...b`.", SECOND, "2026-01-01")]
    assert review_range.last_full_review_commit(ranged, REVIEWER, CONTINUITY) == ""
    assert review_range.last_full_review_commit(ranged, REVIEWER, None) == ""


def test_requires_full_over_100_lines():
    assert review_range.requires_full(_compare(_file("app.py", 61, 40)), (), ())


def test_not_required_at_100_lines():
    assert not review_range.requires_full(_compare(_file("app.py", 60, 40)), (), ())


def test_requires_full_on_restricted_path():
    assert review_range.requires_full(
        _compare(_file("deploy/release.sh", 1)), ("deploy/**",), ()
    )


def test_requires_full_when_rename_source_is_restricted():
    renamed = {
        "filename": "scripts/release.sh",
        "previous_filename": "deploy/release.sh",
        "additions": 0,
        "deletions": 0,
    }
    assert review_range.requires_full(_compare(renamed), ("deploy/**",), ())


def test_skip_files_excluded_from_line_count():
    comparison = _compare(_file("app.py", 50), _file("generated/api.py", 500))
    assert not review_range.requires_full(comparison, (), ("generated/**",))


@pytest.mark.parametrize(
    "comparison",
    [
        _compare(status="behind"),
        {"status": "ahead", "files": [_file(f"f{i}.py", 0) for i in range(300)]},
        {"status": "ahead", "files": None},
        _compare({"filename": "app.py", "additions": 1}),
        _compare({"filename": 7, "additions": 1, "deletions": 0}),
    ],
)
def test_requires_full_on_truncated_behind_or_malformed_compare(comparison):
    assert review_range.requires_full(comparison, (), ())
