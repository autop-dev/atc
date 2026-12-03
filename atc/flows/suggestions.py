"""Parse a GitHub committable ```suggestion block from a PR review comment.

Copied verbatim from the Autopilot core's `suggestions.py` (example-org/autopilot-core@48839d0):
the plane parses the review comment it read as Autop ATC and ships the edit in
the `apply_suggestion` packet (D37).

A review comment can carry a fenced ```suggestion block whose body replaces the
lines the comment is anchored to (head/RIGHT side). This module turns such a
comment into an applicable edit, or returns None when it is not applicable
(no block, left-side, outdated anchor, or missing path). Pure — no I/O.
"""

from __future__ import annotations

import dataclasses


@dataclasses.dataclass
class Suggestion:
    path: str
    start_line: int  # 1-based, inclusive, head-side
    line: int  # 1-based, inclusive, head-side (== start_line if single-line)
    replacement: list[str]  # lines to substitute in (empty = deletion)


def parse(
    body: str, *, path: str, start_line: int | None, line: int | None, side: str
) -> Suggestion | None:
    """Extract the FIRST committable ```suggestion block, or None when the comment
    is not an applicable head-side suggestion."""
    if not path or side != "RIGHT" or line is None:
        return None
    lines = (body or "").splitlines()
    for i, ln in enumerate(lines):
        if ln.strip().startswith("```suggestion"):
            replacement: list[str] = []
            for j in range(i + 1, len(lines)):
                if lines[j].strip() == "```":
                    sl = start_line if start_line is not None else line
                    return Suggestion(
                        path=path, start_line=sl, line=line, replacement=replacement
                    )
                replacement.append(lines[j])
            return None  # unterminated fence
    return None
