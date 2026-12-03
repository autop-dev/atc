"""Severity parsing is the loop's brake: only BLOCKING may trigger a fix run.

Ported verbatim from the core's tests/test_review_rubric.py (D35 renames only)."""

import pytest

from atc.flows import rubric as rr

REVIEW = """VERDICT: REQUEST_CHANGES
Some preamble the model added.
- [BLOCKING] app.py:12 — handler returns 200 on failure (spec: FR-002)
- [SHOULD] app.py:40 — extract helper (spec: none)
- [nit] README.md:1 — typo (spec: none)
* [Blocking] tests/test_x.py:3 — scenario US1-scenario-2 has no test (spec: US1-scenario-2)
OUT-OF-SCOPE: US2 delete path untested — not this story.
- this line has no severity tag
"""


def test_parse_findings_reads_tags_case_insensitively_and_skips_untagged():
    found = rr.parse_findings(REVIEW)
    assert [f.severity for f in found] == ["BLOCKING", "SHOULD", "NIT", "BLOCKING"]
    assert found[0].text.startswith("app.py:12")


def test_unparsed_severity_detects_a_malformed_blocker_beside_valid_findings():
    review = (
        "1. [BLOCKING] app.py:12 — numbered finding escaped the rubric parser\n"
        "- [SHOULD] app.py:40 — extract helper (spec: none)\n"
    )
    assert rr.has_unparsed_severity(review)
    assert rr.finding_texts(review) == [
        "app.py:12 — numbered finding escaped the rubric parser",
        "app.py:40 — extract helper (spec: none)",
    ]
    assert not rr.has_unparsed_severity("- [SHOULD] app.py:40 — extract helper")
    assert not rr.has_unparsed_severity(
        "No [BLOCKING] findings remain.\n- [SHOULD] app.py:40 — extract helper"
    )
    fenced = (
        "~~~markdown\n1. [BLOCKING] example only\n~~~\n"
        "- [SHOULD] app.py:40 — extract helper"
    )
    assert not rr.has_unparsed_severity(fenced)
    assert rr.finding_texts(fenced) == ["app.py:40 — extract helper"]


def test_decorated_blocker_is_parsed_beside_a_valid_non_blocking_finding():
    review = (
        "- **[BLOCKING]** app.py:12 — decorated blocker (spec: none)\n"
        "- [SHOULD] app.py:40 — extract helper (spec: none)\n"
    )

    assert [finding.severity for finding in rr.parse_findings(review)] == [
        "BLOCKING",
        "SHOULD",
    ]
    assert rr.has_blocking(review)
    assert not rr.has_unparsed_severity(review)
    assert rr.finding_texts(review) == [
        "app.py:12 — decorated blocker (spec: none)",
        "app.py:40 — extract helper (spec: none)",
    ]
    fenced = "~~~markdown\n- **[BLOCKING]** illustrative only\n~~~\n" + review
    assert [finding.severity for finding in rr.parse_findings(fenced)] == [
        "BLOCKING",
        "SHOULD",
    ]


def test_triple_emphasis_blocker_is_parsed_beside_a_valid_non_blocking_finding():
    """`***[BLOCKING]***` and `___[BLOCKING]___` are valid bold-italic tags. If
    either evaded both parsers, a review carrying one beside a parsed SHOULD
    would be consumed as non-blocking."""
    for decor in ("***", "___"):
        review = (
            f"- {decor}[BLOCKING]{decor} app.py:12 — decorated blocker (spec: none)\n"
            "- [SHOULD] app.py:40 — extract helper (spec: none)\n"
        )
        assert [f.severity for f in rr.parse_findings(review)] == ["BLOCKING", "SHOULD"]
        assert rr.has_blocking(review)
        assert not rr.has_unparsed_severity(review)
        assert (
            rr.finding_texts(review)[0] == "app.py:12 — decorated blocker (spec: none)"
        )
    # Mismatched or over-long decoration is still not a finding, but is still a
    # severity line the fail-closed detector must report.
    odd = "- ***[BLOCKING]** app.py:1 — mismatched (spec: none)\n- [SHOULD] x (spec: none)\n"
    assert not rr.has_blocking(odd)
    assert rr.has_unparsed_severity(odd)


