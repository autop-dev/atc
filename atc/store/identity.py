"""Tenants, their workspaces, OAuth state nonces, sessions, and the audit log.

These are the only tenant-facing rows that are not reached through a
`WorkspaceStore`: they are what *establishes* the workspace a request is scoped
to. Every lookup here is keyed by a hash the caller could only have obtained by
holding the secret (session cookie, OAuth nonce) or by the tenant id that a
session already resolved to — never by a client-supplied workspace id alone.
"""

from __future__ import annotations

import datetime as dt
import uuid
from typing import Any

from psycopg.types.json import Jsonb

from atc.db import Database
from atc.store.records import PROTECTED_ADMIN_GITHUB_USER_ID, Tenant, Workspace

# Refresh `last_seen_at` at most this often, so a burst of API calls does not
# turn every read into a write.
_SEEN_RESOLUTION = dt.timedelta(minutes=5)


def _tenant(row: dict[str, Any]) -> Tenant:
    return Tenant(
        id=str(row["id"]),
        github_user_id=int(row["github_user_id"]),
        login=row["login"],
        name=row["name"],
        avatar_url=row["avatar_url"],
        access_level=row["access_level"],
    )


def _workspace(row: dict[str, Any]) -> Workspace:
    return Workspace(
        id=str(row["id"]),
        tenant_id=str(row["tenant_id"]),
        name=row["name"],
        is_default=bool(row["is_default"]),
    )


def valid_uuid(value: str) -> bool:
    try:
        uuid.UUID(str(value))
    except ValueError:
        return False
    return True


