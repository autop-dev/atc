"""Platform-scoped waitlist admission."""

from __future__ import annotations

import dataclasses
from typing import Any

from psycopg.types.json import Jsonb

from atc.db import Database, NotFound
from atc.store.records import PROTECTED_ADMIN_GITHUB_USER_ID, Tenant


def _tenant(row: dict[str, Any]) -> Tenant:
    return Tenant(
        id=str(row["id"]),
        github_user_id=int(row["github_user_id"]),
        login=row["login"],
        name=row["name"],
        avatar_url=row["avatar_url"],
        access_level=row["access_level"],
    )


@dataclasses.dataclass(frozen=True)
class Admitted:
    tenant: Tenant
    created: bool


class AdmissionStore:
    """List and admit identities without consulting GitHub."""

    def __init__(self, db: Database):
        self.db = db

    def waitlist(self) -> list[dict[str, Any]]:
        with self.db.transaction() as conn:
            rows = conn.execute(
                """
                SELECT github_user_id, login, name, avatar_url, attempts,
                       first_seen_at, last_seen_at
                  FROM waitlist
              ORDER BY first_seen_at, github_user_id
                """
            ).fetchall()
        return [dict(row) for row in rows]

    def admit(self, github_user_id: int, *, admin_tenant_id: str) -> Admitted:
        """Consume one waitlist row and record its admission atomically."""
        with self.db.transaction() as conn:
            waiting = conn.execute(
                "SELECT * FROM waitlist WHERE github_user_id = %s",
                (github_user_id,),
            ).fetchone()
            if waiting is None:
                raise NotFound("waitlist entry does not exist")

            row = conn.execute(
                """
                INSERT INTO tenants
                            (github_user_id, login, name, avatar_url, access_level)
                VALUES (%s, %s, %s, %s,
                        CASE WHEN %s = %s THEN 'admin' ELSE 'member' END)
                ON CONFLICT (github_user_id) DO NOTHING
                RETURNING *
                """,
                (
                    waiting["github_user_id"],
                    waiting["login"],
                    waiting["name"],
                    waiting["avatar_url"],
                    github_user_id,
                    PROTECTED_ADMIN_GITHUB_USER_ID,
                ),
            ).fetchone()
            created = row is not None
            # Match sign-in and revocation: tenant first, then waitlist. The
            # first read only supplies registration details; recheck under lock.
            row = conn.execute(
                "SELECT * FROM tenants WHERE github_user_id = %s FOR NO KEY UPDATE",
                (github_user_id,),
            ).fetchone()
            waiting = conn.execute(
                "SELECT 1 FROM waitlist WHERE github_user_id = %s FOR UPDATE",
                (github_user_id,),
            ).fetchone()
            if waiting is None:
                raise NotFound("waitlist entry does not exist")
            restored = row["access_level"] == "pending"
            if restored:
                row = conn.execute(
                    """
                    UPDATE tenants SET access_level = 'member',
                                       updated_at = CURRENT_TIMESTAMP
                     WHERE id = %s AND github_user_id = %s
                       AND access_level = 'pending'
                 RETURNING *
                    """,
                    (row["id"], github_user_id),
                ).fetchone()
            tenant = _tenant(row)

            conn.execute(
                """
                INSERT INTO workspaces (tenant_id, name, is_default)
                VALUES (%s, %s, TRUE)
                ON CONFLICT (tenant_id) WHERE is_default DO NOTHING
                """,
                (tenant.id, tenant.login),
            )
            conn.execute(
                """
                INSERT INTO waitlist_admissions
                            (tenant_id, admitted_by, github_user_id, login)
                VALUES (%s, %s, %s, %s)
                ON CONFLICT (tenant_id) DO NOTHING
                """,
                (tenant.id, admin_tenant_id, github_user_id, tenant.login),
            )
            conn.execute(
                "DELETE FROM waitlist WHERE github_user_id = %s", (github_user_id,)
            )
            if created or restored:
                detail = {
                    "actor": admin_tenant_id,
                    "target": tenant.id,
                    "from": "pending",
                    "to": tenant.access_level,
                    "github_user_id": github_user_id,
                    "login": tenant.login,
                    "admitted_by_tenant_id": admin_tenant_id,
                    "created": created,
                }
                if restored:
                    detail["restored"] = True
                conn.execute(
                    """
                    INSERT INTO audit_log (workspace_id, tenant_id, action, detail)
                    VALUES (NULL, %s, 'waitlist.admitted', %s)
                    """,
                    (
                        tenant.id,
                        Jsonb(detail),
                    ),
                )
        return Admitted(tenant=tenant, created=created)
