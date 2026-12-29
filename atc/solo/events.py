"""Transactional events emitted by the local forge."""

from __future__ import annotations

import logging
from typing import Any

from psycopg.types.json import Jsonb

log = logging.getLogger("atc.solo.events")


def repository(conn: Any, repo_id: int) -> dict[str, Any]:
    # Serialize event id allocation through commit for this repository.
    return conn.execute(
        "SELECT r.id, r.full_name, r.default_branch FROM github_repos r "
        "JOIN forge_repos f ON f.repo_id = r.id WHERE f.repo_id = %s "
        "FOR NO KEY UPDATE OF f",
        (repo_id,),
    ).fetchone()


def _authored(item, sender):
    bot = sender.endswith("[bot]")
    return {
        **item,
        "user": {"login": sender, "type": "Bot" if bot else "User"},
        "author_association": "NONE" if bot else "OWNER",
    }


def issue_payload(issue, sender):
    return {"issue": issue, "sender": {"login": sender}}


def pull_payload(pull, sender):
    return {"pull_request": pull, "number": pull["number"], "sender": {"login": sender}}


def label_payload(item, sender, label):
    builder = pull_payload if "head" in item else issue_payload
    return {**builder(item, sender), "label": {"name": label}}


def review_payload(review, pull, sender):
    return {**pull_payload(pull, sender), "review": _authored(review, sender)}


def comment_payload(issue, comment, sender):
    return {**issue_payload(issue, sender), "comment": _authored(comment, sender)}


def record(conn, repo_id, event, action, payload):
    payload = {**payload, "repository": repository(conn, repo_id)}
    conn.execute(
        "INSERT INTO forge_events (repo_id, event, action, payload) "
        "VALUES (%s, %s, %s, %s)",
        (repo_id, event, action, Jsonb(payload)),
    )


def _claim_head(conn, blocked):
    # The statement releases the row lock on commit. The advisory lock lives
    # across intake and releases with the session if the drain stops early.
    return conn.execute(
        """
        WITH head AS MATERIALIZED (
            SELECT e.id, e.repo_id, e.event, e.action, e.payload, e.delivery,
                   hashtextextended(e.delivery, 0) AS lock_key
              FROM forge_events e
             WHERE e.delivered_at IS NULL AND NOT (e.repo_id = ANY(%s))
               AND NOT EXISTS (
                   SELECT 1 FROM forge_events earlier
                    WHERE earlier.repo_id = e.repo_id
                      AND earlier.delivered_at IS NULL AND earlier.id < e.id
               )
             ORDER BY e.id LIMIT 1 FOR UPDATE OF e SKIP LOCKED
        )
        SELECT *, pg_try_advisory_lock(lock_key) AS claimed FROM head
        """,
        (list(blocked),),
    ).fetchone()


def drain(svc, limit=20):
    """Deliver repository heads through intake, retrying failures next pass."""
    from atc.flows import intake

    delivered = 0
    blocked: set[int] = set()
    with svc.database().isolated_session() as conn:
        for _ in range(limit):
            row = _claim_head(conn, blocked)
            if row is None:
                break
            repo_id, event_id = row["repo_id"], row["id"]
            if not row["claimed"]:
                blocked.add(repo_id)
                continue
            try:
                intake.handle(
                    svc, row["delivery"], row["event"], row["action"], row["payload"]
                )
            except Exception as exc:  # noqa: BLE001 -- retry next pass
                log.warning(
                    "Solo event %s failed: %s", row["delivery"], type(exc).__name__
                )
                conn.execute(
                    "UPDATE forge_events SET attempts = attempts + 1 "
                    "WHERE repo_id = %s AND id = %s",
                    (repo_id, event_id),
                )
                blocked.add(repo_id)
            else:
                conn.execute(
                    "UPDATE forge_events SET delivered_at = CURRENT_TIMESTAMP "
                    "WHERE repo_id = %s AND id = %s",
                    (repo_id, event_id),
                )
                delivered += 1
            conn.execute("SELECT pg_advisory_unlock(%s)", (row["lock_key"],))
    return delivered