def test_blocking_only_returns_just_blocking_lines():
    out = rr.blocking_only(REVIEW)
    assert out.splitlines() == [
        "- [BLOCKING] app.py:12 — handler returns 200 on failure (spec: FR-002)",
        (
            "- [BLOCKING] tests/test_x.py:3 — scenario US1-scenario-2 has no test "
            "(spec: US1-scenario-2)"
        ),
    ]
    assert rr.has_blocking(REVIEW)
    assert rr.blocking_only("VERDICT: APPROVE\n- [NIT] x") == ""
    assert not rr.has_blocking("- [SHOULD] y")


def test_gated_helpers_follow_each_gate():
    md = (
        "VERDICT: REQUEST_CHANGES\n"
        "- [BLOCKING] a.py:1 — broken\n"
        "- **[should]** b.py:2 — nicer\n"
        "- [NIT] c.py:3 — style\n"
    )
    assert rr.GATES == ("blocking", "should", "nit")
    assert rr.gated_severities("blocking") == {"BLOCKING"}
    assert rr.gated_severities("should") == {"BLOCKING", "SHOULD"}
    assert rr.gated_severities("nit") == {"BLOCKING", "SHOULD", "NIT"}
    assert rr.gated_only(md, "blocking") == rr.blocking_only(md)
    assert rr.gated_only(md, "should") == (
        "- [BLOCKING] a.py:1 — broken\n- [SHOULD] b.py:2 — nicer"
    )
    assert rr.gated_only(md, "nit").endswith("\n- [NIT] c.py:3 — style")
    should_only = "- [SHOULD] b.py:2 — nicer"
    nit_only = "- [NIT] c.py:3 — style"
    assert not rr.has_gated(should_only, "blocking")
    assert rr.has_gated(should_only, "blocking") == rr.has_blocking(should_only)
    assert rr.has_gated(should_only, "should") and rr.has_gated(should_only, "nit")
    assert not rr.has_gated(nit_only, "should") and rr.has_gated(nit_only, "nit")
    # A line the strict parser rejects never counts toward the gate.
    assert not rr.has_gated("- ***[SHOULD]** b.py:2 — nicer", "should")
    assert [rr.gate_label(g) for g in rr.GATES] == [
        "BLOCKING",
        "BLOCKING or SHOULD",
        "BLOCKING, SHOULD or NIT",
    ]


def test_compliance_table_extracts_between_markers():
    body = (
        "Summary\n\n<!-- autop-compliance -->\n| ID | Evidence | Status |\n"
        "| FR-001 | tests/test_w.py::test_create | PASS |\n<!-- /autop-compliance -->\nmore"
    )
    table = rr.compliance_table(body)
    assert table.startswith("| ID | Evidence | Status |")
    assert "FR-001" in table and "more" not in table
    assert rr.compliance_table("no table") == ""


@pytest.mark.parametrize("verdict", ["APPROVE", "REQUEST_CHANGES", "SKIPPED"])
def test_pre_review_marker_round_trips(verdict):
    m = rr.pre_review_marker(verdict, "a" * 40)
    assert m == f"<!-- autop-pre-review verdict={verdict} commit={'a' * 40} -->"
    assert rr.parse_pre_review_marker(f"x\n{m}\ny") == (verdict, "a" * 40)
    assert rr.parse_pre_review_marker("nothing") is None


def test_pre_review_marker_rejects_unknown_verdicts():
    marker = rr.pre_review_marker("UNKNOWN", "a" * 40)
    assert rr.parse_pre_review_marker(marker) is None


