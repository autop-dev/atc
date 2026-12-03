"""Exact, effect-free shortcuts for unified ``@autop`` comments."""

from __future__ import annotations

SHORTCUTS = {
    "review": "review",
    "status": "explain",
    "code": "code",
    "code then review": "code_review",
    "review then fix": "review_fix_review",
}


def match(instruction: str) -> str | None:
    """Return a declared template only when the complete instruction matches."""
    return SHORTCUTS.get(instruction.strip().casefold())
