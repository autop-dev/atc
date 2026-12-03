"""Closing keywords are read as GitHub reads them: code closes nothing."""

from atc.flows.review_context import closing_refs, closing_text

REPO = "autop-dev/landing"


def test_a_closing_keyword_in_an_inline_code_span_is_ignored():
    body = (
        "- Closes #32\n\n> Correction: an earlier revision carried an unrelated "
        "PR's body (`Closes #7`). That text described none of this diff."
    )
    assert closing_refs(body, "", REPO) == [32]


def test_a_closing_keyword_in_a_fenced_block_is_ignored():
    body = "Closes #3\n\n```md\nCloses #9\n```\n~~~\nfixes #10\n~~~\nResolves #4"
    assert closing_refs(body, "", REPO) == [3, 4]


def test_double_backtick_spans_and_unclosed_fences_are_code():
    assert closing_refs("``Closes #5`` and closes #6", "", REPO) == [6]
    assert closing_refs("Closes #1\n```\nCloses #2", "", REPO) == [1]


def test_only_code_references_fall_back_to_the_issue_branch():
    assert closing_refs("see `Closes #7`", "feat/issue-32", REPO) == [32]


def test_an_unmatched_backtick_is_not_code():
    assert closing_refs("a stray ` then Closes #8", "", REPO) == [8]


def test_plain_references_are_unchanged():
    body = "Closes #1, fixes autop-dev/landing#2, resolves other/repo#3"
    assert closing_refs(body, "", REPO) == [1, 2]
    assert closing_text("no code here") == "no code here"
