"""Provider circuits in PostgreSQL (the core's provider-circuits.json).

Ported from dispatcher.py @48839d0 `_open_provider_circuit` (10591) and
`_provider_circuit` (10572). One row per (workspace, route identity, project):
the core keyed its file by `project:route`, and a tenant's quota exhaustion
must never cool down another tenant's routes.

* Open: the cooldown ends at the runtime's reset time when it supplied a valid
  one, else after `cooldown_seconds` (the core's 900 s default); either way it
  is clamped to [now, now + 24 h] — a bad timestamp must not pin jobs forever.
  Only an exhaustion reported with fallbacks configured opens a circuit
  (`circuits_enabled`, as in the core).
* Read: circuits whose cooldown has not passed by *database* time (D7).
  Expired rows are pruned when a circuit opens, bounding the table the way
  the core bounded its file.

Functions take the caller's connection: opening a circuit commits with the
runner events that reported the exhaustion.
"""

from __future__ import annotations

import math
import re
from collections.abc import Iterable, Mapping
from typing import Any

from psycopg.types.json import Jsonb

REASONS = frozenset({"rate_limit", "usage_cap", "quota", "credit", "capacity"})
_IDENTITY = re.compile(r"^[a-z0-9_-]{1,32}(?::[a-z0-9_-]{1,32})?$")
MAX_COOLDOWN_SECONDS = 86_400


def _retry_at(value: Any) -> float | None:
    try:
        stamp = float(value)
    except (TypeError, ValueError):
        return None
    return stamp if math.isfinite(stamp) and stamp > 0 else None


def open_circuit(
    conn: Any,
    workspace_id: str,
    project_id: str,
    identity: str,
    reason: str,
    *,
    retry_at: Any,
    cooldown_seconds: int,
) -> bool:
    """Open (or re-open) one circuit. False for a malformed report."""
    if not _IDENTITY.fullmatch(identity or "") or reason not in REASONS:
        return False
    conn.execute(
        "DELETE FROM provider_circuits WHERE workspace_id = %s "
        "AND cooldown_until <= CURRENT_TIMESTAMP",
        (workspace_id,),
    )
    conn.execute(
        """
        INSERT INTO provider_circuits (
            workspace_id, provider, circuit_key, state, cooldown_until, evidence
        ) VALUES (
            %s, %s, %s, 'open',
            LEAST(
                GREATEST(
                    COALESCE(to_timestamp(%s::double precision),
                             CURRENT_TIMESTAMP + (%s * INTERVAL '1 second')),
                    CURRENT_TIMESTAMP),
                CURRENT_TIMESTAMP + (%s * INTERVAL '1 second')),
            %s)
        ON CONFLICT (workspace_id, provider, circuit_key) DO UPDATE
        SET state = 'open', cooldown_until = EXCLUDED.cooldown_until,
            evidence = EXCLUDED.evidence
        """,
        (
            workspace_id,
            identity,
            str(project_id),
            _retry_at(retry_at),
            max(0, int(cooldown_seconds)),
            MAX_COOLDOWN_SECONDS,
            Jsonb({"reason": reason}),
        ),
    )
    return True


def open_from_detail(
    conn: Any,
    workspace_id: str,
    project_id: str,
    detail: Mapping[str, Any],
    *,
    cooldown_seconds: int,
) -> int:
    """Open the circuit a runner's `provider_exhausted` telemetry reports.

    The runner sends the cumulative list on every exhaustion, so the newest
    entry is the one this event is about; older entries were opened by the
    events that first carried them."""
    reports = detail.get("provider_exhausted")
    if not isinstance(reports, list) or not reports:
        return 0
    newest = reports[-1]
    if not isinstance(newest, Mapping) or newest.get("circuits_enabled") is not True:
        return 0
    return int(
        open_circuit(
            conn,
            workspace_id,
            project_id,
            str(newest.get("route") or ""),
            str(newest.get("reason") or ""),
            retry_at=newest.get("provider_retry_at"),
            cooldown_seconds=cooldown_seconds,
        )
    )


def open_identities(conn: Any, workspace_id: str, project_id: str) -> list[str]:
    rows = conn.execute(
        "SELECT provider FROM provider_circuits WHERE workspace_id = %s "
        "AND circuit_key = %s AND state = 'open' "
        "AND cooldown_until > CURRENT_TIMESTAMP ORDER BY provider",
        (workspace_id, str(project_id)),
    ).fetchall()
    return [str(r["provider"]) for r in rows]


def circuits(conn: Any, workspace_id: str) -> Iterable[dict[str, Any]]:
    """Open circuits of a workspace, for the console."""
    rows = conn.execute(
        "SELECT provider, circuit_key, cooldown_until, evidence "
        "FROM provider_circuits WHERE workspace_id = %s "
        "AND cooldown_until > CURRENT_TIMESTAMP ORDER BY cooldown_until",
        (workspace_id,),
    ).fetchall()
    return [dict(r) for r in rows]
