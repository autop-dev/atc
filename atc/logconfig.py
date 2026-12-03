"""Structured JSON logging for the deployed plane (phase 6).

One JSON object per line on stdout, collected by `docker compose logs` and
rotated by the Docker log driver (deploy/compose.yml). `atc.serve` hands
`LOGGING` to uvicorn, so the plane's own loggers (`atc.*`: the lease sweep,
the scheduler, plane actions, intake) are emitted at INFO — under uvicorn's
default configuration they were silently dropped (phase-2 follow-up).

What a line may never carry (SC-004, D25): a secret, a token, a query
string, or a full payload. The formatter enforces that as a last line of
defence, after every call site already logs names and counts only:

* the message and any traceback pass through `atc.redact.redact_text`
  (GitHub/provider/Autop token shapes, JWTs, PEM keys, URL userinfo,
  Authorization values);
* every URL loses its query string and fragment (`?…` → `?[query]`): an OAuth
  callback's `code`/`state`, a signed URL, or a token parameter cannot survive
  even if a library logs the URL it requested;
* a message is capped at `MAX_MESSAGE` characters and a traceback at
  `MAX_TRACE`, so an exception carrying a payload cannot dump it.

Third-party loggers stay at WARNING: `httpx` logs every request URL at INFO,
and uvicorn's access log is disabled outright (its line includes the query
string — D25; Caddy writes the access log with the query removed).
"""

from __future__ import annotations

import datetime as dt
import json
import logging
import re
from typing import Any

from atc.redact import redact_text

MAX_MESSAGE = 2_000
MAX_TRACE = 4_000

# scheme://host/path?query#fragment → keep scheme://host/path only.
_URL_QUERY = re.compile(r"(\b[a-zA-Z][a-zA-Z0-9+.-]*://[^\s?#\"'<>]*)[?#][^\s\"'<>]*")
# A bare path with a query (as uvicorn/starlette would print a request line).
_PATH_QUERY = re.compile(r"(?<![\w/:])(/[\w./-]*)\?[^\s\"'<>]*")


def scrub(text: str, limit: int) -> str:
    """Redact credential shapes, drop query strings, bound the length."""
    text = _URL_QUERY.sub(r"\1?[query]", text)
    text = _PATH_QUERY.sub(r"\1?[query]", text)
    text = redact_text(text)
    if len(text) > limit:
        text = text[:limit] + "…[truncated]"
    return text


class JsonFormatter(logging.Formatter):
    """`{"ts", "level", "logger", "msg"[, "exc"]}` — nothing else.

    Deliberately ignores `extra=` fields: an arbitrary attribute is the easy
    way for a payload to reach a log line, so there is no such path."""

    def format(self, record: logging.LogRecord) -> str:
        try:
            message = record.getMessage()
        except Exception:  # noqa: BLE001 — a bad %-format must not lose the line
            message = str(record.msg)
        entry: dict[str, Any] = {
            "ts": dt.datetime.fromtimestamp(record.created, dt.UTC).isoformat(
                timespec="milliseconds"
            ),
            "level": record.levelname,
            "logger": record.name,
            "msg": scrub(message, MAX_MESSAGE),
        }
        if record.exc_info:
            entry["exc"] = scrub(self.formatException(record.exc_info), MAX_TRACE)
        return json.dumps(entry, ensure_ascii=False)


LOGGING: dict[str, Any] = {
    "version": 1,
    "disable_existing_loggers": False,
    "formatters": {"json": {"()": "atc.logconfig.JsonFormatter"}},
    "handlers": {
        "stdout": {
            "class": "logging.StreamHandler",
            "formatter": "json",
            "stream": "ext://sys.stdout",
        }
    },
    "root": {"level": "WARNING", "handlers": ["stdout"]},
    "loggers": {
        "atc": {"level": "INFO", "handlers": [], "propagate": True},
        "uvicorn": {"level": "INFO", "handlers": [], "propagate": True},
        "uvicorn.error": {"level": "INFO", "handlers": [], "propagate": True},
        # Off: the access line carries the query string (D25).
        "uvicorn.access": {"level": "CRITICAL", "handlers": [], "propagate": False},
        "httpx": {"level": "WARNING", "handlers": [], "propagate": True},
        "httpcore": {"level": "WARNING", "handlers": [], "propagate": True},
    },
}