class IdentityStore:
    def __init__(self, db: Database):
        self.db = db

    # ── tenants and workspaces ───────────────────────────────────────────────

    def upsert_tenant(
        self,
        *,
        github_user_id: int,
        login: str,
        name: str | None = None,
        avatar_url: str | None = None,
    ) -> tuple[Tenant, Workspace]:
        """Create or refresh the tenant for a GitHub user and its default workspace.

        Race-safe: two concurrent first sign-ins converge on one tenant (unique
        github_user_id) and one default workspace (partial unique index).
        """
        with self.db.transaction() as conn:
            row = conn.execute(
                """
                INSERT INTO tenants
                            (github_user_id, login, name, avatar_url, access_level)
                VALUES (%s, %s, %s, %s,
                        CASE WHEN %s = %s THEN 'admin' ELSE 'member' END)
                ON CONFLICT (github_user_id) DO UPDATE
                SET login = EXCLUDED.login, name = EXCLUDED.name,
                    avatar_url = EXCLUDED.avatar_url, updated_at = CURRENT_TIMESTAMP
                RETURNING *
                """,
                (
                    github_user_id,
                    login,
                    name,
                    avatar_url,
                    github_user_id,
                    PROTECTED_ADMIN_GITHUB_USER_ID,
                ),
            ).fetchone()
            tenant = _tenant(row)
            conn.execute(
                """
                INSERT INTO workspaces (tenant_id, name, is_default)
                VALUES (%s, %s, TRUE)
                ON CONFLICT (tenant_id) WHERE is_default DO NOTHING
                """,
                (tenant.id, login),
            )
            ws = conn.execute(
                "SELECT * FROM workspaces WHERE tenant_id = %s AND is_default",
                (tenant.id,),
            ).fetchone()
            # Revocation may have won after the callback's registration check.
            if tenant.access_level != "pending":
                conn.execute(
                    "DELETE FROM waitlist WHERE github_user_id = %s", (github_user_id,)
                )
        return tenant, _workspace(ws)

    def tenant(self, tenant_id: str) -> Tenant | None:
        with self.db.transaction() as conn:
            row = conn.execute(
                "SELECT * FROM tenants WHERE id = %s", (tenant_id,)
            ).fetchone()
        return _tenant(row) if row else None

    def tenant_by_github_user(self, github_user_id: int) -> Tenant | None:
        with self.db.transaction() as conn:
            row = conn.execute(
                "SELECT * FROM tenants WHERE github_user_id = %s", (github_user_id,)
            ).fetchone()
        return _tenant(row) if row else None

    def workspaces(self, tenant_id: str) -> list[Workspace]:
        with self.db.transaction() as conn:
            rows = conn.execute(
                "SELECT * FROM workspaces WHERE tenant_id = %s "
                "ORDER BY is_default DESC, created_at",
                (tenant_id,),
            ).fetchall()
        return [_workspace(r) for r in rows]

    def workspace_for_tenant(
        self, tenant_id: str, workspace_id: str
    ) -> Workspace | None:
        """The workspace only if this tenant owns it; None otherwise (→ 404)."""
        if not valid_uuid(workspace_id):
            return None
        with self.db.transaction() as conn:
            row = conn.execute(
                "SELECT * FROM workspaces WHERE id = %s AND tenant_id = %s",
                (workspace_id, tenant_id),
            ).fetchone()
        return _workspace(row) if row else None

    def delete_tenant(self, tenant_id: str) -> None:
        """Remove the tenant; workspaces, projects, jobs and sessions cascade.
        Platform intake rows (installations, repos) are GitHub's facts and stay."""
        with self.db.transaction() as conn:
            conn.execute("DELETE FROM tenants WHERE id = %s", (tenant_id,))

    def waitlist(
        self,
        *,
        github_user_id: int,
        login: str,
        name: str | None = None,
        avatar_url: str | None = None,
    ) -> None:
        """Record (or refresh) a sign-in refused by the signup allowlist (D99)."""
        with self.db.transaction() as conn:
            conn.execute(
                """
                INSERT INTO waitlist (github_user_id, login, name, avatar_url)
                VALUES (%s, %s, %s, %s)
                ON CONFLICT (github_user_id) DO UPDATE
                SET login = EXCLUDED.login, name = EXCLUDED.name,
                    avatar_url = EXCLUDED.avatar_url,
                    attempts = waitlist.attempts + 1,
                    last_seen_at = CURRENT_TIMESTAMP
                """,
                (github_user_id, login, name, avatar_url),
            )

    # ── OAuth state nonces ───────────────────────────────────────────────────

    def create_oauth_state(self, nonce_hash: str, return_to: str, ttl: int) -> None:
        with self.db.transaction() as conn:
            # Opportunistic, bounded cleanup; expired rows are never honoured.
            conn.execute(
                "DELETE FROM oauth_states WHERE nonce_hash IN (SELECT nonce_hash "
                "FROM oauth_states WHERE expires_at < CURRENT_TIMESTAMP LIMIT 100)"
            )
            conn.execute(
                "INSERT INTO oauth_states (nonce_hash, return_to, expires_at) "
                "VALUES (%s, %s, CURRENT_TIMESTAMP + (%s * INTERVAL '1 second'))",
                (nonce_hash, return_to, ttl),
            )

    def consume_oauth_state(self, nonce_hash: str) -> str | None:
        """Single use: the DELETE is the check, so a replay finds nothing."""
        with self.db.transaction() as conn:
            row = conn.execute(
                "DELETE FROM oauth_states WHERE nonce_hash = %s "
                "RETURNING return_to, expires_at > CURRENT_TIMESTAMP AS live",
                (nonce_hash,),
            ).fetchone()
        if row is None or not row["live"]:
            return None
        return row["return_to"]

    # ── sessions ─────────────────────────────────────────────────────────────

    def create_session(
        self,
        token_hash: str,
        tenant_id: str,
        ttl: int,
        org_candidates: list[int] | None = None,
    ) -> bool:
        """Issue a session only while the tenant is approved, fencing revocation."""
        with self.db.transaction() as conn:
            tenant = conn.execute(
                "SELECT access_level FROM tenants WHERE id = %s FOR NO KEY UPDATE",
                (tenant_id,),
            ).fetchone()
            if tenant is None or tenant["access_level"] == "pending":
                return False
            conn.execute(
                "INSERT INTO sessions (token_hash, tenant_id, expires_at, org_candidates) "
                "VALUES (%s, %s, CURRENT_TIMESTAMP + (%s * INTERVAL '1 second'), %s)",
                (token_hash, tenant_id, ttl, Jsonb(org_candidates or [])),
            )
        return True

    def session_org_candidates(
        self, token_hash: str, tenant_id: str
    ) -> list[dict[str, Any]]:
        """Only this live session's GitHub-confirmed owned organisations."""
        with self.db.transaction() as conn:
            rows = conn.execute(
                """
                SELECT a.id, a.login
                FROM sessions s
                JOIN LATERAL jsonb_array_elements_text(s.org_candidates) ids(value) ON TRUE
                JOIN github_accounts a ON a.id = ids.value::bigint
                WHERE s.token_hash = %s AND s.tenant_id = %s
                  AND s.revoked_at IS NULL AND s.expires_at > CURRENT_TIMESTAMP
                  AND a.type = 'Organization'
                ORDER BY lower(a.login), a.id
                """,
                (token_hash, tenant_id),
            ).fetchall()
        return [dict(row) for row in rows]

    def session_tenant(self, token_hash: str) -> Tenant | None:
        """The tenant for a live session; database time decides expiry (D7)."""
        with self.db.transaction() as conn:
            row = conn.execute(
                """
                SELECT t.*, s.last_seen_at < CURRENT_TIMESTAMP - %s AS stale
                FROM sessions s JOIN tenants t ON t.id = s.tenant_id
                WHERE s.token_hash = %s AND s.revoked_at IS NULL
                  AND s.expires_at > CURRENT_TIMESTAMP
                  AND t.access_level <> 'pending'
                """,
                (_SEEN_RESOLUTION, token_hash),
            ).fetchone()
            if row is not None and row["stale"]:
                conn.execute(
                    "UPDATE sessions SET last_seen_at = CURRENT_TIMESTAMP "
                    "WHERE token_hash = %s",
                    (token_hash,),
                )
        return _tenant(row) if row else None

    def revoke_session(self, token_hash: str) -> None:
        with self.db.transaction() as conn:
            conn.execute(
                "UPDATE sessions SET revoked_at = CURRENT_TIMESTAMP "
                "WHERE token_hash = %s AND revoked_at IS NULL",
                (token_hash,),
            )

    # ── audit ────────────────────────────────────────────────────────────────

    def audit(
        self,
        action: str,
        *,
        tenant_id: str | None = None,
        workspace_id: str | None = None,
        detail: dict[str, Any] | None = None,
    ) -> None:
        with self.db.transaction() as conn:
            conn.execute(
                "INSERT INTO audit_log (workspace_id, tenant_id, action, detail) "
                "VALUES (%s, %s, %s, %s)",
                (workspace_id, tenant_id, action, Jsonb(detail or {})),
            )
