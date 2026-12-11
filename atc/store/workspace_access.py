"""Resolve owner, project member, and Viewer access without changing ownership."""

from __future__ import annotations

import contextlib
import uuid
from typing import Any, Literal

from psycopg.types.json import Jsonb

from atc.db import Database, NotFound, Rejected
from atc.store.records import MemberProject, Workspace, WorkspaceAccess


def _access(
    row: dict[str, Any], projects: tuple[MemberProject, ...] = ()
) -> WorkspaceAccess:
    workspace = Workspace(
        id=str(row["id"]),
        tenant_id=str(row["tenant_id"]),
        name=row["name"],
        is_default=bool(row["requester_default"]),
    )
    return WorkspaceAccess(
        workspace=workspace,
        role=row["access_role"],
        owner_login=row["owner_login"],
        projects=projects,
    )


def _member_projects(conn: Any, workspace_id: str, tenant_id: str):
    rows = conn.execute(
        """
        SELECT m.project_id, p.account_id
          FROM project_members m
          JOIN projects p
            ON p.workspace_id = m.workspace_id AND p.id = m.project_id
         WHERE m.workspace_id = %s AND m.tenant_id = %s
      ORDER BY m.project_id
        """,
        (workspace_id, tenant_id),
    ).fetchall()
    return tuple(
        MemberProject(
            project_id=str(row["project_id"]), account_id=int(row["account_id"])
        )
        for row in rows
    )


def _audit_text(value: str, name: str, maximum: int) -> str:
    if not isinstance(value, str):
        raise Rejected(f"{name} must be text")
    value = value.strip()
    if not 1 <= len(value) <= maximum:
        raise Rejected(f"{name} must be 1-{maximum} characters")
    if any(ord(char) < 32 or ord(char) == 127 for char in value):
        raise Rejected(f"{name} contains a control character")
    return value


def _uuid(value: str) -> str | None:
    try:
        return str(uuid.UUID(str(value)))
    except ValueError:
        return None