def test_spec_block_sections_and_placement():
    block = rr.spec_block(
        ref_line="Spec: o/r@" + "b" * 40 + ":specs/001-x/spec.md#user-story-1",
        story="### User Story 1 - X (Priority: P1)\nGiven… When… Then…",
        requirements="- **FR-001**: must",
        constitution="# Constitution\n- No secrets in logs",
        compliance="| FR-001 | test | PASS |",
    )
    assert block.startswith("=== SPEC ===")
    for heading in (
        "--- Constitution ---",
        "--- User story under review ---",
        "--- Functional requirements & success criteria ---",
        "--- Coder's compliance table (a CLAIM to verify, not evidence) ---",
    ):
        assert heading in block
    ctx = "PR #1 in o/r\n\ntitle\n\n=== DIFF ===\n+x"
    merged = rr.with_spec_block(ctx, block)
    assert merged.index("=== SPEC ===") < merged.index("=== DIFF ===")
    assert merged.endswith("=== DIFF ===\n+x")
    assert rr.with_spec_block("no diff marker", block).endswith(block)


def test_legacy_acceptance_and_block():
    body = "## Problem\np\n\n## Acceptance criteria\n- [ ] a\n- [ ] b\n\n## Links\nl"
    acc = rr.legacy_acceptance(body)
    assert acc.splitlines() == ["- [ ] a", "- [ ] b"]
    block = rr.spec_block(
        ref_line="",
        story="",
        requirements="",
        constitution="",
        compliance="",
        legacy_acceptance=acc,
    )
    assert "--- Acceptance criteria (issue body; no pinned spec) ---" in block
    assert "--- User story under review ---" not in block


def test_rubric_text_names_the_contract():
    for needle in (
        "VERDICT: APPROVE",
        "VERDICT: REQUEST_CHANGES",
        "[BLOCKING|SHOULD|NIT]",
        "REQUEST_CHANGES if and only if",
        "OUT-OF-SCOPE:",
        "APPROVE when no BLOCKING finding remains",
    ):
        assert needle in rr.RUBRIC


def test_rubric_limits_own_test_robustness():
    assert (
        "Robustness of the PR's own tests, checkers or scripts against hypothetical "
        "inputs that no spec scenario, FR or SC names is at most a SHOULD; a named "
        "scenario with no test stays BLOCKING."
    ) in rr.RUBRIC


def test_rubric_never_blocks_on_human_only_visual_evidence():
    # The Apps cannot upload inline PR attachments (no public API), so a
    # BLOCKING finding for one deadlocks the repair loop; the job's local
    # captures are the visual proof (control C41, C80).
    for needle in (
        "captured and inspected locally",
        "inline PR image attachment",
        "only a human can supply",
        "is never BLOCKING",
    ):
        assert needle in rr.RUBRIC


def test_rubric_trusts_githubs_documented_response_types():
    # atc#92 spent six rounds as each review found a narrower type confusion
    # in GitHub responses (`int(True)`, a non-string `repository_url`); those
    # are at most SHOULD, real outages and bad bodies stay in scope (C54).
    for needle in (
        "GitHub's documented API response shapes are trusted",
        "wrong JSON type",
        "is at most a SHOULD, even where the spec requires failing closed",
        "outages, error statuses, non-JSON bodies and absent fields stay in scope",
    ):
        assert needle in rr.RUBRIC


def test_clip_leaves_a_small_block_untouched():
    block = rr.spec_block(
        ref_line="Spec: o/r@" + "a" * 40 + ":specs/1-x/spec.md#user-story-1",
        story="### User Story 1",
        requirements="- **FR-001**: x",
        constitution="Principle I: small files.",
        compliance="| FR-001 | test_x | PASS |",
        max_bytes=24_000,
    )
    assert "truncated by the receiver" not in block
    assert "Principle I: small files." in block


