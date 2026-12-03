"""Second-line redaction of runner-supplied text before it is persisted.

The runner redacts at the source (it knows its own environment); the plane
redacts again because it stores and serves what it receives, and a single
missed pattern on one runner must not become a stored, streamed secret
(FR-014, FR-023, SC-004). Patterns are the credential shapes this product can
plausibly see: GitHub tokens of every prefix, provider API keys, JWTs, private
keys, and credentials embedded in URLs. Bounded: long strings are truncated and
deep structures cut off, so a hostile payload cannot make redaction expensive.
"""

from __future__ import annotations

import re
from typing import Any

MARK = "[redacted]"
MAX_STRING = 8_192
MAX_DEPTH = 6
MAX_ITEMS = 200

_PATTERNS = [
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}\b"),  # GitHub classic/App/user tokens
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}\b"),  # fine-grained PAT
    re.compile(r"\bsk-ant-[A-Za-z0-9_-]{20,}"),  # Anthropic
    re.compile(r"\bsk-(?:proj-)?[A-Za-z0-9_-]{20,}"),  # OpenAI-style
    re.compile(r"\bAIza[0-9A-Za-z_-]{30,}\b"),  # Google API key
    re.compile(r"\bautop_(?:runner|enroll)_[A-Za-z0-9_-]{20,}"),  # our own
    re.compile(
        r"\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}"
    ),  # JWT
    re.compile(
        r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?(?:-----END [A-Z ]*PRIVATE KEY-----|$)",
        re.DOTALL,
    ),
    re.compile(r"(?<=://)[^/\s:@]+:[^/\s@]+(?=@)"),  # user:password@ in URLs
    re.compile(r"(?i)(?<=authorization: )(?:bearer|token|basic) \S+"),
]


def redact_text(value: str, *, max_len: int = MAX_STRING) -> str:
    # `max_len` bounds the regex work. A caller with its own, larger byte
    # budget (the 12,000-byte partial review output, core 99ef7f8) passes it
    # and clips afterwards.
    if len(value) > max_len:
        value = value[:max_len] + "…[truncated]"
    for pattern in _PATTERNS:
        value = pattern.sub(MARK, value)
    return value


def redact(value: Any, depth: int = 0) -> Any:
    """Redact every string in a JSON-like structure (keys included)."""
    if depth > MAX_DEPTH:
        return "[truncated]"
    if isinstance(value, str):
        return redact_text(value)
    if isinstance(value, dict):
        items = list(value.items())[:MAX_ITEMS]
        return {redact_text(str(k)): redact(v, depth + 1) for k, v in items}
    if isinstance(value, list):
        return [redact(v, depth + 1) for v in value[:MAX_ITEMS]]
    if value is None or isinstance(value, bool | int | float):
        return value
    return redact_text(str(value))
