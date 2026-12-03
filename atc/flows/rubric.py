"""The shared review rubric and its machine-readable half (plane copy).

Copied from the Autopilot core's `review_rubric.py` (example-org/autopilot-core@48839d0)
with only the D35 renames: compliance markers `autop-compliance`, pre-review
marker `autop-pre-review`. Two additions: human-only evidence, such as an
inline PR image, is never BLOCKING (control C41, C80); a finding that needs GitHub
to break its documented response types is at most SHOULD (control C54). The
runner keeps its own copy (`autop_runner/executor/rubric.py`); the two repos
never import each other.

pre_review and pr_review both speak this rubric so the receiver can tell a
blocker from a nit without trusting prose: only BLOCKING lines may start an
address_review run. Anything the parser cannot classify is deliberately NOT a
blocker — the fail-safe direction for a loop guard is "don't loop".
"""

from __future__ import annotations

import dataclasses
import re

RUBRIC = (
    "Verdict contract: your FIRST line must be exactly `VERDICT: APPROVE` or "
    "`VERDICT: REQUEST_CHANGES` — nothing else on that line. APPROVE when no "
    "BLOCKING finding remains; list SHOULD and NIT items for the human. Then one "
    "finding per line, exactly in this shape:\n"
    "`- [BLOCKING|SHOULD|NIT] <file>:<line> — <finding> (spec: FR-002 | SC-001 | "
    "US2-scenario-3 | constitution:<principle> | none)`\n"
    "BLOCKING = a spec scenario, FR or SC not satisfied; a constitution principle "
    "violated; a correctness, security or data-loss bug; a scenario with no test. "
    "Robustness of the PR's own tests, checkers or scripts against hypothetical "
    "inputs that no spec scenario, FR or SC names is at most a SHOULD; a named "
    "scenario with no test stays BLOCKING. "
    "SHOULD = a real improvement that is not required to merge. NIT = style. "
    "The verdict is REQUEST_CHANGES if and only if at least one finding is "
    "BLOCKING. Anything about another user story or a stated non-goal may appear "
    "only on a line starting `OUT-OF-SCOPE:` — never as a finding. Verify the "
    "coder's compliance table against the diff; it is a claim, not evidence. "
    "Visual or screenshot proof is satisfied by screenshots the job captured "
    "and inspected locally; a missing CI screenshot artifact or inline PR "
    "image attachment, or any evidence only a human can supply (such as a "
    "maintainer upload), is never BLOCKING — at most a SHOULD or NIT. "
    "GitHub's documented API response shapes are "
    "trusted: a finding that needs GitHub to return a field of the wrong JSON "
    "type (a boolean or fractional number, a non-string URL, an object where a "
    "list is documented) is at most a SHOULD, even where the spec requires "
    "failing closed on unreadable state; outages, error statuses, non-JSON "
    "bodies and absent fields stay in scope. Do not restate the diff."
)

_FINDING_RE = re.compile(
    r"^\s*[-*]\s*(?P<decor>\*{1,3}|_{1,3})?"
    r"\[(?P<sev>BLOCKING|SHOULD|NIT)\](?(decor)(?P=decor))"
    r"\s+(?P<text>.+?)\s*$",
    re.IGNORECASE,
)
# The detector is deliberately looser than the parser: any run of emphasis
# markers on either side of the tag, matched or not. A line the strict parser
# rejects for its decoration (`***[BLOCKING]**`) must still be reported as an
# unparsed severity line — the fail-closed direction — not vanish.
_SEVERITY_LINE_RE = re.compile(
    r"^\s*(?:[-*+]|\d+[.)])\s+"
    r"[*_]{0,3}\[(?P<sev>BLOCKING|SHOULD|NIT)\][*_]{0,3}\s*(?P<text>.*)$",
    re.IGNORECASE,
)
COMPLIANCE_OPEN = "<!-- autop-compliance -->"
COMPLIANCE_CLOSE = "<!-- /autop-compliance -->"
PRE_REVIEW_SKIPPED = "SKIPPED"
PRE_REVIEW_MARKER_RE = re.compile(
    rf"<!-- autop-pre-review verdict=(APPROVE|REQUEST_CHANGES|{PRE_REVIEW_SKIPPED}) "
    r"commit=([0-9a-f]{40}) -->"
)
_ACCEPTANCE_RE = re.compile(
    r"^##\s+Acceptance criteria\s*\n(?P<body>.*?)(?=^##\s|\Z)",
    re.MULTILINE | re.DOTALL | re.IGNORECASE,
)
_WAITS_ON_RE = re.compile(r"^\[WAITS-ON #(\d+)\](?:\s|$)", re.IGNORECASE)


