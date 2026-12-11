"""Workspace-scoped runner attachments and their shadow runner rows."""

from __future__ import annotations

import dataclasses
import datetime as dt
from collections.abc import Mapping
from typing import Any

import psycopg
from psycopg.types.json import Jsonb

from atc.db import Database, NotFound, Rejected
from atc.store.identity import valid_uuid
from atc.store.runners import RunnerStore, _inventory, _last_report, status


@dataclasses.dataclass(frozen=True)
class Attached:
    created: bool
    shadow_id: str


@dataclasses.dataclass(frozen=True)
class ServingOwner:
    login: str
    avatar_url: str | None


@dataclasses.dataclass(frozen=True)
class Serving:
    runner_id: str
    name: str
    status: str
    runtimes: tuple[str, ...]
    tools: tuple[str, ...]
    last_seen_at: dt.datetime | None
    attached: bool
    mine: bool
    owner: ServingOwner
    project_max_jobs: int | None
    runner_max_jobs: int


class ProjectRunnerStore:
    def __init__(self, db: Database, workspace_id: str):
        if not valid_uuid(workspace_id):
            raise NotFound("workspace does not exist")
        self.db, self.workspace_id = db, str(workspace_id)

    def attach(
        self,
        project_id: str,
        runner_workspace_id: str,
        runner_id: str,
        *,
        actor_tenant_id: str,
    ) -> Attached:
        if not all(
            valid_uuid(v)
            for v in (project_id, runner_workspace_id, runner_id, actor_tenant_id)
        ):
            raise NotFound("project or runner does not exist")
        with self.db.transaction() as conn:
            # Take attached_by's foreign-key lock before the project lock, in
            # revocation's tenant-first order. Revocation's NO KEY UPDATE does
            # not conflict with KEY SHARE, so this is defence in depth, not
            # the deadlock fix (see PlatformMemberStore.revoke).
            actor = conn.execute(
                "SELECT 1 FROM tenants WHERE id = %s FOR KEY SHARE",
                (actor_tenant_id,),
            ).fetchone()
            if actor is None:
                raise NotFound("project or runner does not exist")
            project = conn.execute(
                "SELECT 1 FROM projects WHERE workspace_id = %s AND id = %s FOR UPDATE",
                (self.workspace_id, project_id),
            ).fetchone()
            if project is None:
                raise NotFound("project or runner does not exist")
            source = conn.execute(
                """SELECT r.*, rw.tenant_id AS runner_owner_tenant_id,
                          owner.login AS owner_login
                     FROM projects p JOIN workspaces pw ON pw.id = p.workspace_id
                     JOIN workspaces rw ON rw.id = %s AND rw.tenant_id = %s
                     JOIN tenants owner ON owner.id = rw.tenant_id
                     JOIN runners r ON r.workspace_id = rw.id AND r.id = %s
                    WHERE p.workspace_id = %s AND p.id = %s
                      AND (pw.tenant_id = %s OR EXISTS (
                          SELECT 1 FROM project_members m
                           WHERE m.workspace_id = p.workspace_id
                             AND m.project_id = p.id AND m.tenant_id = %s))
                      AND r.revoked_at IS NULL AND r.source_runner_id IS NULL
                      FOR UPDATE OF r""",
                (
                    runner_workspace_id,
                    actor_tenant_id,
                    runner_id,
                    self.workspace_id,
                    project_id,
                    actor_tenant_id,
                    actor_tenant_id,
                ),
            ).fetchone()
            if source is None:
                raise NotFound("project or runner does not exist")
            if runner_workspace_id == self.workspace_id:
                raise Rejected("your runners serve this project through their policy")
            changed = conn.execute(
                """INSERT INTO project_runners
                           (workspace_id, project_id, runner_workspace_id,
                            runner_id, attached_by)
                    VALUES (%s, %s, %s, %s, %s) ON CONFLICT DO NOTHING
                 RETURNING runner_id""",
                (
                    self.workspace_id,
                    project_id,
                    runner_workspace_id,
                    runner_id,
                    actor_tenant_id,
                ),
            ).fetchone()
            if changed is None:
                shadow = self._shadow(conn, runner_workspace_id, runner_id)
                if shadow is None:
                    raise RuntimeError("runner attachment has no shadow")
                return Attached(False, str(shadow["id"]))
            shadow_id = self._ensure_shadow(conn, source)
            self._recompute(conn, shadow_id)
            self._audit(
                conn,
                "project.runner.attached",
                actor_tenant_id,
                project_id,
                runner_workspace_id,
                runner_id,
                shadow_id,
                str(source["runner_owner_tenant_id"]),
            )
            return Attached(True, shadow_id)

    def detach(self, project_id: str, runner_id: str, *, actor_tenant_id: str) -> bool:
        if not all(valid_uuid(v) for v in (project_id, runner_id, actor_tenant_id)):
            raise NotFound("project or runner does not exist")
        with self.db.transaction() as conn:
            # Take the audit actor's foreign-key lock before the project lock,
            # in revocation's tenant-first order. Defence in depth, as in
            # attach: revocation's NO KEY UPDATE does not block KEY SHARE.
            actor = conn.execute(
                "SELECT 1 FROM tenants WHERE id = %s FOR KEY SHARE",
                (actor_tenant_id,),
            ).fetchone()
            if actor is None:
                raise NotFound("project or runner does not exist")
            row = conn.execute(
                """SELECT pw.tenant_id AS project_owner_tenant_id,
                          r.workspace_id AS runner_workspace_id,
                          rw.tenant_id AS runner_owner_tenant_id
                     FROM projects p JOIN workspaces pw ON pw.id = p.workspace_id
                LEFT JOIN runners r ON r.id = %s AND r.source_runner_id IS NULL
                LEFT JOIN workspaces rw ON rw.id = r.workspace_id
                    WHERE p.workspace_id = %s AND p.id = %s FOR UPDATE OF p""",
                (runner_id, self.workspace_id, project_id),
            ).fetchone()
            if row is None or (
                str(row["project_owner_tenant_id"]) != actor_tenant_id
                and str(row["runner_owner_tenant_id"]) != actor_tenant_id
            ):
                raise NotFound("project or runner does not exist")
            return self._delete(
                conn,
                project_id,
                str(row["runner_workspace_id"]),
                runner_id,
                actor_tenant_id,
                str(row["runner_owner_tenant_id"]),
            )

    def detach_for_member(
        self,
        conn: Any,
        project_id: str,
        tenant_id: str,
        *,
        actor_tenant_id: str | None = None,
    ) -> None:
        rows = conn.execute(
            """SELECT a.runner_workspace_id, a.runner_id
                 FROM project_runners a JOIN workspaces w
                   ON w.id = a.runner_workspace_id
                WHERE a.workspace_id = %s AND a.project_id = %s
                  AND w.tenant_id = %s""",
            (self.workspace_id, project_id, tenant_id),
        ).fetchall()
        for row in rows:
            self._delete(
                conn,
                project_id,
                str(row["runner_workspace_id"]),
                str(row["runner_id"]),
                actor_tenant_id or tenant_id,
                tenant_id,
            )

    def detach_for_project(self, conn: Any, project_id: str) -> None:
        conn.execute(
            "DELETE FROM project_runner_limits WHERE workspace_id = %s "
            "AND project_id = %s",
            (self.workspace_id, project_id),
        )
        rows = conn.execute(
            """DELETE FROM project_runners
                WHERE workspace_id = %s AND project_id = %s
            RETURNING runner_workspace_id, runner_id""",
            (self.workspace_id, project_id),
        ).fetchall()
        for row in rows:
            self._after_delete(
                conn, str(row["runner_workspace_id"]), str(row["runner_id"])
            )

    def serving(
        self, project_id: str, *, viewer_tenant_id: str, online_window: int
    ) -> list[Serving]:
        if not valid_uuid(project_id) or not valid_uuid(viewer_tenant_id):
            raise NotFound("project does not exist")
        with self.db.transaction() as conn:
            project = conn.execute(
                """SELECT p.control_repo_id,
                          COALESCE(array_agg(pr.repo_id) FILTER
                              (WHERE pr.repo_id IS NOT NULL), '{}') AS repo_ids
                     FROM projects p LEFT JOIN project_repos pr
                       ON pr.workspace_id = p.workspace_id AND pr.project_id = p.id
                    WHERE p.workspace_id = %s AND p.id = %s GROUP BY p.id""",
                (self.workspace_id, project_id),
            ).fetchone()
            if project is None:
                raise NotFound("project does not exist")
            repo_ids = {int(project["control_repo_id"])} | set(project["repo_ids"])
            rows = conn.execute(
                """SELECT r.id, r.source_workspace_id, r.source_runner_id,
                          (r.source_runner_id IS NOT NULL) AS attached,
                          w.tenant_id AS owner_tenant_id, t.login, t.avatar_url,
                          pl.max_jobs AS project_max_jobs
                     FROM runners r JOIN workspaces w
                       ON w.id = COALESCE(r.source_workspace_id, r.workspace_id)
                     JOIN tenants t ON t.id = w.tenant_id
                LEFT JOIN project_runners a
                       ON a.workspace_id = r.workspace_id AND a.project_id = %s
                      AND a.runner_workspace_id = r.source_workspace_id
                      AND a.runner_id = r.source_runner_id
                LEFT JOIN project_runner_limits pl
                       ON pl.workspace_id = r.workspace_id AND pl.project_id = %s
                      AND pl.runner_workspace_id = COALESCE(
                          r.source_workspace_id, r.workspace_id)
                      AND pl.runner_id = COALESCE(r.source_runner_id, r.id)
                    WHERE r.workspace_id = %s
                      AND (r.source_runner_id IS NULL OR a.runner_id IS NOT NULL)""",
                (project_id, project_id, self.workspace_id),
            ).fetchall()
            runners = RunnerStore(self.db, self.workspace_id)
            result = []
            for row in rows:
                runner = runners.runner_in(conn, str(row["id"]))
                attached = bool(row["attached"])
                if not attached and not (
                    runners.permitted_repo_ids(conn, runner) & repo_ids
                ):
                    continue
                runtime_runner = runner
                if attached:
                    runtime_runner = RunnerStore(
                        self.db, str(row["source_workspace_id"])
                    ).runner_in(conn, str(row["source_runner_id"]))
                result.append(
                    Serving(
                        str(row["source_runner_id"]) if attached else runner.id,
                        runner.name,
                        status(runtime_runner, online_window),
                        tuple(runtime_runner.capabilities.get("runtimes") or ()),
                        tuple(runtime_runner.capabilities.get("tools") or ()),
                        runtime_runner.last_seen_at,
                        attached,
                        str(row["owner_tenant_id"]) == viewer_tenant_id,
                        ServingOwner(row["login"], row["avatar_url"]),
                        int(row["project_max_jobs"])
                        if row["project_max_jobs"] is not None
                        else None,
                        runtime_runner.max_concurrent_jobs,
                    )
                )
        return sorted(result, key=lambda item: (item.attached, item.name.lower()))

    def set_limit(
        self,
        project_id: str,
        runner_id: str,
        max_jobs: int | None,
        *,
        actor_tenant_id: str,
        online_window: int,
    ) -> Serving:
        if not all(valid_uuid(v) for v in (project_id, runner_id, actor_tenant_id)):
            raise NotFound("project or runner does not exist")
        with self.db.transaction() as conn:
            project = conn.execute(
                "SELECT 1 FROM projects WHERE workspace_id = %s AND id = %s FOR UPDATE",
                (self.workspace_id, project_id),
            ).fetchone()
            if project is None:
                raise NotFound("project or runner does not exist")
            source = conn.execute(
                """SELECT r.id AS display_runner_id,
                          r.workspace_id AS runner_workspace_id
                     FROM runners r
                    WHERE r.workspace_id = %s AND r.id = %s
                      AND r.source_runner_id IS NULL
                      AND (r.policy->'repo_ids' IS NULL
                           OR jsonb_typeof(r.policy->'repo_ids') = 'null'
                           OR EXISTS (
                            SELECT 1 FROM (
                              SELECT control_repo_id AS repo_id FROM projects
                               WHERE workspace_id = %s AND id = %s
                              UNION SELECT repo_id FROM project_repos
                               WHERE workspace_id = %s AND project_id = %s
                            ) repos WHERE r.policy->'repo_ids' @> to_jsonb(repos.repo_id)))
                    UNION ALL
                   SELECT s.id AS display_runner_id, a.runner_workspace_id
                     FROM project_runners a JOIN runners s
                       ON s.workspace_id = a.workspace_id
                      AND s.source_workspace_id = a.runner_workspace_id
                      AND s.source_runner_id = a.runner_id
                    WHERE a.workspace_id = %s AND a.project_id = %s
                      AND a.runner_id = %s""",
                (
                    self.workspace_id,
                    runner_id,
                    self.workspace_id,
                    project_id,
                    self.workspace_id,
                    project_id,
                    self.workspace_id,
                    project_id,
                    runner_id,
                ),
            ).fetchone()
            if source is None:
                raise NotFound("project or runner does not exist")
            source_workspace_id = str(source["runner_workspace_id"])
            display = RunnerStore(self.db, self.workspace_id).runner_in(
                conn, str(source["display_runner_id"])
            )
            attached = source_workspace_id != self.workspace_id
            runtime_runner = (
                RunnerStore(self.db, source_workspace_id).runner_in(conn, runner_id)
                if attached
                else display
            )
            owner = conn.execute(
                "SELECT w.tenant_id, t.login, t.avatar_url FROM workspaces w "
                "JOIN tenants t ON t.id = w.tenant_id WHERE w.id = %s",
                (source_workspace_id,),
            ).fetchone()
            previous = conn.execute(
                "SELECT max_jobs FROM project_runner_limits WHERE workspace_id = %s "
                "AND project_id = %s AND runner_id = %s",
                (self.workspace_id, project_id, runner_id),
            ).fetchone()
            old = int(previous["max_jobs"]) if previous else None
            result = Serving(
                runner_id,
                display.name,
                status(runtime_runner, online_window),
                tuple(runtime_runner.capabilities.get("runtimes") or ()),
                tuple(runtime_runner.capabilities.get("tools") or ()),
                runtime_runner.last_seen_at,
                attached,
                str(owner["tenant_id"]) == actor_tenant_id,
                ServingOwner(owner["login"], owner["avatar_url"]),
                max_jobs,
                runtime_runner.max_concurrent_jobs,
            )
            if old != max_jobs and max_jobs is None:
                conn.execute(
                    "DELETE FROM project_runner_limits WHERE workspace_id = %s "
                    "AND project_id = %s AND runner_workspace_id = %s "
                    "AND runner_id = %s",
                    (
                        self.workspace_id,
                        project_id,
                        source_workspace_id,
                        runner_id,
                    ),
                )
            elif old != max_jobs:
                conn.execute(
                    """INSERT INTO project_runner_limits
                              (workspace_id, project_id, runner_workspace_id,
                               runner_id, max_jobs, updated_by)
                       VALUES (%s, %s, %s, %s, %s, %s)
                       ON CONFLICT (workspace_id, project_id, runner_id) DO UPDATE
                       SET runner_workspace_id = EXCLUDED.runner_workspace_id,
                           max_jobs = EXCLUDED.max_jobs,
                           updated_by = EXCLUDED.updated_by,
                           updated_at = CURRENT_TIMESTAMP""",
                    (
                        self.workspace_id,
                        project_id,
                        source_workspace_id,
                        runner_id,
                        max_jobs,
                        actor_tenant_id,
                    ),
                )
            conn.execute(
                "INSERT INTO audit_log (workspace_id, tenant_id, action, detail) "
                "VALUES (%s, %s, 'project.runner.limit_set', %s)",
                (
                    self.workspace_id,
                    actor_tenant_id,
                    Jsonb(
                        {
                            "project_id": project_id,
                            "runner_workspace_id": source_workspace_id,
                            "runner_id": runner_id,
                            "old": old,
                            "new": max_jobs,
                        }
                    ),
                ),
            )
        return result

    def _shadow(
        self, conn: Any, source_workspace_id: str, source_runner_id: str
    ) -> Mapping[str, Any] | None:
        return conn.execute(
            """SELECT id FROM runners WHERE workspace_id = %s
                  AND source_workspace_id = %s AND source_runner_id = %s
                  FOR UPDATE""",
            (self.workspace_id, source_workspace_id, source_runner_id),
        ).fetchone()

    def _ensure_shadow(self, conn: Any, source: Mapping[str, Any]) -> str:
        existing = self._shadow(conn, str(source["workspace_id"]), str(source["id"]))
        if existing:
            return str(existing["id"])
        base, suffix = f"{source['owner_login']}/{source['name']}", 1
        while True:
            name = base if suffix == 1 else f"{base} ({suffix})"
            try:
                with conn.transaction():
                    row = conn.execute(
                        """INSERT INTO runners
                           (workspace_id, name, status, policy, build_tag, last_seen_at,
                            os, arch, protocol, labels, max_concurrent_jobs,
                            registered_at, execution, helper,
                            source_workspace_id, source_runner_id)
                    VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                    RETURNING id""",
                        (
                            self.workspace_id,
                            name,
                            source["status"],
                            Jsonb({"repo_ids": [], "runtimes": None}),
                            source["build_tag"],
                            source["last_seen_at"],
                            source["os"],
                            source["arch"],
                            source["protocol"],
                            Jsonb(list(source["labels"] or ())),
                            source["max_concurrent_jobs"],
                            source["registered_at"],
                            source["execution"],
                            source["helper"],
                            source["workspace_id"],
                            source["id"],
                        ),
                    ).fetchone()
            except psycopg.errors.UniqueViolation:
                existing = self._shadow(
                    conn, str(source["workspace_id"]), str(source["id"])
                )
                if existing:
                    return str(existing["id"])
                suffix += 1
                continue
            shadow_id = str(row["id"])
            conn.execute(
                "INSERT INTO runner_capabilities (workspace_id, runner_id, inventory) "
                "VALUES (%s, %s, %s)",
                (self.workspace_id, shadow_id, Jsonb({})),
            )
            return shadow_id

    def _recompute(self, conn: Any, shadow_id: str) -> None:
        runners = RunnerStore(self.db, self.workspace_id)
        before = runners.runner_in(conn, shadow_id, for_update=True)
        row = conn.execute(
            """SELECT COALESCE(array_agg(DISTINCT repos.repo_id
                                         ORDER BY repos.repo_id), '{}') AS repo_ids
                 FROM runners s JOIN project_runners a
                   ON a.workspace_id = s.workspace_id
                  AND a.runner_workspace_id = s.source_workspace_id
                  AND a.runner_id = s.source_runner_id
                 JOIN LATERAL (
                      SELECT pr.repo_id FROM project_repos pr
                       WHERE pr.workspace_id = a.workspace_id
                         AND pr.project_id = a.project_id
                      UNION SELECT p.control_repo_id FROM projects p
                       WHERE p.workspace_id = a.workspace_id
                         AND p.id = a.project_id) repos ON TRUE
                WHERE s.workspace_id = %s AND s.id = %s""",
            (self.workspace_id, shadow_id),
        ).fetchone()
        conn.execute(
            "UPDATE runners SET policy = %s WHERE workspace_id = %s AND id = %s",
            (
                Jsonb(
                    {
                        "repo_ids": [int(repo) for repo in row["repo_ids"]],
                        "runtimes": None,
                    }
                ),
                self.workspace_id,
                shadow_id,
            ),
        )
        if not before.capabilities:
            return
        reported = _last_report(before.capabilities)
        capability = runners._capability(
            conn,
            runners.runner_in(conn, shadow_id),
            reported.repos,
            reported.runtimes,
            reported.max_concurrent_jobs,
            reported.tools,
            reported.tool_checks,
            reported.tool_versions,
        )
        conn.execute(
            "UPDATE runner_capabilities SET inventory = %s, "
            "updated_at = CURRENT_TIMESTAMP WHERE workspace_id = %s AND runner_id = %s",
            (
                Jsonb(
                    _inventory(
                        capability,
                        reported,
                        before.capabilities.get("runtime_auth"),
                    )
                ),
                self.workspace_id,
                shadow_id,
            ),
        )

    def recompute_for_project(self, conn: Any, project_id: str) -> None:
        rows = conn.execute(
            """SELECT s.id FROM project_runners a JOIN runners s
                   ON s.workspace_id = a.workspace_id
                  AND s.source_workspace_id = a.runner_workspace_id
                  AND s.source_runner_id = a.runner_id
                WHERE a.workspace_id = %s AND a.project_id = %s""",
            (self.workspace_id, project_id),
        ).fetchall()
        for row in rows:
            self._recompute(conn, str(row["id"]))

    def _delete(
        self,
        conn: Any,
        project_id: str,
        source_workspace_id: str,
        source_runner_id: str,
        actor_tenant_id: str,
        owner_tenant_id: str,
    ) -> bool:
        changed = conn.execute(
            """DELETE FROM project_runners WHERE workspace_id = %s
                  AND project_id = %s AND runner_id = %s
              RETURNING runner_workspace_id""",
            (self.workspace_id, project_id, source_runner_id),
        ).fetchone()
        if changed is None:
            return False
        source_workspace_id = str(changed["runner_workspace_id"])
        conn.execute(
            "DELETE FROM project_runner_limits WHERE workspace_id = %s "
            "AND project_id = %s AND runner_workspace_id = %s AND runner_id = %s",
            (
                self.workspace_id,
                project_id,
                source_workspace_id,
                source_runner_id,
            ),
        )
        shadow_id = self._after_delete(conn, source_workspace_id, source_runner_id)
        self._audit(
            conn,
            "project.runner.detached",
            actor_tenant_id,
            project_id,
            source_workspace_id,
            source_runner_id,
            shadow_id,
            owner_tenant_id,
        )
        return True

    def _after_delete(self, conn: Any, source_workspace_id: str, runner_id: str) -> str:
        shadow = self._shadow(conn, source_workspace_id, runner_id)
        if shadow is None:
            raise RuntimeError("runner attachment has no shadow")
        shadow_id = str(shadow["id"])
        remains = conn.execute(
            """SELECT 1 FROM project_runners WHERE workspace_id = %s
                  AND runner_workspace_id = %s AND runner_id = %s LIMIT 1""",
            (self.workspace_id, source_workspace_id, runner_id),
        ).fetchone()
        if remains:
            self._recompute(conn, shadow_id)
        else:
            conn.execute(
                "DELETE FROM runners WHERE workspace_id = %s AND id = %s",
                (self.workspace_id, shadow_id),
            )
        return shadow_id

    def _audit(
        self,
        conn: Any,
        action: str,
        actor: str,
        project: str,
        source_workspace: str,
        source_runner: str,
        shadow: str,
        owner: str,
    ) -> None:
        conn.execute(
            "INSERT INTO audit_log (workspace_id, tenant_id, action, detail) "
            "VALUES (%s, %s, %s, %s)",
            (
                self.workspace_id,
                actor,
                action,
                Jsonb(
                    {
                        "project_id": project,
                        "runner_workspace_id": source_workspace,
                        "runner_id": source_runner,
                        "shadow_runner_id": shadow,
                        "runner_owner_tenant_id": owner,
                    }
                ),
            ),
        )
