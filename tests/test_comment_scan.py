"""Markdown fence boundaries for unified comment recognition (FR-004)."""

import pytest

from atc.flows import comment_intake


@pytest.mark.parametrize("fence", ["~~~", "```"])
@pytest.mark.parametrize("indent", [0, 1, 2, 3, 4])
def test_closing_fence_indentation_controls_role_visibility(fence, indent):
    instruction = f"help\n{fence}\n{' ' * indent}{fence}\n@autop-coder fix"

    assert comment_intake.scan(f"@autop {instruction}") == (instruction, indent <= 3)


@pytest.mark.parametrize("fence", ["~~~", "```"])
def test_indented_fence_does_not_hide_role_after_real_close(fence):
    instruction = f"help\n{fence}\n    {fence}\n{fence}\n@autop-coder fix"

    assert comment_intake.scan(f"@autop {instruction}") == (instruction, True)
