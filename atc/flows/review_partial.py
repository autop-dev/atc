"""A turn-capped reviewer's partial output, attached as non-verdict evidence.

Ported from dispatcher.py @829afa7 (core 99ef7f8, #382):
`_PARTIAL_REVIEW_OUTPUT_MAX_BYTES`, `_exhausted_partial_output`'s bound and
`_partial_review_attachment`, with the pr_review call site (a marked comment)
and the pre_review one (appended to the fail-open comment).

Why: a reviewer that hit its turn cap may already have written useful
findings; the core dropped them. They are now kept on the job and shown on
the PR — explicitly as *not* a verdict: nothing here can approve a PR, start
a repair, or replace the failure status.

The split: the runner redacts, bounds (12,000 bytes) and reports the text as
`partial_review_output` segments (a list, so the two 8,192-character
redaction passes never cut it). The plane joins them, bounds and redacts
again (`atc.redact` without its string cut), and renders the attachment:
fences and HTML-comment openers become literal (the core), and so do
mentions (Autop: the plane's App must not ping anyone on an agent's behalf,
the P4 part 1 path rule), then the budget is re-applied because each
neutralised sequence grows. The text is agent-authored and never trusted: a
forged `<!-- autop-pre-review … -->` or completion marker cannot survive.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from atc.flows import review_context as rc
from atc.flows import rubric
from atc.redact import redact_text

MAX_BYTES = 12_000
# The runner sends at most ceil(12,000 / 4,000) segments; allow some slack
# for multi-byte text, never an unbounded list.
_MAX_SEGMENTS = 8
_SEGMENT_MAX_CHARS = 8_192
# pr_review's attachment comment (D19 naming of `<!-- autopilot-partial-review -->`).
TOKEN = "<!-- autop-partial-review -->"
_ZWSP = "​"


def output(detail: Mapping[str, Any] | None) -> str:
    """The reported partial output, re-bounded and re-redacted, or ""."""
    raw = (detail or {}).get("partial_review_output")
    if isinstance(raw, str):
        raw = [raw]
    if not isinstance(raw, list):
        return ""
    text = "".join(
        s[:_SEGMENT_MAX_CHARS] for s in raw[:_MAX_SEGMENTS] if isinstance(s, str)
    )
    text = redact_text(text, max_len=4 * MAX_BYTES).strip()
    return rubric.clip(text, MAX_BYTES) if text else ""


def attachment(text: str, *, pre_review: bool = False) -> str:
    """`_partial_review_attachment`: evidence, never a usable verdict."""
    if not text:
        return ""
    title = (
        "Partial pre-review output" if pre_review else "Partial automated review output"
    )
    literal = (
        text.replace("```", f"``{_ZWSP}`")
        .replace("<!--", f"<!{_ZWSP}--")
        .replace("@", f"@{_ZWSP}")
    )
    literal = rubric.clip(literal, MAX_BYTES)
    return (
        f"**{title}** — the autonomous review run reached its configured turn cap. "
        "This is not a complete verdict, and no automated decision was made from "
        f"it.\n\n```text\n{literal}\n```"
    )


def pr_review_comment(text: str) -> str:
    """The pr_review attachment comment body (the core's `gh pr comment`)."""
    return f"{rc.MARKER}\n{TOKEN}\n{attachment(text)}"
