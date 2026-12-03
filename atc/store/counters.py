"""The core's attempt counters (`attempts.json`) in `retry_state`.

Ported from dispatcher.py @48839d0 `_attempts` / `_bump_attempts` /
`_refund_attempt` / `_reset_attempts` (7275-7360). Keys keep the core's
shapes minus the project name, which is the row's `scope` instead (the core
put `{project}:` into every key): `cifix:{repo}#{pr}`,
`conflictfix:{repo}#{pr}`, `epicfinal:{repo}#{issue}`, `review:{repo}#{pr}`,
`review-human:{repo}#{pr}`, `issuecomment:{repo}#{issue}`,
`pre_review:{repo}#{pr}`, `question:{repo}#{issue}`; the implement caps
`impl:{repo}#{issue}:{reuse-unavailable|recovery-skips|worktree-missing|unchanged}`
(`:unchanged` is core 1d78186, #518) and `impl:{repo}#{issue}:unclassified`
(an Autop semantic, D94: consecutive unpublished endings with no known
subtype);
and the consecutive-crash sequence `{kind}:{repo}#{number}:unhandled` (core
26704e1, #396).

`evidence` holds per-key extras the core kept in side files (the review
retry-progress fingerprint and backoff, `review-retry-progress.json`; the
unchanged-implement suppression record `impl-suppress:{repo}#{issue}`,
`implement-suppression.json`, core ca2c722 #509).

Every function takes the caller's connection, so a counter moves in the same
transaction as the claim or terminal report that caused it (D7).
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from psycopg.types.json import Jsonb


def get(conn: Any, workspace_id: str, project_id: str, key: str) -> int:
    row = conn.execute(
        "SELECT attempts FROM retry_state WHERE workspace_id = %s AND scope = %s "
        "AND state_key = %s",
        (workspace_id, str(project_id), key),
    ).fetchone()
    return int(row["attempts"]) if row else 0


def lock(conn: Any, workspace_id: str, project_id: str, key: str) -> int:
    """`get` holding the row until the caller's transaction ends: a decision
    on the record (its reset) cannot lose a concurrent bump or rewrite."""
    row = conn.execute(
        "SELECT attempts FROM retry_state WHERE workspace_id = %s AND scope = %s "
        "AND state_key = %s FOR UPDATE",
        (workspace_id, str(project_id), key),
    ).fetchone()
    return int(row["attempts"]) if row else 0


def bump(conn: Any, workspace_id: str, project_id: str, key: str) -> int:
    row = conn.execute(
        """
        INSERT INTO retry_state (workspace_id, scope, state_key, attempts)
        VALUES (%s, %s, %s, 1)
        ON CONFLICT (workspace_id, scope, state_key) DO UPDATE
        SET attempts = retry_state.attempts + 1, updated_at = CURRENT_TIMESTAMP
        RETURNING attempts
        """,
        (workspace_id, str(project_id), key),
    ).fetchone()
    return int(row["attempts"])


def refund(
    conn: Any, workspace_id: str, project_id: str, key: str, charged: int
) -> bool:
    """Undo one charge only if nobody charged since (`_refund_attempt`)."""
    if type(charged) is not int or charged < 1:
        return False
    current = get(conn, workspace_id, project_id, key)
    if current != charged:
        return False
    if charged - 1:
        conn.execute(
            "UPDATE retry_state SET attempts = %s, updated_at = CURRENT_TIMESTAMP "
            "WHERE workspace_id = %s AND scope = %s AND state_key = %s",
            (charged - 1, workspace_id, str(project_id), key),
        )
    else:
        reset(conn, workspace_id, project_id, key)
    return True


def reset(conn: Any, workspace_id: str, project_id: str, key: str) -> None:
    conn.execute(
        "DELETE FROM retry_state WHERE workspace_id = %s AND scope = %s "
        "AND state_key = %s",
        (workspace_id, str(project_id), key),
    )


def evidence(conn: Any, workspace_id: str, project_id: str, key: str) -> dict:
    row = conn.execute(
        "SELECT evidence FROM retry_state WHERE workspace_id = %s AND scope = %s "
        "AND state_key = %s",
        (workspace_id, str(project_id), key),
    ).fetchone()
    return dict(row["evidence"]) if row else {}


def set_evidence(
    conn: Any,
    workspace_id: str,
    project_id: str,
    key: str,
    value: Mapping[str, Any],
    *,
    cooldown_seconds: int | None = None,
) -> None:
    conn.execute(
        """
        INSERT INTO retry_state (workspace_id, scope, state_key, attempts, evidence,
                                 cooldown_until)
        VALUES (%s, %s, %s, 0, %s,
                CASE WHEN %s::int IS NULL THEN NULL
                     ELSE CURRENT_TIMESTAMP + (%s::int * INTERVAL '1 second') END)
        ON CONFLICT (workspace_id, scope, state_key) DO UPDATE
        SET evidence = EXCLUDED.evidence, cooldown_until = EXCLUDED.cooldown_until,
            updated_at = CURRENT_TIMESTAMP
        """,
        (
            workspace_id,
            str(project_id),
            key,
            Jsonb(dict(value)),
            cooldown_seconds,
            cooldown_seconds,
        ),
    )


def cooling_down(conn: Any, workspace_id: str, project_id: str, key: str) -> bool:
    row = conn.execute(
        "SELECT cooldown_until > CURRENT_TIMESTAMP AS cooling FROM retry_state "
        "WHERE workspace_id = %s AND scope = %s AND state_key = %s",
        (workspace_id, str(project_id), key),
    ).fetchone()
    return bool(row and row["cooling"])
