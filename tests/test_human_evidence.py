import pytest

from atc.human_evidence import has_human_evidence

EVIDENCE = """## Human intervention
- Action: Workspace owner accepts the vendor invitation.
- Why automation cannot: Acceptance requires the owner's interactive identity.
- Evidence: Vendor setup instructions require the invited owner to accept.
- Resume when: The vendor reports the workspace membership as active.
"""


def test_concrete_manual_action_is_accepted():
    assert has_human_evidence(EVIDENCE)


@pytest.mark.parametrize(
    "body",
    [
        "Blocked-by: acme/web#1313",
        "## ",
        """## Human intervention
Waiting for CI""",
        EVIDENCE.replace("- Evidence:", "- Notes:"),
        EVIDENCE.replace(
            "- Action: Workspace owner accepts the vendor invitation.", "- Action: TBD"
        ),
        EVIDENCE.replace(
            "- Resume when: The vendor reports the workspace membership as active.",
            "- Resume when: <completion>",
        ),
        EVIDENCE + EVIDENCE,
        EVIDENCE.replace("- Evidence:", "## Other\n- Evidence:"),
    ],
)
def test_missing_or_placeholder_evidence_is_refused(body):
    assert not has_human_evidence(body)


def test_non_english_explanations_are_accepted():
    body = "## Human intervention\n" + "\n".join(
        f"- {field}: მფლობელი ადასტურებს წვდომას"
        for field in ("Action", "Why automation cannot", "Evidence", "Resume when")
    )
    assert has_human_evidence(body)