def test_clip_truncates_an_oversized_constitution_with_a_marker():
    block = rr.spec_block(
        ref_line="",
        story="",
        requirements="",
        constitution="x" * 50_000,
        compliance="",
        max_bytes=2_000,
    )
    assert block.endswith("[… truncated by the receiver at 2000 bytes]")
    assert len(block.encode("utf-8")) <= 2_000


def test_clip_never_splits_a_multibyte_codepoint():
    # A cut landing mid-codepoint must back off, not emit replacement chars.
    clipped = rr.clip("é" * 100, 5)
    assert "\ufffd" not in clipped
    assert clipped.startswith("éé")


def test_clip_is_a_no_op_at_or_below_the_limit_and_when_disabled():
    assert rr.clip("abc", 3) == "abc"
    assert rr.clip("abc", 0) == "abc"
    assert rr.clip("", 10) == ""


def test_completion_claims_fix_reads_the_fixed_column():
    """The coder's per-finding table is the only evidence of what it changed:
    a row with a non-empty FIXED cell claims a commit; an all-DECLINED table
    claims none. Rows are read by column, never by keyword in prose."""
    declined = (
        "<!-- autop -->\n<!-- autop-review-complete -->\n\n"
        "| finding | FIXED | DECLINED(reason) |\n|---|---|---|\n"
        "| docs/x.md:1 — human review required |  | DECLINED — no defect (spec: none) |\n"
    )
    fixed = (
        "| finding | FIXED | DECLINED(reason) |\n| --- | --- | --- |\n"
        "| a.py:1 — bug | FIXED — see `29f8861` | |\n"
        "| a.py:9 — style |  | DECLINED — out of scope |\n"
    )
    assert rr.completion_claims_fix(declined) is False
    assert rr.completion_claims_fix(fixed) is True


def test_completion_claims_fix_is_none_without_a_parsable_table():
    """No table means no evidence either way; the caller must fail closed."""
    assert rr.completion_claims_fix("all done, pushed") is None
    assert rr.completion_claims_fix("") is None
    assert rr.completion_claims_fix("| finding | FIXED | DECLINED |\n|-|-|-|\n") is None


def test_completion_claims_fix_tolerates_model_written_table_shapes():
    """The table is model-written markdown: a dash or "n/a" in an unused cell,
    a bold or backticked header, a leading "#" column, swapped columns and an
    escaped pipe inside a finding are all common and must not move the verdict."""
    header = "| finding | FIXED | DECLINED(reason) |\n|---|---|---|\n"
    for placeholder in ("—", "-", "n/a", "no", "☐"):
        row = f"| a.py:1 — x | {placeholder} | DECLINED — spec none |\n"
        assert rr.completion_claims_fix(header + row) is False, placeholder
    assert rr.completion_claims_fix(header + "| a.py:1 | ✅ | |\n") is True
    bold = "| **Finding** | **Fixed** | **Declined (reason)** |\n|:--|:-:|--:|\n"
    assert rr.completion_claims_fix(bold + "| a.py:1 |  | DECLINED |\n") is False
    numbered = "| # | finding | FIXED | DECLINED(reason) |\n|---|---|---|---|\n"
    assert (
        rr.completion_claims_fix(numbered + "| 1 | a.py:1 |  | DECLINED |\n") is False
    )
    assert rr.completion_claims_fix(numbered + "| 1 | a.py:1 | FIXED | |\n") is True
    swapped = "| finding | DECLINED(reason) | FIXED |\n|---|---|---|\n"
    assert rr.completion_claims_fix(swapped + "| a.py:1 | DECLINED | |\n") is False
    assert rr.completion_claims_fix(swapped + "| a.py:1 |  | FIXED abc |\n") is True
    escaped = header + "| `a \\| b` — x |  | DECLINED |\n"
    assert rr.completion_claims_fix(escaped) is False


