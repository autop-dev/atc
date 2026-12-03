"""Workspace-scoped store: organisations, repo coverage, projects.

Tenancy by construction (FR-007, User Story 2 scenario 5): a `WorkspaceStore`
cannot be built without a workspace id, and every statement in this module
filters on `self.workspace_id`. A foreign id therefore resolves to `NotFound`
exactly like a nonexistent one, and the API turns both into the same 404.

The organisation rules of decision D-B are enforced here, inside the same
transaction that writes the project, so they cannot be raced past:

* the organisation is linked to this workspace with role `admin`;
* the board number/node id was verified against that organisation by the
  caller (a GitHub read; the store cannot do network I/O in a transaction);
* every repo and the control repo belong to that organisation, and every
  product repo is covered by live installations of all three Apps. A control
  repo not yet covered is accepted: the project then waits `paused` with
  `coverage.CONTROL_UNCOVERED` until the plane sees it covered (spec 032 US2).
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from typing import Any

import psycopg
from psycopg.types.json import Jsonb

from atc.db import Conflict, Database, NotFound, Rejected
from atc.store import coverage, incidents, intake
from atc.store.identity import valid_uuid
from atc.store.records import APPS, Installation, Org, Project, Repo, Workspace

OWNERSHIP_LOST = "ownership_lost"
_WAITING = ("paused", coverage.CONTROL_UNCOVERED)
_PLANE_REASONS = {OWNERSHIP_LOST, coverage.CONTROL_UNCOVERED}
_SLUG = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}$")


class WorkspaceStore:
    def __init__(self, db: Database, workspace_id: str):
        if not valid_uuid(workspace_id):
            raise NotFound("workspace does not exist")
        self.db = db
        self.workspace_id = str(workspace_id)

    # ── the workspace itself ─────────────────────────────────────────────────

    def workspace(self) -> Workspace:
        with self.db.transaction() as conn:
            row = conn.execute(
                "SELECT * FROM workspaces WHERE id = %s", (self.workspace_id,)
            ).fetchone()
        if row is None:
            raise NotFound("workspace does not exist")
        return Workspace(
            id=str(row["id"]),
            tenant_id=str(row["tenant_id"]),
            name=row["name"],
            is_default=bool(row["is_default"]),
        )

    def rename(self, name: str) -> Workspace:
        name = name.strip()
        if not 1 <= len(name) <= 100:
            raise Rejected("workspace name must be 1-100 characters")
        with self.db.transaction() as conn:
            conn.execute(
                "UPDATE workspaces SET name = %s, updated_at = CURRENT_TIMESTAMP "
                "WHERE id = %s",
                (name, self.workspace_id),
            )
        return self.workspace()

    # ── organisations ────────────────────────────────────────────────────────

    def link_org(self, account_id: int, role: str) -> Org:
        """Link (or refresh) an organisation after a live ownership check."""
        with self.db.transaction() as conn:
            account = conn.execute(
                "SELECT type FROM github_accounts WHERE id = %s", (account_id,)
            ).fetchone()
            if account is None:
                raise NotFound("organisation does not exist")
            if account["type"] != "Organization":
                raise Rejected(
                    "personal accounts cannot be linked; use an organisation"
                )
            coverage.serialize(conn, account_id)  # before the org row lock
            conn.execute(
                """
                INSERT INTO workspace_orgs (workspace_id, account_id, role)
                VALUES (%s, %s, %s)
                ON CONFLICT (workspace_id, account_id) DO UPDATE
                SET role = EXCLUDED.role, verified_at = CURRENT_TIMESTAMP
                """,
                (self.workspace_id, account_id, role),
            )
            self._apply_ownership(conn, account_id, role)
        return self.org(account_id)

    def set_org_role(self, account_id: int, role: str) -> list[dict]:
        """Record a re-verified role; losing `admin` pauses the org's projects.
        Returns the coverage changes a restored ownership made (to prepare
        once this commits, `prepare.plan_resumed`)."""
        with self.db.transaction() as conn:
            coverage.serialize(conn, account_id)  # before the org row lock
            updated = conn.execute(
                "UPDATE workspace_orgs SET role = %s, verified_at = CURRENT_TIMESTAMP "
                "WHERE workspace_id = %s AND account_id = %s",
                (role, self.workspace_id, account_id),
            ).rowcount
            if not updated:
                raise NotFound("organisation does not exist")
            return self._apply_ownership(conn, account_id, role)

    def _apply_ownership(self, conn: Any, account_id: int, role: str) -> list[dict]:
        if role == "admin":
            # Resume only what *this* rule paused; a tenant's manual pause stays.
            conn.execute(
                "UPDATE projects SET status = 'active', paused_reason = NULL, "
                "updated_at = CURRENT_TIMESTAMP WHERE workspace_id = %s "
                "AND account_id = %s AND status = 'paused' AND paused_reason = %s",
                (self.workspace_id, account_id, OWNERSHIP_LOST),
            )
            # A resumed project whose control repo lost coverage meanwhile
            # waits again; one paused for coverage resumes once covered.
            return coverage.reconcile_workspace(conn, self.workspace_id, account_id)
        conn.execute(
            "UPDATE projects SET status = 'paused', paused_reason = %s, "
            "updated_at = CURRENT_TIMESTAMP WHERE workspace_id = %s "
            "AND account_id = %s AND status = 'active'",
            (OWNERSHIP_LOST, self.workspace_id, account_id),
        )
        return []

    def unlink_org(self, account_id: int) -> None:
        with self.db.transaction() as conn:
            try:
                deleted = conn.execute(
                    "DELETE FROM workspace_orgs WHERE workspace_id = %s "
                    "AND account_id = %s",
                    (self.workspace_id, account_id),
                ).rowcount
            except psycopg.errors.ForeignKeyViolation as exc:
                raise Conflict("delete this organisation's projects first") from exc
        if not deleted:
            raise NotFound("organisation does not exist")

    def orgs(self) -> list[Org]:
        with self.db.transaction() as conn:
            rows = conn.execute(
                """
                SELECT o.account_id, a.login, o.role, o.verified_at
                FROM workspace_orgs o JOIN github_accounts a ON a.id = o.account_id
                WHERE o.workspace_id = %s ORDER BY lower(a.login)
                """,
                (self.workspace_id,),
            ).fetchall()
            return [self._org(conn, row) for row in rows]

    def org(self, account_id: int) -> Org:
        with self.db.transaction() as conn:
            row = self._org_row(conn, account_id)
            return self._org(conn, row)

    def _org_row(self, conn: Any, account_id: int) -> Mapping[str, Any]:
        row = conn.execute(
            """
            SELECT o.account_id, a.login, o.role, o.verified_at
            FROM workspace_orgs o JOIN github_accounts a ON a.id = o.account_id
            WHERE o.workspace_id = %s AND o.account_id = %s
            """,
            (self.workspace_id, account_id),
        ).fetchone()
        if row is None:
            raise NotFound("organisation does not exist")
        return row

    def _org(self, conn: Any, row: Mapping[str, Any]) -> Org:
        return Org(
            account_id=int(row["account_id"]),
            login=row["login"],
            role=row["role"],
            verified_at=row["verified_at"],
            installations=self._installations(conn, int(row["account_id"])),
        )

    @staticmethod
    def _installations(conn: Any, account_id: int) -> dict[str, Installation | None]:
        rows = conn.execute(
            """
            SELECT i.*, a.login AS account_login, a.type AS account_type
            FROM app_installations i JOIN github_accounts a ON a.id = i.account_id
            WHERE i.account_id = %s AND i.status <> 'deleted'
            """,
            (account_id,),
        ).fetchall()
        found: dict[str, Installation | None] = dict.fromkeys(APPS)
        for r in rows:
            found[r["app"]] = Installation(
                installation_id=int(r["installation_id"]),
                app=r["app"],
                account_id=int(r["account_id"]),
                account_login=r["account_login"],
                account_type=r["account_type"],
                repository_selection=r["repository_selection"],
                status=r["status"],
                status_reason=r["status_reason"],
                permissions=dict(r["permissions"] or {}),
            )
        return found

    # ── repositories and coverage ────────────────────────────────────────────

    def org_repos(self, account_id: int) -> list[Repo]:
        with self.db.transaction() as conn:
            self._org_row(conn, account_id)
            return self._repos(conn, account_id)

    def org_repo(self, account_id: int, repo_id: int) -> Repo:
        with self.db.transaction() as conn:
            self._org_row(conn, account_id)
            found = self._repos(conn, account_id, [repo_id])
        if not found:
            raise NotFound("repository does not exist")
        return found[0]

    def record_created_repo(
        self, account_id: int, repo: Mapping[str, Any], installation_id: int
    ) -> Any:
        """A repository the plane created on the org (US3): its facts and the
        audit row together, before anything else can fail. Returns the ATC
        installation's coverage version for `sync_installation_repos`."""
        with self.db.transaction() as conn:
            org = self._org_row(conn, account_id)
            intake.upsert_repo(conn, account_id, repo)
            conn.execute(
                "INSERT INTO audit_log (workspace_id, action, detail) "
                "VALUES (%s, %s, %s)",
                (
                    self.workspace_id,
                    "control_repo_created",
                    Jsonb(
                        {
                            "org": org["login"],
                            "repo": repo["full_name"],
                            "repo_id": int(repo["id"]),
                        }
                    ),
                ),
            )
            return self._installation_version(conn, account_id, installation_id)

    def installation_version(self, account_id: int, installation_id: int) -> Any:
        """The installation's coverage version, read anew after a superseded
        `sync_installation_repos` so the caller can re-read against it."""
        with self.db.transaction() as conn:
            self._org_row(conn, account_id)
            return self._installation_version(conn, account_id, installation_id)

    @staticmethod
    def _installation_version(conn: Any, account_id: int, installation_id: int) -> Any:
        """The installation's `updated_at` and the repository fence: a
        repository delivery (a transfer) changes no installation row, so a
        repository row written at or after `fence` keeps its newer facts
        (`intake.upsert_repo`). The listing is read after both."""
        return conn.execute(
            "SELECT clock_timestamp() AS fence, (SELECT updated_at "
            "FROM app_installations WHERE installation_id = %s "
            "AND account_id = %s) AS updated_at",
            (installation_id, account_id),
        ).fetchone()

    def sync_installation_repos(
        self,
        account_id: int,
        installation_id: int,
        synced_repos: list[Mapping[str, Any]],
        seen: Any,
    ) -> list[dict] | None:
        """Replace the installation's repo set with a list read after `seen`,
        only if no webhook or other sync has touched the installation since:
        a newer committed change wins over this older read (None). Reconciles
        the organisation's projects in the same transaction, as a delivery
        would, and returns the coverage changes (to prepare once this
        commits, `prepare.plan_resumed`)."""
        with self.db.transaction() as conn:
            # The coverage lock before the installation row lock, the order
            # every installation delivery and the sweep's refresh take.
            coverage.serialize(conn, account_id)
            self._org_row(conn, account_id)
            fenced = conn.execute(
                "UPDATE app_installations SET updated_at = CURRENT_TIMESTAMP "
                "WHERE installation_id = %s AND account_id = %s AND updated_at = %s",
                (installation_id, account_id, seen["updated_at"]),
            ).rowcount
            if not fenced:
                return None
            intake.replace_installation_repos(
                conn, installation_id, account_id, synced_repos, seen["fence"]
            )
            return coverage.reconcile_account(conn, account_id)

    def _repos(
        self, conn: Any, account_id: int, repo_ids: Iterable[int] | None = None
    ) -> list[Repo]:
        """Repos of one linked org with per-App coverage.

        Coverage for an App = a live, *active* installation on the org that
        either covers all repositories or lists this one. An installation-wide
        "all" selection covers repos created after install, which GitHub does
        not announce through installation_repositories; a repo its re-read
        listing omitted (`absent_since`) is covered by nothing.
        """
        params: list[Any] = [account_id]
        where = "r.account_id = %s"
        if repo_ids is not None:
            where += " AND r.id = ANY(%s)"
            params.append([int(r) for r in repo_ids])
        rows = conn.execute(
            f"""
            SELECT r.id, r.account_id, r.full_name, r.private, r.archived,
                   COALESCE(array_agg(i.app) FILTER (WHERE i.app IS NOT NULL),
                            '{{}}') AS apps
            FROM github_repos r
            LEFT JOIN app_installations i
              ON i.account_id = r.account_id AND i.status = 'active'
             AND r.absent_since IS NULL
             AND (i.repository_selection = 'all' OR EXISTS (
                    SELECT 1 FROM installation_repos ir
                    WHERE ir.installation_id = i.installation_id
                      AND ir.repo_id = r.id))
            WHERE {where}
            GROUP BY r.id ORDER BY lower(r.full_name)
            """,  # `where` is assembled from constants above, never input
            params,
        ).fetchall()
        return [
            Repo(
                id=int(r["id"]),
                account_id=int(r["account_id"]),
                full_name=r["full_name"],
                private=bool(r["private"]),
                archived=bool(r["archived"]),
                coverage={app: app in r["apps"] for app in APPS},
            )
            for r in rows
        ]

    # ── projects ─────────────────────────────────────────────────────────────

    def projects(self) -> list[Project]:
        with self.db.transaction() as conn:
            return self.projects_in(conn)

    def projects_in(self, conn: Any) -> list[Project]:
        """`projects` inside the caller's transaction."""
        ids = conn.execute(
            "SELECT id FROM projects WHERE workspace_id = %s ORDER BY created_at",
            (self.workspace_id,),
        ).fetchall()
        return [self._project(conn, str(r["id"])) for r in ids]

    def project(self, project_id: str) -> Project:
        if not valid_uuid(project_id):
            raise NotFound("project does not exist")
        with self.db.transaction() as conn:
            return self._project(conn, project_id)

    def _project(self, conn: Any, project_id: str) -> Project:
        row = conn.execute(
            """
            SELECT p.*, a.login AS org_login FROM projects p
            JOIN github_accounts a ON a.id = p.account_id
            WHERE p.workspace_id = %s AND p.id = %s
            """,
            (self.workspace_id, project_id),
        ).fetchone()
        if row is None:
            raise NotFound("project does not exist")
        repos = conn.execute(
            "SELECT repo_id FROM project_repos WHERE workspace_id = %s "
            "AND project_id = %s ORDER BY repo_id",
            (self.workspace_id, project_id),
        ).fetchall()
        return Project(
            id=str(row["id"]),
            workspace_id=str(row["workspace_id"]),
            account_id=int(row["account_id"]),
            org_login=row["org_login"],
            name=row["name"],
            slug=row["slug"],
            status=row["status"],
            paused_reason=row["paused_reason"],
            board_number=int(row["board_number"]),
            board_node_id=row["board_node_id"],
            control_repo_id=int(row["control_repo_id"]),
            repo_ids=tuple(int(r["repo_id"]) for r in repos),
            config=dict(row["config"]),
            config_version=int(row["config_version"]),
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )

    def _check_binding(
        self, conn: Any, account_id: int, repo_ids: list[int], control_repo_id: int
    ) -> bool:
        """D-B inside the writing transaction: owned org, org repos, full
        coverage of the product repos. Returns whether the control repo is
        covered."""
        # Coverage is read under the org's coverage lock (taken before the org
        # row lock, as every writer does), so a delivery that completes it
        # either commits first or reconciles this project after.
        coverage.serialize(conn, account_id)
        org = conn.execute(
            "SELECT role FROM workspace_orgs WHERE workspace_id = %s "
            "AND account_id = %s FOR SHARE",
            (self.workspace_id, account_id),
        ).fetchone()
        if org is None:
            raise NotFound("organisation does not exist")
        if org["role"] != "admin":
            raise Rejected("you must be an owner of the organisation")
        if not repo_ids:
            raise Rejected("a project needs at least one repository")
        wanted = {*repo_ids, control_repo_id}
        repos = {r.id: r for r in self._repos(conn, account_id, wanted)}
        outside = wanted - set(repos)
        if outside:
            # Same message whether the repo is another org's, a personal
            # account's, or unknown: nothing about other tenants leaks.
            raise Rejected(
                "every repository must belong to the project's organisation: "
                + ", ".join(str(r) for r in sorted(outside))
            )
        # A repo the re-read listings omitted (`absent_since`) is known to be
        # deleted or transferred: no binding, not even a waiting control repo.
        absent = conn.execute(
            "SELECT full_name FROM github_repos WHERE id = ANY(%s) "
            "AND absent_since IS NOT NULL ORDER BY lower(full_name)",
            (sorted(wanted),),
        ).fetchall()
        if absent:
            raise Rejected(
                "these repositories are no longer in the organisation: "
                + ", ".join(r["full_name"] for r in absent)
            )
        # A product repo must be covered even when it is also the control repo.
        uncovered = sorted(
            repos[r].full_name for r in set(repo_ids) if not repos[r].covered
        )
        if uncovered:
            raise Rejected(
                "install all three Autop Apps on these repositories first: "
                + ", ".join(uncovered)
            )
        return repos[control_repo_id].covered

    def create_project(
        self,
        *,
        name: str,
        slug: str,
        account_id: int,
        board_number: int,
        board_node_id: str,
        control_repo_id: int,
        repo_ids: list[int],
        config: Mapping[str, Any],
    ) -> Project:
        _validate_names(name, slug)
        with self.db.transaction() as conn:
            covered = self._check_binding(conn, account_id, repo_ids, control_repo_id)
            status, reason = ("active", None) if covered else _WAITING
            try:
                with conn.transaction():  # savepoint: map the race loser cleanly
                    row = conn.execute(
                        """
                        INSERT INTO projects (
                            workspace_id, account_id, name, slug, board_number,
                            board_node_id, control_repo_id, config, status,
                            paused_reason
                        ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                        RETURNING id
                        """,
                        (
                            self.workspace_id,
                            account_id,
                            name.strip(),
                            slug,
                            board_number,
                            board_node_id,
                            control_repo_id,
                            Jsonb(dict(config)),
                            status,
                            reason,
                        ),
                    ).fetchone()
            except psycopg.errors.UniqueViolation as exc:
                raise Conflict("a project with this slug already exists") from exc
            project_id = str(row["id"])
            self._set_repos(conn, project_id, repo_ids)
            return self._project(conn, project_id)

    def update_project(self, project_id: str, **changes: Any) -> Project:
        """Apply a partial update; binding rules are re-checked on every change."""
        if not valid_uuid(project_id):
            raise NotFound("project does not exist")
        with self.db.transaction() as conn:
            owner = conn.execute(
                "SELECT account_id FROM projects WHERE workspace_id = %s AND id = %s",
                (self.workspace_id, project_id),
            ).fetchone()
            if owner is None:
                raise NotFound("project does not exist")
            # The coverage lock before the row lock: a delivery's
            # reconciliation takes them in this order too.
            coverage.serialize(conn, int(owner["account_id"]))
            current = conn.execute(
                "SELECT * FROM projects WHERE workspace_id = %s AND id = %s FOR UPDATE",
                (self.workspace_id, project_id),
            ).fetchone()
            if current is None:
                raise NotFound("project does not exist")
            project = self._project(conn, project_id)
            name = changes.get("name", project.name)
            _validate_names(name, project.slug)
            repo_ids = list(changes.get("repo_ids", project.repo_ids))
            control = changes.get("control_repo_id", project.control_repo_id)
            covered = None
            if {"repo_ids", "control_repo_id"} & set(changes):
                covered = self._check_binding(
                    conn, project.account_id, repo_ids, control
                )
            status, reason = project.status, project.paused_reason
            if "status" in changes:
                if changes["status"] == "active" and reason == OWNERSHIP_LOST:
                    raise Rejected("ownership of the organisation must be restored")
                if changes["status"] == "active" and project.status != "active":
                    owned = conn.execute(
                        "SELECT role FROM workspace_orgs WHERE workspace_id = %s "
                        "AND account_id = %s",
                        (self.workspace_id, project.account_id),
                    ).fetchone()
                    if owned is None or owned["role"] != "admin":
                        # A project waiting for coverage while ownership was
                        # lost keeps its reason; ownership still gates it.
                        raise Rejected("ownership of the organisation must be restored")
                    if covered is None:
                        covered = self._control_covered(
                            conn, project.account_id, control
                        )
                    if not covered:
                        raise Rejected(
                            "the control repository must be covered by all "
                            "three Autop Apps first"
                        )
                status = changes["status"]
                reason = changes.get("paused_reason") if status == "paused" else None
                plane = _PLANE_REASONS & {reason, project.paused_reason}
                if status == "paused" and reason != project.paused_reason and plane:
                    # The plane's own rules set and lift these; a tenant's
                    # pause must neither pose as one nor replace one.
                    raise Rejected("this pause reason is reserved for Autop")
            if control != project.control_repo_id:
                # A new control repo re-applies the coverage rule to it.
                if not covered and status == "active":
                    status, reason = _WAITING
                elif covered and (status, reason) == _WAITING:
                    status, reason = "active", None
            config = changes.get("config", project.config)
            conn.execute(
                """
                UPDATE projects SET name = %s, control_repo_id = %s,
                    board_number = %s, board_node_id = %s, status = %s,
                    paused_reason = %s, config = %s,
                    config_version = config_version + %s,
                    updated_at = CURRENT_TIMESTAMP
                WHERE workspace_id = %s AND id = %s
                """,
                (
                    name.strip(),
                    control,
                    changes.get("board_number", project.board_number),
                    changes.get("board_node_id", project.board_node_id),
                    status,
                    reason,
                    Jsonb(dict(config)),
                    1 if "config" in changes else 0,
                    self.workspace_id,
                    project_id,
                ),
            )
            if "repo_ids" in changes:
                self._set_repos(conn, project_id, repo_ids)
            if {"repo_ids", "control_repo_id"} & set(changes):
                # Imported here to keep the workspace and attachment stores acyclic.
                from atc.store.project_runners import ProjectRunnerStore

                ProjectRunnerStore(self.db, self.workspace_id).recompute_for_project(
                    conn, project_id
                )
            if changes.get("status") == "active":
                # The operator's resume (also of a project only held, never
                # paused) lifts every credential hold in this transaction
                # (core 5885ecf `resume_credential_pauses`).
                incidents.clear_project(conn, self.workspace_id, project_id)
            return self._project(conn, project_id)

    def _control_covered(self, conn: Any, account_id: int, repo_id: int) -> bool:
        repos = self._repos(conn, account_id, [repo_id])
        return bool(repos) and repos[0].covered

    def reconcile_control_coverage(self) -> list[dict]:
        """Re-apply the control-coverage rule to this workspace's projects in
        every linked organisation (the sweep's re-read, spec 032 US2)."""
        with self.db.transaction() as conn:
            rows = conn.execute(
                "SELECT account_id FROM workspace_orgs WHERE workspace_id = %s "
                "ORDER BY account_id",
                (self.workspace_id,),
            ).fetchall()
            changes: list[dict] = []
            for row in rows:
                changes += coverage.reconcile_workspace(
                    conn, self.workspace_id, int(row["account_id"])
                )
            return changes

    def delete_project(self, project_id: str) -> None:
        if not valid_uuid(project_id):
            raise NotFound("project does not exist")
        with self.db.transaction() as conn:
            project = conn.execute(
                "SELECT 1 FROM projects WHERE workspace_id = %s AND id = %s FOR UPDATE",
                (self.workspace_id, project_id),
            ).fetchone()
            if project is None:
                raise NotFound("project does not exist")
            # Imported here to keep the workspace and attachment stores acyclic.
            from atc.store.project_runners import ProjectRunnerStore

            ProjectRunnerStore(self.db, self.workspace_id).detach_for_project(
                conn, project_id
            )
            deleted = conn.execute(
                "DELETE FROM projects WHERE workspace_id = %s AND id = %s",
                (self.workspace_id, project_id),
            ).rowcount
        if not deleted:
            raise NotFound("project does not exist")

    def _set_repos(self, conn: Any, project_id: str, repo_ids: Iterable[int]) -> None:
        conn.execute(
            "DELETE FROM project_repos WHERE workspace_id = %s AND project_id = %s",
            (self.workspace_id, project_id),
        )
        for repo_id in sorted(set(repo_ids)):
            conn.execute(
                "INSERT INTO project_repos (workspace_id, project_id, repo_id) "
                "VALUES (%s, %s, %s)",
                (self.workspace_id, project_id, int(repo_id)),
            )


def _validate_names(name: str, slug: str) -> None:
    if not 1 <= len(name.strip()) <= 100:
        raise Rejected("project name must be 1-100 characters")
    if not _SLUG.match(slug):
        raise Rejected("slug must be lowercase letters, digits and dashes (max 63)")
