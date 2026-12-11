"""Platform-scoped account listing and access transitions."""

from __future__ import annotations

import uuid
from typing import Any

from psycopg.types.json import Jsonb

from atc.db import Database, NotFound, Rejected
from atc.store.project_members import ProjectMemberStore
from atc.store.records import PROTECTED_ADMIN_GITHUB_USER_ID
from atc.store.workspace_access import WorkspaceAccessStore

_CHANGED = "platform.access.changed"
_REVOKED = "platform.access.revoked"


def _uuid(value: str) -> str | None:
    try:
        return str(uuid.UUID(str(value)))
    except ValueError:
        return None


def _audit(conn: Any, action: str, actor: str, target: str, old: str, new: str) -> None:
    detail = {"actor": actor, "target": target, "from": old, "to": new}
    conn.execute(
        "INSERT INTO audit_log (tenant_id, action, detail) VALUES (%s, %s, %s)",
        (actor, action, Jsonb(detail)),
    )


class PlatformMemberStore:
    """Administer account access without changing owned workspace data."""

    def __init__(self, db: Database):
        self.db = db

    def members(self) -> dict[str, list[dict[str, Any]]]:
        with self.db.transaction() as conn:
            pending = conn.execute(
                """
                SELECT github_user_id, login, name, avatar_url, attempts,
                       first_seen_at, last_seen_at,
                       (revoked_tenant_id IS NOT NULL) AS previously_approved
                  FROM waitlist
              ORDER BY first_seen_at, github_user_id
                """
            ).fetchall()
            approved = conn.execute(
                """
                SELECT t.id AS tenant_id, t.github_user_id, t.login, t.name,
                       t.avatar_url, t.access_level, t.created_at AS registered_at,
                       a.admitted_at AS approved_at,
                       approver.login AS approved_by_login,
                       (t.github_user_id = %s) AS protected
                  FROM tenants t
             LEFT JOIN waitlist_admissions a ON a.tenant_id = t.id
             LEFT JOIN tenants approver ON approver.id = a.admitted_by
                 WHERE t.access_level <> 'pending'
              ORDER BY lower(t.login), t.id
                """,
                (PROTECTED_ADMIN_GITHUB_USER_ID,),
            ).fetchall()
        return {
            "pending": [dict(row) for row in pending],
            "approved": [
                dict(r) | {"tenant_id": str(r["tenant_id"])} for r in approved
            ],
        }

    def set_level(
        self,
        target_tenant_id: str,
        access_level: str,
        *,
        actor_tenant_id: str,
    ) -> bool:
        target_id = _uuid(target_tenant_id)
        actor_id = _uuid(actor_tenant_id)
        if target_id is None or actor_id is None:
            raise NotFound("identity does not exist")
        if access_level not in ("member", "admin"):
            raise Rejected("access_level must be member or admin")
        with self.db.transaction() as conn:
            target = conn.execute(
                "SELECT * FROM tenants WHERE id = %s FOR NO KEY UPDATE", (target_id,)
            ).fetchone()
            if target is None or target["access_level"] == "pending":
                raise NotFound("identity does not exist")
            self._change_allowed(target_id, actor_id, target)
            previous = target["access_level"]
            if previous == access_level:
                return False
            conn.execute(
                "UPDATE tenants SET access_level = %s, updated_at = CURRENT_TIMESTAMP "
                "WHERE id = %s",
                (access_level, target_id),
            )
            _audit(conn, _CHANGED, actor_id, target_id, previous, access_level)
        return True

    def revoke(self, target_tenant_id: str, *, actor_tenant_id: str) -> bool:
        target_id = _uuid(target_tenant_id)
        actor_id = _uuid(actor_tenant_id)
        if target_id is None or actor_id is None:
            raise NotFound("identity does not exist")
        with self.db.transaction() as conn:
            # Lock order is tenant, then each project/workspace. NO KEY UPDATE,
            # not UPDATE: it still serializes with grants, sessions, Viewer
            # changes and approval (they take the same mode on this row first),
            # but it does not conflict with the FOR KEY SHARE that every
            # foreign-key insert referencing this tenant takes. A transaction
            # that already holds one of those project locks (runner attach or
            # detach, an audit row naming this tenant, another admin revoking
            # us) can therefore finish instead of deadlocking against us.
            target = conn.execute(
                "SELECT * FROM tenants WHERE id = %s FOR NO KEY UPDATE",
                (target_id,),
            ).fetchone()
            if target is None:
                raise NotFound("identity does not exist")
            self._change_allowed(target_id, actor_id, target)
            previous = target["access_level"]
            if previous == "pending":
                return False

            conn.execute(
                "UPDATE tenants SET access_level = 'pending', "
                "updated_at = CURRENT_TIMESTAMP WHERE id = %s",
                (target_id,),
            )
            conn.execute(
                "UPDATE sessions SET revoked_at = CURRENT_TIMESTAMP "
                "WHERE tenant_id = %s AND revoked_at IS NULL",
                (target_id,),
            )
            memberships = conn.execute(
                "SELECT workspace_id, project_id FROM project_members "
                "WHERE tenant_id = %s ORDER BY workspace_id, project_id",
                (target_id,),
            ).fetchall()
            viewers = conn.execute(
                """
                SELECT v.workspace_id, owner.github_user_id
                  FROM workspace_viewers v
                  JOIN workspaces w ON w.id = v.workspace_id
                  JOIN tenants owner ON owner.id = w.tenant_id
                 WHERE v.tenant_id = %s
              ORDER BY v.workspace_id
                """,
                (target_id,),
            ).fetchall()
            # The tenant lock keeps both sets stable (grants take it first).
            # Lock every affected project, then every affected workspace,
            # each in id order, before either cleanup: membership cleanup
            # locks (project, workspace) and Viewer cleanup a workspace, so
            # two revocations crossing workspaces (A a member in X and Viewer
            # in Y, B the reverse) otherwise took X and Y in opposite orders.
            # A grant locks one project then its workspace, which fits.
            self._lock_in_order(
                conn, "projects", {str(m["project_id"]) for m in memberships}
            )
            self._lock_in_order(
                conn,
                "workspaces",
                {str(m["workspace_id"]) for m in memberships}
                | {str(v["workspace_id"]) for v in viewers},
            )
            for membership in memberships:
                ProjectMemberStore(self.db, str(membership["workspace_id"])).revoke_in(
                    conn,
                    str(membership["project_id"]),
                    target_id,
                    actor_tenant_id=actor_id,
                )
            for viewer in viewers:
                WorkspaceAccessStore(self.db).revoke_viewer_in(
                    conn,
                    str(viewer["workspace_id"]),
                    target_id,
                    owner_github_user_id=int(viewer["github_user_id"]),
                    operator=actor_id,
                    reason="platform access revoked",
                )

            conn.execute(
                "DELETE FROM waitlist_admissions WHERE tenant_id = %s",
                (target_id,),
            )
            conn.execute(
                """
                INSERT INTO waitlist
                            (github_user_id, login, name, avatar_url,
                             revoked_tenant_id)
                VALUES (%s, %s, %s, %s, %s)
                ON CONFLICT (github_user_id) DO UPDATE
                SET login = EXCLUDED.login, name = EXCLUDED.name,
                    avatar_url = EXCLUDED.avatar_url,
                    revoked_tenant_id = EXCLUDED.revoked_tenant_id
                """,
                (
                    target["github_user_id"],
                    target["login"],
                    target["name"],
                    target["avatar_url"],
                    target_id,
                ),
            )
            _audit(conn, _REVOKED, actor_id, target_id, previous, "pending")
        return True

    @staticmethod
    def _lock_in_order(conn: Any, table: str, ids: set[str]) -> None:
        """Row-lock `ids` in ascending id order (LockRows runs above the sort),
        in the mode the cleanup statements take on the same rows."""
        if not ids:
            return
        assert table in ("projects", "workspaces")
        conn.execute(
            f"SELECT 1 FROM {table} WHERE id = ANY(%s::uuid[]) ORDER BY id FOR UPDATE",
            (sorted(ids),),
        ).fetchall()

    @staticmethod
    def _change_allowed(target_id: str, actor_id: str, target: Any) -> None:
        if int(target["github_user_id"]) == PROTECTED_ADMIN_GITHUB_USER_ID:
            raise Rejected("the protected operator account cannot be changed")
        if target_id == actor_id:
            raise Rejected("an administrator cannot change their own access")
