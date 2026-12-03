"""`atc/auth/sessions.py`: tokens, cookie policy, CSRF and Origin checks.

Database-free unit tests, so the module's 100% line and branch floor
(`coverage-floors.json`) holds without the store suite. The 2026-10-03 coverage
run left `csrf_token`'s refusal without a session secret unrun.
"""

from __future__ import annotations

import hashlib

import pytest

from atc.auth import sessions as s
from atc.settings import Settings

HTTPS = {
    "ATC_PUBLIC_URL": "https://api.example.test",
    "ATC_WEB_ORIGIN": "https://app.example.test/",
    "ATC_SESSION_SECRET": "test-session-secret",
}


def _settings(**env: str) -> Settings:
    return Settings.from_env({**HTTPS, **env})


def test_tokens_are_random_and_stored_only_as_sha256():
    a, b = s.new_token(), s.new_token()
    assert a != b and len(a) >= 43
    assert s.token_hash(a) == hashlib.sha256(a.encode()).hexdigest()


def test_https_plane_uses_host_prefixed_secure_cookies():
    settings = _settings()
    assert s.session_cookie_name(settings) == "__Host-atc_session"
    assert s.oauth_cookie_name(settings) == "__Host-atc_oauth"
    assert s.cookie_kwargs(settings, 60) == {
        "max_age": 60,
        "httponly": True,
        "secure": True,
        "samesite": "lax",
        "path": "/",
    }


def test_http_plane_drops_the_host_prefix_and_secure_flag():
    settings = _settings(ATC_PUBLIC_URL="http://127.0.0.1:8000")
    assert s.session_cookie_name(settings) == "atc_session"
    assert s.oauth_cookie_name(settings) == "atc_oauth"
    assert s.cookie_kwargs(settings, 60)["secure"] is False


def test_csrf_token_is_bound_to_the_session_and_the_secret():
    settings = _settings()
    token = s.csrf_token(settings, "session-a")
    assert token == s.csrf_token(settings, "session-a")
    assert token != s.csrf_token(settings, "session-b")
    assert token != s.csrf_token(_settings(ATC_SESSION_SECRET="other"), "session-a")
    assert s.csrf_valid(settings, "session-a", token)
    assert not s.csrf_valid(settings, "session-b", token)


@pytest.mark.parametrize("presented", [None, ""])
def test_csrf_missing_header_is_invalid(presented):
    assert not s.csrf_valid(_settings(), "session-a", presented)


def test_csrf_without_a_session_secret_fails_closed():
    """sessions.py `csrf_token`'s RuntimeError: no secret, no token to compare."""
    settings = _settings(ATC_SESSION_SECRET="")
    with pytest.raises(RuntimeError, match="ATC_SESSION_SECRET is not configured"):
        s.csrf_token(settings, "session-a")
    assert not s.csrf_valid(settings, "session-a", "any-presented-token")


@pytest.mark.parametrize(
    ("origin", "trusted"),
    [
        ("https://app.example.test", True),
        ("https://app.example.test/", True),
        ("https://api.example.test", True),
        ("https://evil.example.test", False),
        ("null", False),
        ("", False),
        (None, False),
    ],
)
def test_only_listed_origins_are_trusted(origin, trusted):
    assert s.origin_trusted(_settings(), origin) is trusted


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("/projects/1?tab=jobs", "/projects/1?tab=jobs"),
        (None, "/"),
        ("", "/"),
        ("https://evil.test/", "/"),
        ("//evil.test/", "/"),
        ("/\\evil.test", "/"),
        ("/ok\r\nSet-Cookie: x=1", "/"),
        ("/ok\tx", "/"),
        ("/" + "a" * 600, "/" + "a" * 511),
    ],
)
def test_return_path_only_allows_console_relative_paths(value, expected):
    assert s.safe_return_path(value) == expected
