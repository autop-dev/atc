"""Opaque sessions, CSRF tokens, and the Origin policy (FR-002, FR-039).

* The cookie value is 32 random bytes; PostgreSQL stores only its SHA-256, so a
  database dump cannot be replayed as a session.
* Cookie: host-only on the API host (no Domain attribute), `Secure; HttpOnly;
  SameSite=Lax; Path=/`, and the `__Host-` prefix whenever the plane is served
  over HTTPS, which makes the browser itself refuse a Domain-scoped or
  non-Secure overwrite. `app.autop.dev` → `api.autop.dev` is same-site, so the
  cookie rides on the console's credentialed `fetch`.
* CSRF token = HMAC-SHA256(session secret, session token). Nothing to store,
  it dies with the session, and the console can fetch it (`GET /api/v1/me`)
  after a reload without the plane ever exposing the session token itself.
* Mutations additionally require an `Origin` in the trusted list; a missing
  Origin is a rejection, not a pass.
"""

from __future__ import annotations

import hashlib
import hmac
import secrets

from atc.settings import Settings

SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
OAUTH_STATE_TTL = 600


def new_token() -> str:
    return secrets.token_urlsafe(32)


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def _secure(settings: Settings) -> bool:
    return settings.public_url.startswith("https://")


def session_cookie_name(settings: Settings) -> str:
    return "__Host-atc_session" if _secure(settings) else "atc_session"


def oauth_cookie_name(settings: Settings) -> str:
    return "__Host-atc_oauth" if _secure(settings) else "atc_oauth"


def cookie_kwargs(settings: Settings, max_age: int) -> dict:
    return {
        "max_age": max_age,
        "httponly": True,
        "secure": _secure(settings),
        "samesite": "lax",
        "path": "/",
    }


def delete_cookie_kwargs(settings: Settings) -> dict:
    kwargs = cookie_kwargs(settings, 0)
    del kwargs["max_age"]
    return kwargs


def csrf_token(settings: Settings, session_token: str) -> str:
    if not settings.session_secret:
        raise RuntimeError("ATC_SESSION_SECRET is not configured")
    return hmac.new(
        settings.session_secret.encode(),
        b"csrf:" + session_token.encode(),
        hashlib.sha256,
    ).hexdigest()


def csrf_valid(settings: Settings, session_token: str, presented: str | None) -> bool:
    if not presented or not settings.session_secret:
        return False
    return hmac.compare_digest(csrf_token(settings, session_token), presented)


def origin_trusted(settings: Settings, origin: str | None) -> bool:
    return bool(origin) and origin.rstrip("/") in settings.trusted_origins


def safe_return_path(value: str | None) -> str:
    """A console-relative path, or '/'. Blocks open redirects: only a single
    leading slash, no scheme, no backslash tricks."""
    if not value or not value.startswith("/") or value.startswith("//"):
        return "/"
    if "\\" in value or any(ch in value for ch in "\r\n\t"):
        return "/"
    return value[:512]
