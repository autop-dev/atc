"""Webhook signature verification (FR-004).

Ported from the core's per-project HMAC gate (`app.py`), now keyed per App:
each of the three Apps has its own webhook secret and its own route, and a
delivery is verified against *that* App's secret before a single byte of the
body is parsed. Only `X-Hub-Signature-256` is accepted; the legacy SHA-1
header is ignored even if present.
"""

from __future__ import annotations

import hashlib
import hmac

# GitHub caps webhook payloads at 25 MB; anything larger is not from GitHub.
MAX_BODY_BYTES = 25 * 1024 * 1024


def signature_valid(secret: str, body: bytes, header: str | None) -> bool:
    if not secret or not header or not header.startswith("sha256="):
        return False
    expected = "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, header)
