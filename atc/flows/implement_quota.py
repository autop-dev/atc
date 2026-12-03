"""C64: a known provider quota refusal delays an issue, without blaming it.

Use the existing runtime-owned reset field and workspace-scoped retry store.
The final run alone supplies the cause: an earlier exhausted fallback must
not hide a later code failure. Route changes release the delay immediately.

2026-10-19: a provider refusing for capacity ("Selected model is at
capacity", "overloaded", HTTP 429) names no reset time, so three such
implement runs on web#190 were charged as unclassified failures and two
pre-review repairs on web#224 spent the per-head attempts. The runtime-owned
evidence (terminal reason, structured errors, stderr tail — never the
agent's prose) now counts as a quota refusal with a fixed cooldown, for
implement and for pre-review alike.
"""

from __future__ import annotations

import math
import re
from collections.abc import Mapping
from typing import Any

from atc.store import counters

NOTE = "implementation waiting for provider quota reset"
MAX_DELAY = 86_400
# The runner's `_PROVIDER_EXHAUSTION_PATTERNS` capacity and rate-limit
# entries, on the same runtime-owned fields; the same exclusions keep a
# login, context or timeout failure from passing as capacity.
_CAPACITY = re.compile(
    r"\b(?:at capacity|overloaded|capacity(?:\s+exhausted)?|temporarily unavailable|"
    r"rate[ -]?limit(?:ed)?|too many requests|http.?429)\b",
    re.IGNORECASE,
)
_NOT_PROVIDER = re.compile(
    r"\b(?:invalid|expired|unauthori[sz]ed|forbidden|permission|credential|api key|"
    r"max.?turns|context|timeout|malformed)\b",
    re.IGNORECASE,
)
CAPACITY_COOLDOWN = 900
_KINDS = ("", "success", "error_during_execution")


def capacity_refusal(run: Mapping[str, Any] | None) -> bool:
    """Runtime-owned evidence that the provider refused for capacity, with no
    reset time to honour. `result` is the agent's prose and never read."""
    if not isinstance(run, Mapping) or run.get("ok"):
        return False
    if run.get("subtype", "") not in _KINDS or run.get("pr") or run.get("pushed"):
        return False
    pieces = [
        run.get("terminal_reason"),
        *(run.get("errors") or ()),
        run.get("stderr_tail"),
    ]
    evidence = "\n".join(str(piece) for piece in pieces if piece)[-6000:]
    if not evidence or _NOT_PROVIDER.search(evidence):
        return False
    return bool(_CAPACITY.search(evidence))


def retry_at(run: Mapping[str, Any]) -> float | None:
    if run.get("ok") or run.get("subtype", "") not in _KINDS:
        return None
    value = run.get("provider_retry_at")
    if isinstance(value, bool):
        return None
    try:
        timestamp = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return timestamp if math.isfinite(timestamp) and timestamp > 0 else None


def _key(job: Any) -> str:
    prefix = "impl" if getattr(job, "kind", "implement") == "implement" else job.kind
    return f"{prefix}:{job.repo}#{job.number}:provider-quota"


def _route(job: Any) -> dict:
    # Claim injects open_circuits; it is changing availability, not a route
    # configuration edit, and must not accidentally lift the cooldown.
    return {
        k: v for k, v in (job.packet.get("route") or {}).items() if k != "open_circuits"
    }


def record(conn: Any, job: Any, run: Mapping[str, Any]) -> bool:
    timestamp = retry_at(run)
    if job.packet.get("recover") or run.get("pr"):
        return False
    if timestamp is None:
        if not capacity_refusal(run):
            return False
        cooldown = CAPACITY_COOLDOWN
    else:
        now = float(
            conn.execute(
                "SELECT EXTRACT(EPOCH FROM CURRENT_TIMESTAMP) AS now"
            ).fetchone()["now"]
        )
        cooldown = max(60, min(MAX_DELAY, math.ceil(timestamp - now)))
    counters.set_evidence(
        conn,
        job.workspace_id,
        job.project_id,
        _key(job),
        {"route": _route(job)},
        cooldown_seconds=cooldown,
    )
    return True


def held(conn: Any, job: Any) -> bool:
    if job.packet.get("recover"):
        return False
    ws, pid, key = job.workspace_id, job.project_id, _key(job)
    return counters.cooling_down(conn, ws, pid, key) and counters.evidence(
        conn, ws, pid, key
    ).get("route") == _route(job)