@dataclasses.dataclass(frozen=True)
class Finding:
    severity: str
    text: str


def parse_findings(md: str) -> list[Finding]:
    out = []
    for line in _unfenced_lines(md):
        m = _FINDING_RE.match(line)
        if m:
            out.append(Finding(m.group("sev").upper(), m.group("text")))
    return out


def blocking_only(md: str) -> str:
    return "\n".join(
        f"- [BLOCKING] {f.text}" for f in parse_findings(md) if f.severity == "BLOCKING"
    )


def has_blocking(md: str) -> bool:
    return any(f.severity == "BLOCKING" for f in parse_findings(md))


def waits_on(findings: str | list[Finding]) -> int | None:
    """The one PR every blocking finding says is its only dependency."""
    parsed = parse_findings(findings) if isinstance(findings, str) else findings
    blockers = [finding for finding in parsed if finding.severity == "BLOCKING"]
    matches = [_WAITS_ON_RE.match(finding.text) for finding in blockers]
    dependencies = {int(match.group(1)) for match in matches if match}
    if blockers and all(matches) and len(dependencies) == 1:
        return dependencies.pop()
    return None


# Spec 018: the lowest severity that withholds approval, per repository.
GATES = ("blocking", "should", "nit")
_SEVERITIES = ("BLOCKING", "SHOULD", "NIT")


def gated_severities(gate: str) -> frozenset[str]:
    return frozenset(_SEVERITIES[: GATES.index(gate) + 1])


def has_gated(md: str, gate: str) -> bool:
    return any(f.severity in gated_severities(gate) for f in parse_findings(md))


def gated_only(md: str, gate: str) -> str:
    """`blocking_only` for any gate: the gated lines with their own tags."""
    severities = gated_severities(gate)
    return "\n".join(
        f"- [{f.severity}] {f.text}"
        for f in parse_findings(md)
        if f.severity in severities
    )


def gate_label(gate: str) -> str:
    """`BLOCKING`, `BLOCKING or SHOULD`, `BLOCKING, SHOULD or NIT`."""
    *head, last = _SEVERITIES[: GATES.index(gate) + 1]
    return f"{', '.join(head)} or {last}" if head else last


def severities(md: str) -> frozenset[str]:
    """Every severity tag on a finding line, parsed or not."""
    out = set()
    for line in _unfenced_lines(md):
        m = _FINDING_RE.match(line) or _SEVERITY_LINE_RE.match(line)
        if m:
            out.add(m.group("sev").upper())
    return frozenset(out)


def has_unparsed_severity(md: str) -> bool:
    """Whether a severity-tagged line escaped the strict finding parser."""
    return any(
        _SEVERITY_LINE_RE.match(line) and not _FINDING_RE.match(line)
        for line in _unfenced_lines(md)
    )


def finding_texts(md: str) -> list[str]:
    """Text of every severity-tagged line, including malformed list items."""
    out = []
    for line in _unfenced_lines(md):
        finding = _SEVERITY_LINE_RE.match(line)
        if finding:
            out.append(finding.group("text").strip())
    return out