def test_completion_claims_fix_ignores_fences_and_finds_the_findings_table():
    fenced = "```\n| finding | FIXED | DECLINED(reason) |\n|---|---|---|\n| a | FIXED | |\n```\n"
    assert rr.completion_claims_fix(fenced) is None
    tilde_fenced = (
        "~~~markdown\n"
        "| finding | FIXED | DECLINED(reason) |\n"
        "|---|---|---|\n"
        "| a | FIXED | |\n"
        "~~~\n"
    )
    assert rr.completion_claims_fix(tilde_fenced) is None
    embedded_fence_prefix = (
        "~~~\n"
        "~~~markdown\n"
        "| finding | FIXED | DECLINED(reason) |\n"
        "|---|---|---|\n"
        "| a | FIXED | |\n"
        "~~~\n"
    )
    assert rr.completion_claims_fix(embedded_fence_prefix) is None
    two_tables = (
        "| gate | result |\n|---|---|\n| pytest | pass |\n\n"
        "| finding | FIXED | DECLINED(reason) |\n|---|---|---|\n| a.py:1 |  | DECLINED |\n"
    )
    assert rr.completion_claims_fix(two_tables) is False
    # A table with no FIXED column says nothing either way.
    assert (
        rr.completion_claims_fix("| finding | status |\n|---|---|\n| a | DECLINED |\n")
        is None
    )
    # An all-blank row is not evidence of a declined finding.
    assert (
        rr.completion_claims_fix(
            "| finding | FIXED | DECLINED |\n|---|---|---|\n| | | |\n"
        )
        is None
    )


def test_completion_requires_explicit_declines_for_every_forwarded_finding():
    findings = ["a.py:1 — first bug", "b.py:2 — second bug"]
    header = "| finding | FIXED | DECLINED(reason) |\n|---|---|---|\n"
    complete = (
        header
        + "| a.py:1 — first bug | | DECLINED — contradicted by spec FR-1 |\n"
        + "| b.py:2 — second bug | — | DECLINED: contradicted by spec FR-2 |\n"
    )
    assert rr.completion_declines_all(complete, findings)
    assert not rr.completion_declines_all(
        header + "| a.py:1 — first bug | | DECLINED — spec FR-1 |\n", findings
    )
    assert not rr.completion_declines_all(
        header
        + "| a.py:1 — first bug | | DECLINED — spec FR-1 |\n"
        + "| b.py:2 — second bug | | |\n",
        findings,
    )
    assert not rr.completion_declines_all(
        header + "| unrelated.py:9 — other | | DECLINED — spec FR-9 |\n", findings
    )
    fenced = (
        "~~~\n"
        "~~~markdown\n"
        + header
        + "| a.py:1 — first bug | | DECLINED — spec FR-1 |\n"
        + "| b.py:2 — second bug | | DECLINED — spec FR-2 |\n"
        + "~~~\n"
    )
    assert not rr.completion_declines_all(fenced, findings)


def test_completion_decline_matching_preserves_identifiers_and_unescapes_pipes():
    header = "| finding | FIXED | DECLINED(reason) |\n|---|---|---|\n"
    assert not rr.completion_declines_all(
        header + "| src/foobar.py:1 — bug | | DECLINED(spec: none) |\n",
        ["src/foo_bar.py:1 — bug"],
    )
    assert rr.completion_declines_all(
        header + "| a.py:1 — a \\| b | | DECLINED(spec: none) |\n",
        ["a.py:1 — a | b"],
    )


def test_pre_review_decline_reason_requires_the_strict_unfenced_block():
    from atc.flows import rubric as r

    assert r.pre_review_decline_reason("DECLINE:\nreason: Spec FR-1 allows it.") == (
        "Spec FR-1 allows it."
    )
    assert r.pre_review_decline_reason("DECLINE:\nreason:   ") is None
    assert r.pre_review_decline_reason("DECLINE:\nbecause FR-1") is None
    assert r.pre_review_decline_reason("```\nDECLINE:\nreason: x\n```") is None
    assert r.pre_review_decline_reason("I decline this.") is None
