"""`atc/redact.py`: the plane's second-line redaction of runner-supplied text.

Unit-level and database-free, so the module's 100% line and branch floor
(`coverage-floors.json`) does not depend on which store tests run. The 2026-10-03
coverage run left the depth cut-off and the non-JSON scalar fallback unrun.
"""

from __future__ import annotations

import pytest

from atc import redact as r

# Built from pieces so no scanner mistakes the fixtures for live credentials.
SECRETS = [
    "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2",
    "ghs_" + "x" * 36,
    "github_pat_" + "11ABCDEFG_" + "z" * 20,
    "sk-ant-" + "api03-" + "q" * 24,
    "sk-proj-" + "w" * 24,
    "AIza" + "S" * 35,
    "autop_runner_" + "r" * 24,
    "autop_enroll_" + "e" * 24,
    "eyJ" + "h" * 12 + "." + "p" * 12 + "." + "s" * 12,
    "-----BEGIN RSA PRIVATE KEY-----\nMIIE\n-----END RSA PRIVATE KEY-----",
]


@pytest.mark.parametrize("secret", SECRETS)
def test_every_credential_shape_is_redacted(secret):
    out = r.redact_text(f"before {secret} after")
    assert secret not in out
    assert out == f"before {r.MARK} after"


def test_unterminated_private_key_is_redacted_to_the_end():
    out = r.redact_text("log: -----BEGIN PRIVATE KEY-----\nMIIEvQIBADANBg")
    assert out == f"log: {r.MARK}"


def test_url_userinfo_and_authorization_header_values_are_redacted():
    out = r.redact_text(
        "clone https://bot:hunter2@github.com/acme/api\nAuthorization: Bearer abc.def"
    )
    assert "hunter2" not in out and "abc.def" not in out
    assert out == f"clone https://{r.MARK}@github.com/acme/api\nAuthorization: {r.MARK}"


def test_ordinary_text_is_unchanged():
    text = "pytest: 12 passed in 0.4s; see https://github.com/acme/api/pull/7"
    assert r.redact_text(text) == text


def test_long_text_is_truncated_before_matching():
    out = r.redact_text("a" * (r.MAX_STRING + 50))
    assert out == "a" * r.MAX_STRING + "…[truncated]"


def test_caller_budget_widens_the_truncation_bound():
    text = "b" * (r.MAX_STRING + 50)
    assert r.redact_text(text, max_len=len(text)) == text


def test_structures_are_redacted_recursively_keys_included():
    token = SECRETS[0]
    out = r.redact({token: [{"log": f"push with {token}"}, "ok"], "n": 3})
    assert out == {r.MARK: [{"log": f"push with {r.MARK}"}, "ok"], "n": 3}


def test_json_scalars_pass_through_untouched():
    assert r.redact([None, True, False, 0, 7, 1.5]) == [None, True, False, 0, 7, 1.5]


def test_non_json_values_are_stringified_then_redacted():
    """redact.py's final fallback: anything else becomes redacted text."""

    class Opaque:
        def __str__(self) -> str:
            return f"Opaque({SECRETS[1]})"

    assert r.redact(Opaque()) == f"Opaque({r.MARK})"
    assert r.redact((1, "two")) == "(1, 'two')"


def test_nesting_beyond_max_depth_is_cut_off():
    """redact.py's depth guard: a hostile payload cannot recurse without bound."""
    value: object = "leaf"
    for _ in range(r.MAX_DEPTH + 2):
        value = [value]
    out = r.redact(value)
    for _ in range(r.MAX_DEPTH + 1):
        (out,) = out
    assert out == "[truncated]"


def test_wide_structures_are_capped_at_max_items():
    assert len(r.redact(list(range(r.MAX_ITEMS + 10)))) == r.MAX_ITEMS
    wide = {f"k{i}": i for i in range(r.MAX_ITEMS + 10)}
    assert len(r.redact(wide)) == r.MAX_ITEMS