_TABLE_SEPARATOR_CELL_RE = re.compile(r"^:?-+:?$")
_UNESCAPED_PIPE_RE = re.compile(r"(?<!\\)\|")
# What a coder writes in the FIXED cell of a row it did NOT fix. A model fills
# an unused cell with a dash, "n/a" or an empty checkbox about as often as it
# leaves the cell blank; every one of these must read as "no claim", or an
# honest all-DECLINED round is failed for its punctuation.
_NO_CLAIM_CELL_RE = re.compile(
    "^(?:[-\u2013\u2014]+|n/?a|no|none|\u2717|\u2718|\u274c|\u2610)?$", re.IGNORECASE
)
_HEADER_MARKUP_RE = re.compile(r"[*_`]")
_FENCE_RE = re.compile(r"^\s*(?P<fence>`{3,}|~{3,})(?P<tail>.*)$")
_DECLINED_CELL_RE = re.compile(
    r"^declined(?:\(\s*\S.*\)|\b(?:\s*[-:\u2013\u2014]\s*|\s+)\S.*)$",
    re.IGNORECASE,
)


def _unfenced_lines(md: str):
    fence: tuple[str, int] | None = None
    for line in (md or "").splitlines():
        fence_match = _FENCE_RE.match(line)
        if fence_match:
            marker = fence_match.group("fence")
            if fence is None:
                fence = (marker[0], len(marker))
            elif (
                marker[0] == fence[0]
                and len(marker) >= fence[1]
                and not fence_match.group("tail").strip()
            ):
                fence = None
            continue
        if fence is None:
            yield line


def _table_cells(line: str) -> list[str] | None:
    """Cells of a leading-pipe table row, or None for any other line."""
    stripped = line.strip()
    if not stripped.startswith("|"):
        return None
    return [c.strip() for c in _UNESCAPED_PIPE_RE.split(stripped.strip("|"))]


def completion_claims_fix(md: str) -> bool | None:
    """Whether a coder's completion reply claims at least one FIXED finding.

    An address_review run ends with a per-finding table
    ``| finding | FIXED | DECLINED(reason) |``. That table is the only
    structured statement of what the run changed: a filled FIXED cell claims a
    commit that must be visible on the PR, while an all-DECLINED table claims
    none — a legitimate round that has nothing to push (a finding the coder
    rebuts with a spec cite). Read by column, never by keyword: prose mentions
    of "fixed" are not evidence. ``None`` when no data row parses at all, so a
    caller that gates on it fails closed rather than trusting free text.

    The table is model-written markdown, so its shape is only *usually* the
    one the prompt asked for. Per GFM the first pipe row of a table is its
    header; the FIXED column is located there by name, so a leading ``#``
    column, a swapped column order, or a bold/backticked header cannot move
    it, and a table with no FIXED column says nothing (``None``). Escaped
    pipes inside a finding do not split a cell; fenced code is not a table.
    """
    rows_seen = False
    fixed_col: int | None = None
    in_table = False
    fence: tuple[str, int] | None = None
    for line in (md or "").splitlines():
        fence_match = _FENCE_RE.match(line)
        if fence_match:
            marker = fence_match.group("fence")
            if fence is None:
                fence = (marker[0], len(marker))
            elif (
                marker[0] == fence[0]
                and len(marker) >= fence[1]
                and not fence_match.group("tail").strip()
            ):
                fence = None
            in_table = False
            continue
        if fence is not None:
            continue
        cells = _table_cells(line)
        if cells is None or len(cells) < 2:
            in_table = False
            continue
        if not in_table:
            in_table = True
            names = [_HEADER_MARKUP_RE.sub("", c).casefold() for c in cells]
            fixed_col = next(
                (i for i, name in enumerate(names) if name.startswith("fixed")), None
            )
            continue
        if all(_TABLE_SEPARATOR_CELL_RE.match(c) for c in cells):
            continue  # ``|---|---|---|``
        if fixed_col is None or fixed_col >= len(cells) or not any(cells):
            continue  # unreadable table, ragged row, or an all-blank row
        rows_seen = True
        if not _NO_CLAIM_CELL_RE.match(cells[fixed_col]):
            return True
    return False if rows_seen else None


