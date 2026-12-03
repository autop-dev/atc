"""The latest published runner version (control spec 028 US3).

The timer loop polls the package index (`ATC_RUNNER_INDEX_URL`, PyPI's JSON
API by default) on its first tick and then hourly, off the request path, and
caches `info.version` at platform scope in `plane_facts` under `KEY`. Only a
200 whose version is a dotted run of integers is stored: an unreachable or
slow index (10 s for the whole answer), another status, an unparsable body or a
pre-release keeps the previous value. The check logs its outcome, never the
body. The console compares each runner's build tag against the cached value.
"""

from __future__ import annotations

import datetime as dt
import json
import logging
import threading
import time
from typing import TYPE_CHECKING, Any

import httpx
from psycopg.types.json import Jsonb

from atc.store.runner_control import version_of

if TYPE_CHECKING:
    from atc.services import Services

log = logging.getLogger("atc.runner_releases")

KEY = "runner_release"
_VERSION_MAX = 64
_BODY_MAX = 8 * 1024 * 1024  # PyPI's JSON lists every release's files
_clock = time.monotonic


class RunnerReleases:
    def __init__(
        self,
        url: str,
        *,
        transport: httpx.BaseTransport | None = None,
        timeout: float = 10.0,
    ) -> None:
        self.url = url
        self.timeout = timeout
        self._client = httpx.Client(transport=transport, timeout=timeout)

    def fetch(self) -> str | None:
        """The index's version, or None (logged by outcome only)."""
        # The whole answer, from the request to its last byte, has `timeout`
        # seconds: the read runs on a worker and is abandoned at the
        # deadline, so a late header or terminating chunk is never stored
        # and no blocking read holds the timer loop past it. An abandoned
        # worker stops at its next chunk or read timeout.
        deadline = _clock() + self.timeout
        outcome: list[tuple[bytes | None, str | None]] = []
        worker = threading.Thread(
            target=lambda: outcome.append(self._read(deadline)),
            name="runner-release-check",
            daemon=True,
        )
        worker.start()
        worker.join(max(0.0, deadline - _clock()))
        if worker.is_alive():
            return _failed("slow")
        body, failure = outcome[0] if outcome else (None, "error")
        if failure is not None:
            return _failed(failure)
        try:
            version = json.loads(body)["info"]["version"]
        except (ValueError, KeyError, TypeError, RecursionError):
            return _failed("unparsable")
        if (
            not isinstance(version, str)
            or len(version) > _VERSION_MAX
            or version_of(version) != version
        ):
            return _failed("unparsable")
        log.info("runner release check: ok")
        return version

    def _read(self, deadline: float) -> tuple[bytes | None, str | None]:
        """The complete body, or None and the failure's kind."""
        body = bytearray()
        try:
            with self._client.stream("GET", self.url) as response:
                if response.status_code != 200:
                    return None, f"http {response.status_code}"
                # The per-read timeout restarts on every chunk: a trickling
                # or oversized answer is cut off as a whole.
                for chunk in response.iter_bytes():
                    body += chunk
                    if _clock() > deadline:
                        return None, "slow"
                    if len(body) > _BODY_MAX:
                        return None, "oversized"
        except (httpx.HTTPError, httpx.InvalidURL) as exc:
            return None, type(exc).__name__
        if _clock() > deadline:  # the terminating chunk came late
            return None, "slow"
        return bytes(body), None

    def latest(self, conn: Any) -> tuple[str | None, dt.datetime | None]:
        """The cached version and the time it was last checked."""
        row = conn.execute(
            "SELECT payload->>'version' AS version, updated_at FROM plane_facts "
            "WHERE key = %s",
            (KEY,),
        ).fetchone()
        return (row["version"], row["updated_at"]) if row else (None, None)

    def store(self, conn: Any, version: str) -> None:
        conn.execute(
            "INSERT INTO plane_facts (key, payload) VALUES (%s, %s) "
            "ON CONFLICT (key) DO UPDATE SET payload = EXCLUDED.payload, "
            "updated_at = CURRENT_TIMESTAMP",
            (KEY, Jsonb({"version": version})),
        )

    def poll(self, svc: Services) -> str | None:
        version = self.fetch()
        if version is not None:
            with svc.database().transaction() as conn:
                self.store(conn, version)
        return version

    def close(self) -> None:
        self._client.close()


def _failed(kind: str) -> None:
    log.warning("runner release check: failed %s", kind)
    return None
