"""Workspace-scoped durable ledger for unified comment requests (spec 074)."""

from __future__ import annotations

import uuid
from collections.abc import Iterable, Mapping
from typing import Any

from psycopg.types.json import Jsonb

from atc.db import Conflict, Database, NotFound, Rejected
from atc.store.identity import valid_uuid


class CommentRequestStore:
    def __init__(self, db: Database, workspace_id: str):
        if not valid_uuid(workspace_id):
            raise NotFound("workspace does not exist")
        self.db, self.workspace_id = db, str(workspace_id)

    def _read(self, conn: Any, row: Mapping[str, Any]) -> dict[str, Any]:
        request = dict(row)
        request["steps"] = conn.execute(
            "SELECT * FROM comment_request_steps WHERE workspace_id = %s "
            "AND request_id = %s ORDER BY ordinal",
            (self.workspace_id, row["id"]),
        ).fetchall()
        return request

    def _row(self, conn: Any, request_id: str, lock: bool = False) -> Mapping[str, Any]:
        row = None
        if valid_uuid(request_id):
            row = conn.execute(
                "SELECT r.* FROM comment_requests r JOIN project_repos p "
                "ON p.workspace_id = r.workspace_id AND p.project_id = r.project_id "
                "AND p.repo_id = r.repo_id WHERE r.workspace_id = %s AND r.id = %s"
                + (" FOR UPDATE OF r FOR KEY SHARE OF p" if lock else ""),
                (self.workspace_id, str(request_id)),
            ).fetchone()
        if row is None:
            raise NotFound("comment request does not exist")
        return row

    def create(
        self,
        conn: Any,
        project_id: str,
        repo_id: int,
        source: Mapping[str, Any],
        steps: Iterable[Mapping[str, Any]],
    ) -> dict[str, Any]:
        specs = tuple(dict(step) for step in steps)
        source = {
            "target_head": None,
            "template": None,
            "state": "received",
            "reason": None,
            **source,
        }
        dense = {step.get("ordinal") for step in specs} == set(range(len(specs)))
        if len(specs) > 3 or not dense:
            raise Rejected("comment request source or steps are invalid")
        member = (
            valid_uuid(project_id)
            and conn.execute(
                "SELECT 1 FROM project_repos WHERE workspace_id = %s "
                "AND project_id = %s AND repo_id = %s FOR KEY SHARE",
                (self.workspace_id, str(project_id), repo_id),
            ).fetchone()
        )
        if not member:
            raise NotFound("project repository does not exist")
        request_id = str(uuid.uuid4())
        row = conn.execute(
            """INSERT INTO comment_requests
               (id, workspace_id, project_id, repo_id, source_surface, source_id,
                source_author, source_digest, source_updated_at, source_permalink,
                number, target_kind, target_head, template, state, reason)
               VALUES (%(id)s, %(workspace_id)s, %(project_id)s, %(repo_id)s,
                       %(source_surface)s, %(source_id)s, %(source_author)s,
                       %(source_digest)s, %(source_updated_at)s, %(source_permalink)s,
                       %(number)s, %(target_kind)s, %(target_head)s, %(template)s,
                       %(state)s, %(reason)s)
               ON CONFLICT (workspace_id, repo_id, source_surface, source_id)
               DO NOTHING RETURNING *""",
            {
                **source,
                "id": request_id,
                "workspace_id": self.workspace_id,
                "project_id": str(project_id),
                "repo_id": repo_id,
            },
        ).fetchone()
        if row is None:
            row = conn.execute(
                "SELECT * FROM comment_requests WHERE workspace_id = %s "
                "AND repo_id = %s AND source_surface = %s AND source_id = %s",
                (
                    self.workspace_id,
                    repo_id,
                    source["source_surface"],
                    source["source_id"],
                ),
            ).fetchone()
            return self._read(conn, row)
        for step in specs:
            conn.execute(
                """INSERT INTO comment_request_steps
                   (workspace_id, request_id, ordinal, action, condition,
                    target_number, target_head, source_revision)
                   VALUES (%s, %s, %s, %s, %s, %s, %s, 1)""",
                (
                    self.workspace_id,
                    request_id,
                    step["ordinal"],
                    step["action"],
                    step.get("condition"),
                    step.get("target_number"),
                    step.get("target_head"),
                ),
            )
        self._audit(conn, "created", row, {"revision": 1})
        return self._read(conn, row)

    def get(self, request_id: str) -> dict[str, Any]:
        with self.db.transaction() as conn:
            row = self._row(conn, request_id)
            return self._read(conn, row)

    def transition(
        self,
        conn: Any,
        request_id: str,
        expected_revision: int,
        request_states: tuple[Iterable[str], str],
        step_states: tuple[int, Iterable[str], str] | None = None,
    ) -> dict[str, Any]:
        row = self._row(conn, request_id, lock=True)
        from_states, to_state = request_states
        if row["revision"] != expected_revision or row["state"] not in set(from_states):
            raise Conflict("comment request revision or state changed")
        revision = expected_revision + 1
        if step_states:
            ordinal, step_from, step_state = step_states
            step = conn.execute(
                "UPDATE comment_request_steps SET state = %s, source_revision = %s, "
                "updated_at = CURRENT_TIMESTAMP "
                "WHERE workspace_id = %s AND request_id = %s AND ordinal = %s "
                "AND state = ANY(%s) RETURNING ordinal",
                (
                    step_state,
                    revision,
                    self.workspace_id,
                    row["id"],
                    ordinal,
                    list(step_from),
                ),
            ).fetchone()
            if step is None:
                raise Conflict("comment request step state changed or is missing")
        updated = conn.execute(
            "UPDATE comment_requests SET state = %s, revision = %s, "
            "updated_at = CURRENT_TIMESTAMP "
            "WHERE workspace_id = %s AND id = %s AND revision = %s RETURNING *",
            (
                to_state,
                revision,
                self.workspace_id,
                row["id"],
                expected_revision,
            ),
        ).fetchone()
        detail = {"from": row["state"], "to": to_state, "revision": revision}
        if step_states:
            detail["ordinal"] = step_states[0]
        self._audit(conn, "transition", row, detail)
        return self._read(conn, updated)

    def link_job(
        self,
        conn: Any,
        request_id: str,
        ordinal: int,
        expected_revision: int,
        job_id: str,
    ) -> dict[str, Any]:
        row = self._row(conn, request_id, lock=True)
        if row["revision"] != expected_revision:
            raise Conflict("comment request revision changed")
        job = (
            valid_uuid(job_id)
            and conn.execute(
                "SELECT 1 FROM jobs WHERE workspace_id = %s AND project_id = %s "
                "AND id = %s AND (repo_id IS NULL OR repo_id = %s)",
                (self.workspace_id, row["project_id"], str(job_id), row["repo_id"]),
            ).fetchone()
        )
        if not job:
            raise NotFound("job does not exist")
        linked = conn.execute(
            "UPDATE comment_request_steps SET job_id = %s, "
            "source_revision = %s, updated_at = CURRENT_TIMESTAMP "
            "WHERE workspace_id = %s AND request_id = %s AND ordinal = %s "
            "AND job_id IS NULL RETURNING ordinal",
            (
                job_id,
                expected_revision + 1,
                self.workspace_id,
                row["id"],
                ordinal,
            ),
        ).fetchone()
        if linked is None:
            raise Conflict("comment request step is already linked or missing")
        updated = conn.execute(
            "UPDATE comment_requests SET revision = revision + 1, "
            "updated_at = CURRENT_TIMESTAMP WHERE workspace_id = %s "
            "AND id = %s AND revision = %s RETURNING *",
            (self.workspace_id, row["id"], expected_revision),
        ).fetchone()
        self._audit(
            conn,
            "linked",
            row,
            {
                "ordinal": ordinal,
                "revision": expected_revision + 1,
            },
        )
        return self._read(conn, updated)

    def stage(
        self, conn: Any, request_id: str, ordinal: int, *, lock: bool = False
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        request = self._row(conn, request_id, lock=lock)
        step = conn.execute(
            "SELECT * FROM comment_request_steps WHERE workspace_id = %s "
            "AND request_id = %s AND ordinal = %s" + (" FOR UPDATE" if lock else ""),
            (self.workspace_id, request["id"], ordinal),
        ).fetchone()
        if step is None:
            raise NotFound("comment request step does not exist")
        return dict(request), dict(step)

    def target_jobs(
        self,
        conn: Any,
        project_id: str,
        repo_id: int,
        target: str,
    ) -> tuple[dict[str, Any], ...]:
        """Return a fixed-size newest-first candidate window for one target."""
        rows = conn.execute(
            "SELECT * FROM jobs WHERE workspace_id = %s AND project_id = %s "
            "AND repo_id = %s AND target = %s AND state = ANY(%s) "
            "ORDER BY created_at DESC LIMIT 32",
            (
                self.workspace_id,
                project_id,
                repo_id,
                target,
                [
                    "queued",
                    "leased",
                    "reconciling",
                    "succeeded",
                    "failed",
                    "exhausted",
                    "cancelled",
                    "needs_human",
                    "skipped",
                ],
            ),
        ).fetchall()
        return tuple(dict(row) for row in rows)

    def active_target_jobs(
        self,
        conn: Any,
        project_id: str,
        repo_id: int,
        target: str,
    ) -> tuple[dict[str, Any], ...]:
        """Return every active candidate independently of history bounds."""
        rows = conn.execute(
            "SELECT * FROM jobs WHERE workspace_id = %s AND project_id = %s "
            "AND repo_id = %s AND target = %s AND state = ANY(%s) "
            "ORDER BY created_at",
            (
                self.workspace_id,
                project_id,
                repo_id,
                target,
                ["queued", "leased", "reconciling"],
            ),
        ).fetchall()
        return tuple(dict(row) for row in rows)

    def terminal_target_jobs(
        self,
        conn: Any,
        project_id: str,
        repo_id: int,
        target: str,
    ) -> tuple[dict[str, Any], ...]:
        """Return reusable completions and holds outside the history window."""
        rows = conn.execute(
            "SELECT * FROM jobs WHERE workspace_id = %s AND project_id = %s "
            "AND repo_id = %s AND target = %s AND state = ANY(%s) "
            "ORDER BY created_at",
            (
                self.workspace_id,
                project_id,
                repo_id,
                target,
                ["succeeded", "needs_human"],
            ),
        ).fetchall()
        return tuple(dict(row) for row in rows)

    def record_evidence(
        self,
        conn: Any,
        request_id: str,
        ordinal: int,
        expected_revision: int,
        state: str,
        evidence: Mapping[str, Any],
        evidence_ref: str | None = None,
    ) -> dict[str, Any]:
        """Persist bounded observed evidence under the request revision lock."""
        row = self._row(conn, request_id, lock=True)
        if row["revision"] != expected_revision:
            raise Conflict("comment request revision changed")
        step = conn.execute(
            "SELECT * FROM comment_request_steps WHERE workspace_id = %s "
            "AND request_id = %s AND ordinal = %s FOR UPDATE",
            (self.workspace_id, row["id"], ordinal),
        ).fetchone()
        if step is None:
            raise NotFound("comment request step does not exist")
        if step["state"] in {"succeeded", "failed", "blocked", "skipped"} and (
            step["state"] != state
        ):
            raise Conflict("comment request step is already terminal")
        revision = expected_revision + 1
        conn.execute(
            "UPDATE comment_request_steps SET state = %s, "
            "evidence_ref = COALESCE(%s, evidence_ref), result_evidence = %s, "
            "source_revision = %s, updated_at = CURRENT_TIMESTAMP "
            "WHERE workspace_id = %s AND request_id = %s AND ordinal = %s",
            (
                state,
                evidence_ref,
                Jsonb(dict(evidence)),
                revision,
                self.workspace_id,
                row["id"],
                ordinal,
            ),
        )
        updated = conn.execute(
            "UPDATE comment_requests SET revision = %s, updated_at = CURRENT_TIMESTAMP "
            "WHERE workspace_id = %s AND id = %s RETURNING *",
            (revision, self.workspace_id, row["id"]),
        ).fetchone()
        self._audit(
            conn,
            "observed",
            row,
            {"ordinal": ordinal, "revision": revision, "state": state},
        )
        return self._read(conn, updated)

    def _audit(self, conn: Any, suffix: str, row: Mapping[str, Any], detail: dict):
        conn.execute(
            "INSERT INTO audit_log (workspace_id, action, detail) VALUES (%s, %s, %s)",
            (
                self.workspace_id,
                f"comment_request.{suffix}",
                Jsonb(
                    {
                        "request_id": str(row["id"]),
                        "project_id": str(row["project_id"]),
                        **detail,
                    }
                ),
            ),
        )
