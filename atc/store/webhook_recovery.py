"""Durable claims for bounded GitHub App webhook redelivery.

The network scan is deliberately outside the transaction. Each request is
reserved by one conditional UPDATE before GitHub is called, so concurrent
schedulers and process restarts cannot exceed the per-GUID cap.
"""

from __future__ import annotations

import datetime as dt
from typing import Any

MAX_REQUESTS = 3
_BACKOFF_SECONDS = (60, 300, 1800)


def observe(
    conn: Any,
    *,
    app: str,
    guid: str,
    delivery_id: int,
    event: str,
    delivered_at: dt.datetime,
) -> None:
    conn.execute(
        """
        INSERT INTO webhook_redeliveries (
            app, delivery_guid, delivery_id, event, original_delivered_at
        ) VALUES (%s, %s, %s, %s, %s)
        ON CONFLICT (app, delivery_guid) DO UPDATE
        SET delivery_id = EXCLUDED.delivery_id,
            event = EXCLUDED.event,
            original_delivered_at = LEAST(
                webhook_redeliveries.original_delivered_at,
                EXCLUDED.original_delivered_at
            ),
            updated_at = CURRENT_TIMESTAMP
        WHERE webhook_redeliveries.status = 'pending'
        """,
        (app, guid, delivery_id, event, delivered_at),
    )


def observe_success(
    conn: Any,
    *,
    app: str,
    guid: str,
    delivery_id: int,
    event: str,
    delivered_at: dt.datetime,
) -> None:
    """Persist success even when no failed attempt has created a row yet."""
    conn.execute(
        """
        INSERT INTO webhook_redeliveries (
            app, delivery_guid, delivery_id, event, original_delivered_at, status
        ) VALUES (%s, %s, %s, %s, %s, 'succeeded')
        ON CONFLICT (app, delivery_guid) DO UPDATE
        SET status = CASE
                WHEN webhook_redeliveries.status = 'processed' THEN 'processed'
                ELSE 'succeeded'
            END,
            updated_at = CURRENT_TIMESTAMP
        """,
        (app, guid, delivery_id, event, delivered_at),
    )


def resolve_seen(conn: Any, app: str) -> None:
    """Resolve GUIDs intake has already committed."""
    conn.execute(
        """
        UPDATE webhook_redeliveries r SET status = 'processed',
            updated_at = CURRENT_TIMESTAMP
        FROM webhook_deliveries d
        WHERE r.app = %s AND r.status = 'pending'
          AND d.app = r.app AND d.delivery_id = r.delivery_guid
        """,
        (app,),
    )


def claim(conn: Any, app: str, guid: str) -> dict[str, Any] | None:
    """Reserve one request. The due predicate is rechecked after row locking."""
    row = conn.execute(
        """
        UPDATE webhook_redeliveries SET
            request_count = request_count + 1,
            last_request_at = CURRENT_TIMESTAMP,
            next_request_at = CURRENT_TIMESTAMP
                + make_interval(secs => CASE request_count
                    WHEN 0 THEN %s WHEN 1 THEN %s ELSE %s END),
            updated_at = CURRENT_TIMESTAMP
        WHERE app = %s AND delivery_guid = %s AND status = 'pending'
          AND request_count < %s AND next_request_at <= CURRENT_TIMESTAMP
          AND NOT EXISTS (
              SELECT 1 FROM webhook_deliveries d
              WHERE d.app = webhook_redeliveries.app
                AND d.delivery_id = webhook_redeliveries.delivery_guid
          )
        RETURNING delivery_id, event, request_count
        """,
        (*_BACKOFF_SECONDS, app, guid, MAX_REQUESTS),
    ).fetchone()
    return dict(row) if row else None


def give_up_due(conn: Any, app: str) -> list[dict[str, str]]:
    rows = conn.execute(
        """
        UPDATE webhook_redeliveries SET status = 'gave_up',
            updated_at = CURRENT_TIMESTAMP
        WHERE app = %s AND status = 'pending' AND request_count = %s
          AND next_request_at <= CURRENT_TIMESTAMP
        RETURNING delivery_guid, event
        """,
        (app, MAX_REQUESTS),
    ).fetchall()
    return [dict(row) for row in rows]


def recovered_at(conn: Any, app: str, guid: str) -> dt.datetime | None:
    row = conn.execute(
        """
        SELECT original_delivered_at FROM webhook_redeliveries
        WHERE app = %s AND delivery_guid = %s
        """,
        (app, guid),
    ).fetchone()
    return row["original_delivered_at"] if row else None
