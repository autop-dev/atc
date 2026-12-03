"""A runner's provider login state and its escalation (spec 029 US1).

From protocol 18 a runner registers with `runtime_auth`: per configured
runtime the state of its last login probe (`ok`, `failed`, `inconclusive`),
the time of the check and one line of detail. `normalise` keeps only known
runtimes and states, redacts and cuts the line with the plane's own redaction
and stamps the times; the store keeps the result beside the capability
(`runner_capabilities.inventory.runtime_auth`). A failed runtime is absent
from the capability's `runtimes`; a runner left with none and a failed login
claims nothing, not even a runtime-less job (`LeaseStore.claim_next`).

`apply` mirrors the state into `escalations` in the registration's
transaction: one open row per (runner, runtime) while the login fails, in
the `incidents.record` upsert shape (`project_id` NULL, a repeat count),
resolved by the next `ok` report, each transition with one audit event.
`inconclusive` leaves the row as it is. The detail is never logged.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import Any

from psycopg.types.json import Jsonb

from atc.redact import redact_text
from atc.store import runners  # call-time use: runners imports this module

REASON = "runner-provider-auth"
STATES = frozenset({"ok", "failed", "inconclusive"})
DETAIL_MAX = 300
MAX_ENTRIES = 10

Audit = Callable[[str, dict[str, Any]], None]


def scope(runner_id: str, runtime: str) -> str:
    return f"runner:{runner_id}/runtime:{runtime}"


def previous(
    conn: Any, workspace_id: str, runner_id: str, stored: Mapping[str, Any]
) -> dict[str, Any]:
    """The stored states, with the first-seen time of each runtime whose
    escalation is still open: a report that omitted the states cleared the
    inventory but not the failure."""
    merged = {k: dict(v) for k, v in stored.items() if isinstance(v, Mapping)}
    rows = conn.execute(
        "SELECT evidence FROM escalations WHERE workspace_id = %s AND reason = %s "
        "AND status = 'open' AND scope = ANY(%s)",
        (workspace_id, REASON, [scope(runner_id, r) for r in runners.RUNTIMES]),
    ).fetchall()
    for row in rows:
        evidence = row["evidence"] or {}
        since = evidence.get("failed_since")
        if since and evidence.get("runtime") in runners.RUNTIMES:
            merged.setdefault(evidence["runtime"], {})["failed_since"] = since
    return merged


def normalise(
    raw: Mapping[str, Any] | None, previous: Mapping[str, Any], now: str
) -> dict[str, dict[str, Any]]:
    """The stored login states: `{}` when the runner reported none."""
    if not raw:
        return {}
    states: dict[str, dict[str, Any]] = {}
    for runtime, entry in raw.items():
        if len(states) >= MAX_ENTRIES:
            break
        if runtime not in runners.RUNTIMES or not isinstance(entry, Mapping):
            continue
        state = entry.get("state")
        if state not in STATES:
            continue
        # Redacted before the cut, so a cut can never split a secret out of
        # a pattern's reach.
        detail = redact_text(str(entry.get("detail") or ""))[:DETAIL_MAX]
        checked_at = entry.get("checked_at")
        before = previous.get(runtime) or {}
        # The first-seen time of a failure lasts until a conclusive pass: an
        # inconclusive check in between neither ends nor restarts it.
        failed_since = None
        if state != "ok":
            failed_since = before.get("failed_since") or (
                now if state == "failed" else None
            )
        states[runtime] = {
            "state": state,
            "checked_at": redact_text(str(checked_at))[:40] if checked_at else None,
            "detail": detail,
            "reported_at": now,
            "failed_since": failed_since,
        }
    return states


def apply(
    conn: Any,
    workspace_id: str,
    runner_id: str,
    runner_name: str,
    states: Mapping[str, Mapping[str, Any]],
    *,
    audit: Audit,
) -> None:
    """Open, count or resolve each runtime's escalation in the caller's
    transaction."""
    for runtime, entry in sorted(states.items()):
        who = {"runner_id": runner_id, "runner_name": runner_name, "runtime": runtime}
        if entry["state"] == "failed":
            evidence = {"reason": entry["detail"], **who, "count": 1}
            evidence["failed_since"] = entry["failed_since"]
            row = conn.execute(
                """
                INSERT INTO escalations (workspace_id, scope, reason, status,
                                         evidence, project_id)
                VALUES (%s, %s, %s, 'open', %s, NULL)
                ON CONFLICT (workspace_id, scope, reason) DO UPDATE
                SET evidence = EXCLUDED.evidence || jsonb_build_object(
                        'count',
                        CASE WHEN escalations.status = 'open'
                             THEN COALESCE((escalations.evidence->>'count')::int, 1)
                                  + 1
                             ELSE 1 END),
                    status = 'open',
                    resolved_at = NULL,
                    created_at = CASE WHEN escalations.status = 'open'
                                      THEN escalations.created_at
                                      ELSE CURRENT_TIMESTAMP END
                RETURNING (evidence->>'count')::int AS count
                """,
                (workspace_id, scope(runner_id, runtime), REASON, Jsonb(evidence)),
            ).fetchone()
            if int(row["count"]) == 1:
                audit("runner_auth_escalation_opened", who)
        elif entry["state"] == "ok":
            changed = conn.execute(
                "UPDATE escalations SET status = 'resolved', "
                "resolved_at = CURRENT_TIMESTAMP WHERE workspace_id = %s "
                "AND scope = %s AND reason = %s AND status = 'open'",
                (workspace_id, scope(runner_id, runtime), REASON),
            ).rowcount
            if changed:
                audit("runner_auth_escalation_resolved", who)
