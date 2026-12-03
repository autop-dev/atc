"""The coder request matcher (D98): `@autop-coder` anywhere, or the `/autop`
command at the very start of a comment.

GitHub Apps cannot be @-autocompleted, so a comment that starts with
`/autop` is the same request as a mention on every surface. Only the start
of the body counts (blank lines and up to three spaces of indent before it,
as Markdown allows a paragraph): mid-line text, code, and quoted replies
never trigger.
"""

from __future__ import annotations

import pytest

from atc.flows.issue_mention import coder_pattern

CODER = "autop-coder[bot]"


def requested(body: str) -> bool:
    return bool(coder_pattern(CODER).search(body))


@pytest.mark.parametrize(
    "body",
    [
        "/autop rename this helper",
        "/AUTOP rename this helper",
        "/Autop\nplease rename this helper",
        "/autop\trename",
        "/autop",
        "   /autop rename",
        "\n\n  /autop rename",
        # The mention keeps working, anywhere in the body (unchanged).
        "@autop-coder rename",
        "please ask @Autop-Coder to rename",
    ],
)
def test_a_command_or_a_mention_is_a_coder_request(body):
    assert requested(body)


@pytest.mark.parametrize(
    "body",
    [
        "please /autop rename",  # mid-line
        "first line\n/autop rename",  # not the comment's start
        "`/autop rename`",  # inline code
        "```\n/autop rename\n```",  # code fence
        "    /autop rename",  # an indented Markdown code block
        "\t/autop rename",
        "> /autop rename",  # quoted reply
        ">/autop rename",
        "/autopilot run",
        "/autoplay",
        "/autop-coder rename",
        "/autop.",
        "/autop:",
        "autop rename",
        "//autop rename",
        "\\/autop rename",
        "@autop-coder-bot rename",  # the mention's own boundary, unchanged
    ],
)
def test_anything_else_is_not(body):
    assert not requested(body)