def completion_declines_all(md: str, findings: list[str]) -> bool:
    """Whether one completion table explicitly declines every named finding."""
    expected = [_normalize_finding(finding) for finding in findings if finding.strip()]
    if not expected:
        return False

    remaining = expected.copy()
    columns: tuple[int, int, int] | None = None
    in_table = False
    fence: tuple[str, int] | None = None
    for line in (md or "").splitlines():
        fence_match = _FENCE_RE.match(line)
        if fence_match:
            marker = fence_match.group("fence")
            if fence is None:
                fence = (marker[0], len(marker))
            elif (
                marker[0] == fence[0]
                and len(marker) >= fence[1]
                and not fence_match.group("tail").strip()
            ):
                fence = None
            in_table = False
            columns = None
            continue
        if fence is not None:
            continue
        cells = _table_cells(line)
        if cells is None or len(cells) < 2:
            in_table = False
            columns = None
            continue
        if not in_table:
            in_table = True
            names = [_HEADER_MARKUP_RE.sub("", c).casefold() for c in cells]
            finding_col = next(
                (i for i, name in enumerate(names) if name.startswith("finding")), None
            )
            fixed_col = next(
                (i for i, name in enumerate(names) if name.startswith("fixed")), None
            )
            declined_col = next(
                (i for i, name in enumerate(names) if name.startswith("declined")), None
            )
            if None not in (finding_col, fixed_col, declined_col):
                columns = (finding_col, fixed_col, declined_col)
            continue
        if all(_TABLE_SEPARATOR_CELL_RE.match(c) for c in cells):
            continue
        if columns is None or max(columns) >= len(cells):
            continue
        finding_col, fixed_col, declined_col = columns
        if not _NO_CLAIM_CELL_RE.match(cells[fixed_col]) or not _DECLINED_CELL_RE.match(
            cells[declined_col]
        ):
            continue
        normalized = _normalize_finding(cells[finding_col])
        if normalized in remaining:
            remaining.remove(normalized)
            if not remaining:
                return True
    return False


def _normalize_finding(text: str) -> str:
    text = re.sub(
        r"^\s*(?:[-*]|\d+[.)])?\s*\[(?:BLOCKING|SHOULD|NIT)\]\s*",
        "",
        text,
        flags=re.IGNORECASE,
    )
    return " ".join(text.replace(r"\|", "|").split())


def compliance_table(pr_body: str) -> str:
    body = pr_body or ""
    start = body.find(COMPLIANCE_OPEN)
    if start < 0:
        return ""
    start += len(COMPLIANCE_OPEN)
    end = body.find(COMPLIANCE_CLOSE, start)
    return body[start : end if end >= 0 else None].strip()


def pre_review_marker(verdict: str, sha: str) -> str:
    return f"<!-- autop-pre-review verdict={verdict} commit={sha} -->"


def parse_pre_review_marker(text: str) -> tuple[str, str] | None:
    m = PRE_REVIEW_MARKER_RE.search(text or "")
    return (m.group(1), m.group(2)) if m else None


def pre_review_decline_reason(text: str) -> str | None:
    """The rationale of the coder's fixed pre-review no-change declaration —
    the runner's `pre_review_decline_reason` (core ed6add5, #403): the exact
    ``DECLINE:`` line followed immediately by a non-empty ``reason:``. Free
    prose, tables and fenced examples are not declarations."""
    lines = list(_unfenced_lines(text or ""))
    for index, line in enumerate(lines[:-1]):
        if line != "DECLINE:":
            continue
        reason_line = lines[index + 1]
        if not reason_line.startswith("reason:"):
            return None
        reason = reason_line.removeprefix("reason:").strip()
        return reason or None
    return None


