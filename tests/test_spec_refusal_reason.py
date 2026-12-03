"""Bounded, redacted diagnostics for pre-implementation refusals."""

import pytest

from atc.flows.outcomes_implement import spec_refusal_reason


@pytest.mark.parametrize(
    ("packet", "run", "expected"),
    [
        ({"spec_error": "invalid input"}, {"result": "generic"}, "invalid input"),
        ({}, {"result": "issue body unreadable"}, "issue body unreadable"),
        ({"spec_error": "  "}, {"headline": "staging refused"}, "staging refused"),
        ({"spec_error": {}}, {"result": [], "headline": "cause"}, "cause"),
    ],
)
def test_diagnostic_precedence(packet, run, expected):
    assert spec_refusal_reason(packet, run) == expected


def test_missing_cause_does_not_claim_a_fetch_failure():
    reason = spec_refusal_reason({}, {})
    assert "no detailed cause was reported" in reason
    assert "fetch" not in reason


def test_cause_is_redacted_and_bounded():
    token = "ghs_" + "A" * 36
    reason = spec_refusal_reason({"spec_error": token + " " + "x" * 2000}, {})
    assert token not in reason and "[redacted]" in reason
    assert len(reason) <= 1012 and reason.endswith("…[truncated]")