class WorkspaceAccessStore:
    """Resolve and change explicit access; ownership stays in IdentityStore."""

    def __init__(self, db: Database):
        self.db = db

    def workspace(
        self, requester_tenant_id: str, workspace_id: str
    ) -> WorkspaceAccess | None:
        """Return an owned or explicitly shared workspace, never a foreign one."""
        requester_tenant_id = _uuid(requester_tenant_id)
        workspace_id = _uuid(workspace_id)
        if requester_tenant_id is None or workspace_id is None:
            return None
        with self.db.transaction() as conn:
            row = conn.execute(
                """
                SELECT w.*,
                       CASE
                           WHEN w.tenant_id = %s THEN 'owner'
                           WHEN EXISTS (
                               SELECT 1 FROM project_members m
                                WHERE m.workspace_id = w.id AND m.tenant_id = %s
                           ) THEN 'member'
                           ELSE 'viewer'
                       END AS access_role,
                       owner.login AS owner_login,
                       (w.tenant_id = %s AND w.is_default) AS requester_default
                  FROM workspaces w
                  JOIN tenants owner ON owner.id = w.tenant_id
             LEFT JOIN workspace_viewers v
                    ON v.workspace_id = w.id AND v.tenant_id = %s
                 WHERE w.id = %s
                   AND (
                       w.tenant_id = %s
                       OR EXISTS (
                           SELECT 1 FROM project_members m
                            WHERE m.workspace_id = w.id AND m.tenant_id = %s
                       )
                       OR v.tenant_id IS NOT NULL
                   )
                """,
                (
                    requester_tenant_id,
                    requester_tenant_id,
                    requester_tenant_id,
                    requester_tenant_id,
                    workspace_id,
                    requester_tenant_id,
                    requester_tenant_id,
                ),
            ).fetchone()
            projects = (
                _member_projects(conn, workspace_id, requester_tenant_id)
                if row and row["access_role"] == "member"
                else ()
            )
        return _access(row, projects) if row else None

    def workspaces(self, requester_tenant_id: str) -> list[WorkspaceAccess]:
        """List only owned/granted workspaces in deterministic fallback order."""
        requester_tenant_id = _uuid(requester_tenant_id)
        if requester_tenant_id is None:
            return []
        with self.db.transaction() as conn:
            rows = conn.execute(
                """
                SELECT w.*,
                       CASE
                           WHEN w.tenant_id = %s THEN 'owner'
                           WHEN EXISTS (
                               SELECT 1 FROM project_members m
                                WHERE m.workspace_id = w.id AND m.tenant_id = %s
                           ) THEN 'member'
                           ELSE 'viewer'
                       END AS access_role,
                       owner.login AS owner_login,
                       (w.tenant_id = %s AND w.is_default) AS requester_default
                  FROM workspaces w
                  JOIN tenants owner ON owner.id = w.tenant_id
             LEFT JOIN workspace_viewers v
                    ON v.workspace_id = w.id AND v.tenant_id = %s
                 WHERE w.tenant_id = %s
                    OR EXISTS (
                        SELECT 1 FROM project_members m
                         WHERE m.workspace_id = w.id AND m.tenant_id = %s
                    )
                    OR v.tenant_id IS NOT NULL
              ORDER BY CASE
                           WHEN w.tenant_id = %s AND w.is_default THEN 0
                           WHEN w.tenant_id = %s THEN 1
                           ELSE 2
                       END,
                       w.created_at, w.id
                """,
                (requester_tenant_id,) * 8,
            ).fetchall()
            accesses = [
                _access(
                    row,
                    _member_projects(conn, str(row["id"]), requester_tenant_id)
                    if row["access_role"] == "member"
                    else (),
                )
                for row in rows
            ]
        return accesses

    def grant_viewer(
        self,
        workspace_id: str,
        target_tenant_id: str,
        *,
        owner_github_user_id: int,
        operator: str,
        reason: str,
    ) -> bool:
        """Grant Viewer once; return whether membership changed."""
        return self._change(
            "grant",
            workspace_id,
            target_tenant_id,
            owner_github_user_id=owner_github_user_id,
            operator=operator,
            reason=reason,
        )

    def revoke_viewer(
        self,
        workspace_id: str,
        target_tenant_id: str,
        *,
        owner_github_user_id: int,
        operator: str,
        reason: str,
    ) -> bool:
        """Revoke Viewer once; return whether membership changed."""
        return self._change(
            "revoke",
            workspace_id,
            target_tenant_id,
            owner_github_user_id=owner_github_user_id,
            operator=operator,
            reason=reason,
        )

    def revoke_viewer_in(
        self,
        conn: Any,
        workspace_id: str,
        target_tenant_id: str,
        *,
        owner_github_user_id: int,
        operator: str,
        reason: str,
    ) -> bool:
        """Revoke Viewer access on a caller-owned transaction."""
        return self._change(
            "revoke",
            workspace_id,
            target_tenant_id,
            owner_github_user_id=owner_github_user_id,
            operator=operator,
            reason=reason,
            conn=conn,
        )

    def _change(
        self,
        transition: Literal["grant", "revoke"],
        workspace_id: str,
        target_tenant_id: str,
        *,
        owner_github_user_id: int,
        operator: str,
        reason: str,
        conn: Any | None = None,
    ) -> bool:
        workspace_id = _uuid(workspace_id)
        target_tenant_id = _uuid(target_tenant_id)
        if workspace_id is None or target_tenant_id is None:
            raise NotFound("workspace or identity does not exist")
        operator = _audit_text(operator, "operator", 100)
        reason = _audit_text(reason, "reason", 500)

        transaction = (
            self.db.transaction() if conn is None else contextlib.nullcontext(conn)
        )
        with transaction as conn:
            # Match platform revocation's tenant-before-workspace lock order.
            target = conn.execute(
                "SELECT github_user_id, access_level FROM tenants "
                "WHERE id = %s FOR NO KEY UPDATE",
                (target_tenant_id,),
            ).fetchone()
            if target is None:
                raise NotFound("workspace or identity does not exist")
            if transition == "grant" and target["access_level"] == "pending":
                raise Rejected("a Pending account cannot be a Viewer")
            owner = conn.execute(
                """
                SELECT w.tenant_id, t.github_user_id
                  FROM workspaces w
                  JOIN tenants t ON t.id = w.tenant_id
                 WHERE w.id = %s
                   FOR UPDATE OF w
                """,
                (workspace_id,),
            ).fetchone()
            if owner is None:
                raise NotFound("workspace or identity does not exist")
            if int(owner["github_user_id"]) != owner_github_user_id:
                raise Rejected("workspace owner does not match")
            if str(owner["tenant_id"]) == target_tenant_id:
                raise Rejected("a workspace owner cannot be its Viewer")

            if transition == "grant":
                member = conn.execute(
                    """
                    SELECT 1 FROM project_members
                     WHERE workspace_id = %s AND tenant_id = %s
                     LIMIT 1
                    """,
                    (workspace_id, target_tenant_id),
                ).fetchone()
                if member is not None:
                    raise Rejected("the account is a project member of this workspace")
                changed = conn.execute(
                    """
                    INSERT INTO workspace_viewers (workspace_id, tenant_id)
                    VALUES (%s, %s)
                    ON CONFLICT DO NOTHING
                    RETURNING workspace_id
                    """,
                    (workspace_id, target_tenant_id),
                ).fetchone()
            else:
                changed = conn.execute(
                    """
                    DELETE FROM workspace_viewers
                     WHERE workspace_id = %s AND tenant_id = %s
                 RETURNING workspace_id
                    """,
                    (workspace_id, target_tenant_id),
                ).fetchone()
            if changed is None:
                return False

            conn.execute(
                """
                INSERT INTO audit_log (workspace_id, action, detail)
                VALUES (%s, %s, %s)
                """,
                (
                    workspace_id,
                    {
                        "grant": "workspace.viewer.granted",
                        "revoke": "workspace.viewer.revoked",
                    }[transition],
                    Jsonb(
                        {
                            "operator": operator,
                            "reason": reason,
                            "target_github_user_id": int(target["github_user_id"]),
                            "target_tenant_id": target_tenant_id,
                            "owner_github_user_id": owner_github_user_id,
                        }
                    ),
                ),
            )
        return True