def address_review_no_change_reason(text: str) -> str | None:
    """The rationale of an address-review round's fixed no-change reply — the
    runner's `address_review_no_change_reason`: the exact ``NO_CHANGE:`` line
    followed immediately by a non-empty ``reason:`` (control spec 045)."""
    lines = list(_unfenced_lines(text or ""))
    for index, line in enumerate(lines[:-1]):
        if line != "NO_CHANGE:":
            continue
        reason_line = lines[index + 1]
        if not reason_line.startswith("reason:"):
            return None
        reason = reason_line.removeprefix("reason:").strip()
        return reason or None
    return None


def legacy_acceptance(issue_body: str) -> str:
    m = _ACCEPTANCE_RE.search(issue_body or "")
    return m.group("body").strip() if m else ""


def clip(text: str, limit: int) -> str:
    """Truncate `text` to at most `limit` BYTES, announcing that it happened.

    Reviewer context is assembled from sources the receiver does not control
    (a control repo's constitution, a prior pre-review comment, a coder's
    status table). Any of them can be arbitrarily long, and the failure mode
    of an over-long prompt is silent: the provider drops or refuses the tail,
    which is where the DIFF lives. Clipping in bytes (not characters) is what
    actually bounds the request, and the marker keeps the reviewer from
    reading a truncated section as a complete one. `limit <= 0` disables
    clipping. Truncation is UTF-8 safe: a cut that lands mid-codepoint is
    backed off rather than emitting replacement characters.
    """
    raw = (text or "").encode("utf-8")
    if limit <= 0 or len(raw) <= limit:
        return text or ""
    marker = f"\n[… truncated by the receiver at {limit} bytes]"
    marker_bytes = marker.encode("utf-8")
    # A tiny caller-supplied limit cannot fit the explanatory marker. Preserve
    # the hard byte ceiling in that exceptional case; normal receiver limits
    # reserve marker space so the complete serialized prompt remains bounded.
    if len(marker_bytes) >= limit:
        return raw[:limit].decode("utf-8", "ignore")
    return raw[: limit - len(marker_bytes)].decode("utf-8", "ignore") + marker


def spec_block(
    *,
    ref_line: str,
    story: str,
    requirements: str,
    constitution: str,
    compliance: str,
    legacy_acceptance: str = "",
    max_bytes: int = 0,
) -> str:
    """The reviewer's anchor. Sections are omitted when empty so a legacy
    issue (no pinned spec) still gets a truthful, smaller block. `max_bytes`
    bounds the WHOLE assembled block (see `clip`) — the cap belongs here, on
    the concatenation, because no single section is individually predictable."""
    parts = ["=== SPEC ==="]
    if ref_line:
        parts.append(f"Source: {ref_line}")
    if constitution:
        parts.append(f"--- Constitution ---\n{constitution.strip()}")
    if story:
        parts.append(f"--- User story under review ---\n{story.strip()}")
    if requirements:
        parts.append(
            f"--- Functional requirements & success criteria ---\n{requirements.strip()}"
        )
    if legacy_acceptance:
        parts.append(
            "--- Acceptance criteria (issue body; no pinned spec) ---\n"
            f"{legacy_acceptance.strip()}"
        )
    if compliance:
        parts.append(
            "--- Coder's compliance table (a CLAIM to verify, not evidence) ---\n"
            f"{compliance.strip()}"
        )
    return clip("\n\n".join(parts), max_bytes)


def with_spec_block(context: str, block: str) -> str:
    """Insert a non-empty SPEC/context block immediately before the diff.

    Providers must see the review anchor before untrusted diff text. Contexts
    without the canonical diff delimiter remain supported for small test and
    fallback inputs, where appending is the only truthful placement.
    """
    if not block:
        return context
    prefix, marker, diff = context.rpartition("\n=== DIFF ===\n")
    return f"{prefix}\n\n{block}{marker}{diff}" if marker else f"{context}\n\n{block}"
