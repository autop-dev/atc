"""Fail-closed range selection for final PR re-reviews."""

from __future__ import annotations

import fnmatch
from collections.abc import Iterable, Mapping
from typing import Any

from atc.flows import review_context as rc

FULL_SCOPE_LINE = "Reviewed scope: full PR diff."
MAX_DELTA_LINES = 100


def _integer(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _scope_line(body: str) -> str:
    """Return the first plane-authored scope declaration in a review body."""
    for line in body.splitlines():
        if line == FULL_SCOPE_LINE or line.startswith("Reviewed commit range: `"):
            return line
    return ""


def last_full_review_commit(
    reviews: Iterable[Mapping[str, Any]],
    reviewer_bot: str,
    continuity: rc.ReviewContinuity | None,
) -> str:
    """Return the newest trusted full-diff review commit in this continuity."""
    if continuity is None:
        return ""
    reviewer = rc.login_key(reviewer_bot)
    newest: tuple[str, str] | None = None
    for review in reviews:
        if not isinstance(review, Mapping):
            continue
        author = review.get("user") or {}
        login = author.get("login") if isinstance(author, Mapping) else ""
        if (
            rc.login_key(str(login or "")) != reviewer
            or str(review.get("state") or "").upper() not in rc.REVIEW_VERDICT_STATES
        ):
            continue
        body = review.get("body")
        parsed = rc.parse_review_continuity(body) if isinstance(body, str) else None
        commit = rc.reviewed_commit_from_body(body) if isinstance(body, str) else ""
        if (
            parsed is None
            or parsed[0] != continuity
            or not commit
            or _scope_line(parsed[1]) != FULL_SCOPE_LINE
        ):
            continue
        candidate = (str(review.get("submitted_at") or ""), commit)
        if newest is None or candidate[0] > newest[0]:
            newest = candidate
    return newest[1] if newest is not None else ""


def requires_full(
    comparison: Mapping[str, Any],
    restricted: Iterable[str],
    skip_globs: Iterable[str],
) -> bool:
    """Whether compare metadata cannot safely support a scoped re-review."""
    if comparison.get("status") != "ahead":
        return True
    files = comparison.get("files")
    if not isinstance(files, list) or len(files) >= 300:
        return True
    changed = 0
    names: list[str] = []
    counted: list[tuple[str, int, int]] = []
    for item in files:
        if not isinstance(item, Mapping):
            return True
        name = item.get("filename")
        previous_name = item.get("previous_filename")
        additions = item.get("additions")
        deletions = item.get("deletions")
        if (
            not isinstance(name, str)
            or (previous_name is not None and not isinstance(previous_name, str))
            or not _integer(additions)
            or not _integer(deletions)
        ):
            return True
        names.append(name)
        if previous_name:
            names.append(previous_name)
        counted.append((name, additions, deletions))
    if rc.restricted_files(names, restricted):
        return True
    globs = tuple(skip_globs)
    for name, additions, deletions in counted:
        if not any(fnmatch.fnmatchcase(name, pattern) for pattern in globs):
            changed += additions + deletions
    return changed > MAX_DELTA_LINES
