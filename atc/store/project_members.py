"""Workspace-scoped, audited project membership."""

from __future__ import annotations

import contextlib
import uuid
from typing import Any, Literal

from psycopg.types.json import Jsonb

from atc.db import Database, NotFound, Rejected
from atc.store.project_runners import ProjectRunnerStore

# One refusal for unknown, unadmitted and ambiguous names (spec 076 FR-002).
CANDIDATE_MISSING = "member candidate does not exist"


def _uuid(value: str) -> str | None:
    try:
        return str(uuid.UUID(str(value)))
    except ValueError:
        return None


class ProjectMemberStore:
    """Change membership without changing workspace ownership."""

    def __init__(self, db: Database, workspace_id: str):
        workspace_id = _uuid(workspace_id)
        if workspace_id is None:
            raise NotFound("workspace does not exist")
        self.db = db
        self.workspace_id = workspace_id

    def members(self, project_id: str) -> list[dict[str, Any]]:
        """Return the registered members of one project in login order."""
        project_id = _uuid(project_id)
        if project_id is None:
            raise NotFound("project does not exist")
        with self.db.transaction() as conn:
            rows = conn.execute(
                """
                SELECT p.id AS scoped_project_id, m.tenant_id,
                       t.github_user_id, t.login, t.name,
                       t.avatar_url, m.granted_at
                  FROM projects p
             LEFT JOIN project_members m
                    ON m.workspace_id = p.workspace_id AND m.project_id = p.id
             LEFT JOIN tenants t ON t.id = m.tenant_id
                 WHERE p.workspace_id = %s AND p.id = %s
              ORDER BY lower(t.login), m.tenant_id
                """,
                (self.workspace_id, project_id),
            ).fetchall()
        if not rows:
            raise NotFound("project does not exist")
        return [
            {
                key: value
                for key, value in dict(row).items()
                if key != "scoped_project_id"
            }
            | {"tenant_id": str(row["tenant_id"])}
            for row in rows
            if row["tenant_id"] is not None
        ]

    def candidates(self, owner_tenant_id: str, project_id: str) -> list[dict[str, Any]]:
        """Return this owner's admitted identities and their member state."""
        owner_tenant_id = _uuid(owner_tenant_id)
        project_id = _uuid(project_id)
        if owner_tenant_id is None or project_id is None:
            raise NotFound("project does not exist")
        with self.db.transaction() as conn:
            rows = conn.execute(
                """
                SELECT p.id AS scoped_project_id, t.id AS tenant_id,
                       t.github_user_id, t.login, t.name, t.avatar_url,
                       (m.tenant_id IS NOT NULL) AS member
                  FROM projects p
                  JOIN workspaces w ON w.id = p.workspace_id
             LEFT JOIN waitlist_admissions a
                    ON a.admitted_by = w.tenant_id
                   AND a.tenant_id <> w.tenant_id
             LEFT JOIN tenants t ON t.id = a.tenant_id
             LEFT JOIN project_members m
                    ON m.workspace_id = p.workspace_id
                   AND m.project_id = p.id AND m.tenant_id = t.id
                 WHERE p.workspace_id = %s AND p.id = %s
                   AND w.tenant_id = %s
              ORDER BY lower(t.login), t.id
                """,
                (self.workspace_id, project_id, owner_tenant_id),
            ).fetchall()
        if not rows:
            raise NotFound("project does not exist")
        return [
            {
                key: value
                for key, value in dict(row).items()
                if key != "scoped_project_id"
            }
            | {"tenant_id": str(row["tenant_id"]), "member": bool(row["member"])}
            for row in rows
            if row["tenant_id"] is not None
        ]

    def grant(
        self,
        project_id: str,
        target_tenant_id: str,
        *,
        actor_tenant_id: str,
        require_admission: bool = False,
    ) -> bool:
        """Grant once; console callers must revalidate owner admission."""
        return self._change(
            "grant",
            project_id,
            target_tenant_id,
            actor_tenant_id,
            require_admission=require_admission,
        )[1]

    def grant_login(
        self,
        project_id: str,
        login: str,
        *,
        actor_tenant_id: str,
    ) -> tuple[str, bool]:
        """Grant the one waitlist-admitted account whose last-known login is
        `login` (exact, case-insensitive), whoever admitted it (spec 076).
        Return its tenant id and whether membership changed. The account is
        resolved and locked inside the grant transaction, before the project
        lock, so a stale lookup never grants; an unknown, unadmitted or
        ambiguous name is the same 404 and never lists another account."""
        return self._change("grant", project_id, None, actor_tenant_id, login=login)

    def revoke(
        self,
        project_id: str,
        target_tenant_id: str,
        *,
        actor_tenant_id: str,
    ) -> bool:
        """Revoke once; return whether membership changed."""
        return self._change("revoke", project_id, target_tenant_id, actor_tenant_id)[1]

    def revoke_in(
        self,
        conn: Any,
        project_id: str,
        target_tenant_id: str,
        *,
        actor_tenant_id: str,
    ) -> bool:
        """Revoke on a caller-owned transaction."""
        return self._change(
            "revoke",
            project_id,
            target_tenant_id,
            actor_tenant_id,
            conn=conn,
        )[1]

    def _change(
        self,
        transition: Literal["grant", "revoke"],
        project_id: str,
        target_tenant_id: str | None,
        actor_tenant_id: str,
        *,
        login: str | None = None,
        conn: Any | None = None,
        require_admission: bool = False,
    ) -> tuple[str, bool]:
        project_id = _uuid(project_id)
        target_tenant_id = None if login is not None else _uuid(target_tenant_id)
        actor_tenant_id = _uuid(actor_tenant_id)
        if project_id is None:
            raise NotFound("project does not exist")
        if (target_tenant_id is None and login is None) or actor_tenant_id is None:
            raise NotFound("identity does not exist")

        transaction = (
            self.db.transaction() if conn is None else contextlib.nullcontext(conn)
        )
        with transaction as conn:
            # Platform revocation locks the tenant before workspace/project
            # rows. Both selectors must follow that order and hold eligibility
            # stable until the grant commits.
            target = (
                self._resolve_login(conn, login)
                if login is not None
                else conn.execute(
                    "SELECT id, github_user_id, access_level FROM tenants "
                    "WHERE id = %s FOR NO KEY UPDATE",
                    (target_tenant_id,),
                ).fetchone()
            )
            if target is None:
                raise NotFound("identity does not exist")
            target_tenant_id = str(target["id"])
            context = conn.execute(
                """
                SELECT w.tenant_id AS owner_tenant_id,
                       target.github_user_id AS target_github_user_id
                  FROM projects p
                  JOIN workspaces w ON w.id = p.workspace_id
             LEFT JOIN tenants target ON target.id = %s
                 WHERE p.workspace_id = %s AND p.id = %s
                   FOR UPDATE OF p, w
                """,
                (target_tenant_id, self.workspace_id, project_id),
            ).fetchone()
            if context is None:
                raise NotFound("project does not exist")
            if transition == "grant":
                if str(context["owner_tenant_id"]) == target_tenant_id:
                    raise Rejected("the workspace owner is always a member")
                if target["access_level"] == "pending":
                    raise NotFound(CANDIDATE_MISSING)
                if login is not None or require_admission:
                    admitted = conn.execute(
                        "SELECT 1 FROM waitlist_admissions WHERE tenant_id = %s "
                        "AND (%s OR admitted_by = %s) FOR SHARE",
                        (
                            target_tenant_id,
                            login is not None,
                            context["owner_tenant_id"],
                        ),
                    ).fetchone()
                    if admitted is None:
                        raise NotFound(CANDIDATE_MISSING)
                viewer = conn.execute(
                    """
                    SELECT 1 FROM workspace_viewers
                     WHERE workspace_id = %s AND tenant_id = %s
                    """,
                    (self.workspace_id, target_tenant_id),
                ).fetchone()
                if viewer is not None:
                    raise Rejected("remove Viewer access first")
                changed = conn.execute(
                    """
                    INSERT INTO project_members
                                (workspace_id, project_id, tenant_id, granted_by)
                         VALUES (%s, %s, %s, %s)
                    ON CONFLICT DO NOTHING
                      RETURNING project_id
                    """,
                    (
                        self.workspace_id,
                        project_id,
                        target_tenant_id,
                        actor_tenant_id,
                    ),
                ).fetchone()
            else:
                changed = conn.execute(
                    """
                    DELETE FROM project_members
                     WHERE workspace_id = %s AND project_id = %s AND tenant_id = %s
                 RETURNING project_id
                    """,
                    (self.workspace_id, project_id, target_tenant_id),
                ).fetchone()
                if changed is not None:
                    ProjectRunnerStore(self.db, self.workspace_id).detach_for_member(
                        conn,
                        project_id,
                        target_tenant_id,
                        actor_tenant_id=actor_tenant_id,
                    )

            if changed is None:
                return target_tenant_id, False
            conn.execute(
                """
                INSERT INTO audit_log (workspace_id, tenant_id, action, detail)
                VALUES (%s, %s, %s, %s)
                """,
                (
                    self.workspace_id,
                    actor_tenant_id,
                    {
                        "grant": "project.member.granted",
                        "revoke": "project.member.revoked",
                    }[transition],
                    Jsonb(
                        {
                            "project_id": project_id,
                            "target_tenant_id": target_tenant_id,
                            "target_github_user_id": int(
                                context["target_github_user_id"]
                            ),
                            "actor_tenant_id": actor_tenant_id,
                        }
                    ),
                ),
            )
        return target_tenant_id, True

    @staticmethod
    def _resolve_login(conn: Any, login: str) -> Any:
        """Lock before the project; ambiguous names fail before admission."""
        rows = conn.execute(
            """
            SELECT id, github_user_id, access_level FROM tenants
             WHERE lower(login) = lower(%s)
             ORDER BY id LIMIT 2
               FOR NO KEY UPDATE
            """,
            (login,),
        ).fetchall()
        if len(rows) != 1:
            raise NotFound(CANDIDATE_MISSING)
        return rows[0]
