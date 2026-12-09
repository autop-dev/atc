"""Authoring sessions and their messages for one workspace (control spec 042).

A session is one conversation about work for one project: its ordered
transcript, its state (FR-004), the pinned runner and provider session, the
spec pin, the current proposal and the filing result. Every statement is
filtered by `self.workspace_id` and every child row is written with it, so a
foreign id answers `NotFound` exactly like an unknown one (FR-007).

A state change goes through `transition`, which refuses any move the state
machine does not allow and writes its `authoring.<state>` audit event in the
same transaction (FR-005). Idle sessions may be permanently deleted with their
messages after the same row lock has proved no authoring work is live.
"""

from __future__ import annotations

import contextlib
import dataclasses
import datetime as dt
import json
import uuid
from collections.abc import Iterable, Iterator, Mapping
from typing import Any

import psycopg
from psycopg.types.json import Jsonb

from atc.db import Conflict, Database, NotFound, Rejected
from atc.store.identity import valid_uuid

ROLES = frozenset({"person", "assistant", "plane"})
MESSAGE_MAX = 65_536  # bytes of Markdown (FR-003)
JSON_MAX = 512 * 1024  # a turn result is at most 512 KiB (spec assumptions)
TITLE_MAX = 100

# S1.3 and S4: a turn queues from `open` (or `failed`, a retry), runs, and
# settles into `open`, `proposed` or `failed`; a lost lease re-queues it. A
# proposal is confirmed (`filing`, repeatable for a retry) or discarded
# (`open`); a member closes an `open` or `failed` session.
_ALLOWED = {
    "open": {"turn_queued", "closed"},
    "failed": {"turn_queued", "closed"},
    "turn_queued": {"turn_running", "open", "proposed", "failed"},
    "turn_running": {"turn_queued", "open", "proposed", "failed"},
    "proposed": {"filing", "open"},
    "filing": {"filing", "filed"},
    "filed": set(),
    "closed": set(),
}
STATES = tuple(_ALLOWED)
_JSON_FIELDS = ("spec", "proposal", "validation", "filing")
_PIN = frozenset({"repo", "sha", "path"})
_REFS = {"runner_id": "runners", "turn_job_id": "jobs", "confirmed_by": "tenants"}
_FIELDS = frozenset({*_JSON_FIELDS, *_REFS, "turn_seq", "provider_session", "title"})
_IDS = (
    "id",
    "workspace_id",
    "project_id",
    "session_id",
    "job_id",
    "author_id",
    "created_by",
)
_SUMMARY = "id, project_id, kind, title, state, created_by, created_at, updated_at"
# The write's own time, not its transaction's start: a long caller transaction
# that writes last must not sort below an earlier commit (FR-002).
_NOW = "GREATEST(updated_at, clock_timestamp())"


@dataclasses.dataclass(frozen=True)
class Message:
    id: str
    session_id: str
    seq: int
    role: str
    content: str
    choices: tuple[str, ...]
    job_id: str | None
    author_id: str | None
    created_at: dt.datetime


@dataclasses.dataclass(frozen=True)
class SessionSummary:
    id: str
    project_id: str
    kind: str
    title: str
    state: str
    created_by: str | None
    created_at: dt.datetime
    updated_at: dt.datetime


@dataclasses.dataclass(frozen=True)
class WorkspaceSessionSummary:
    id: str
    project_id: str
    project_name: str
    title: str
    state: str
    created_at: dt.datetime
    updated_at: dt.datetime


@dataclasses.dataclass(frozen=True)
class Session:
    id: str
    workspace_id: str
    project_id: str
    kind: str
    created_by: str | None
    title: str
    state: str
    branch: str
    runner_id: str | None
    provider_session: str | None
    spec: dict | None
    proposal: dict | None
    validation: list
    filing: dict | None
    confirmed_by: str | None
    turn_job_id: str | None
    turn_seq: int | None
    created_at: dt.datetime
    updated_at: dt.datetime
    model: str | None = None
    messages: tuple[Message, ...] = ()  # filled by `get`

    @property
    def spec_pin(self) -> str | None:
        """`repo@sha:path`, the form a `Spec:` line names."""
        if not self.spec:
            return None
        return f"{self.spec['repo']}@{self.spec['sha']}:{self.spec['path']}"


def _str(value: Any) -> str | None:
    return str(value) if value is not None else None


def _same_id(a: Any, b: Any) -> bool:
    norm = [str(uuid.UUID(str(v))) if valid_uuid(v) else v for v in (a, b)]
    return norm[0] == norm[1]


def _utc(value: dt.datetime) -> dt.datetime:
    return value if value.tzinfo is not None else value.replace(tzinfo=dt.UTC)


def _record(cls: type, row: Mapping[str, Any], **extra: Any) -> Any:
    """`cls` from a row: ids as strings, timestamps in UTC."""
    names = {f.name for f in dataclasses.fields(cls)} - set(extra)
    values = {name: row[name] for name in names if name in row}
    for name, value in values.items():
        if name in _IDS or name in _REFS:
            values[name] = _str(value)
        elif name.endswith("_at"):
            values[name] = _utc(value)
    return cls(**values, **extra)


def _message(row: Mapping[str, Any]) -> Message:
    return _record(Message, row, choices=tuple(row["choices"]))


def _session(row: Mapping[str, Any], messages: Iterable[Message] = ()) -> Session:
    return _record(Session, row, messages=tuple(messages))


def _title(content: str) -> str:
    line = next((x.strip() for x in content.splitlines() if x.strip()), "")
    line = " ".join(line.lstrip("#>*- ").split())
    return line if len(line) <= TITLE_MAX else line[: TITLE_MAX - 1] + "…"


def _utf8(name: str, text: str) -> bytes:
    try:
        return text.encode()
    except UnicodeEncodeError as err:
        raise Rejected(f"{name} is not valid UTF-8 text") from err


def _has_nul(value: Any) -> bool:
    """PostgreSQL refuses NUL in text and in JSONB strings (keys too)."""
    if isinstance(value, str):
        return "\x00" in value
    if isinstance(value, Mapping):
        return any(_has_nul(k) or _has_nul(v) for k, v in value.items())
    if isinstance(value, list | tuple):
        return any(map(_has_nul, value))
    return False


def _is_pin(value: Any) -> bool:
    """An object naming the pinned spec's repo, sha and path as text, so
    `Session.spec_pin` can always read it back (FR-006)."""
    return isinstance(value, Mapping) and all(
        isinstance(value.get(key), str) and value[key] for key in _PIN
    )


def _jsonb(name: str, value: Any) -> Jsonb | None:
    if value is None:
        return None
    try:
        text = json.dumps(
            value, separators=(",", ":"), ensure_ascii=False, allow_nan=False
        )
    except (TypeError, ValueError) as err:
        raise Rejected(f"{name} is not JSON") from err
    if _has_nul(value):
        raise Rejected(f"{name} contains a NUL character")
    if len(_utf8(name, text)) > JSON_MAX:
        raise Rejected(f"{name} exceeds {JSON_MAX // 1024} KiB")
    return Jsonb(value)


def _audit(
    conn: Any,
    workspace_id: str,
    action: str,
    detail: dict,
    tenant_id: str | None = None,
) -> None:
    conn.execute(
        "INSERT INTO audit_log (workspace_id, tenant_id, action, detail) "
        "VALUES (%s, %s, %s, %s)",
        (workspace_id, tenant_id, action, Jsonb(detail)),
    )


class AuthoringStore:
    def __init__(self, db: Database, workspace_id: str):
        if not valid_uuid(workspace_id):
            raise NotFound("workspace does not exist")
        self.db = db
        self.workspace_id = str(workspace_id)

    @contextlib.contextmanager
    def _tx(self, conn: Any) -> Iterator[Any]:
        """The caller's transaction when given, else a new one."""
        if conn is not None:
            yield conn
        else:
            with self.db.transaction() as own:
                yield own

    def _exists(
        self, conn: Any, table: str, value: Any, project_id: Any = None
    ) -> None:
        """A referenced row of this workspace; `None` references nothing. An
        account is the workspace owner, or a current member when a project is
        supplied."""
        if value is None:
            return
        if table == "tenants" and project_id is not None:
            sql = (
                "SELECT 1 FROM projects p JOIN workspaces w ON w.id = p.workspace_id "
                "WHERE p.workspace_id = %s AND p.id = %s AND "
                "(w.tenant_id = %s OR EXISTS (SELECT 1 FROM project_members m "
                "WHERE m.workspace_id = p.workspace_id AND m.project_id = p.id "
                "AND m.tenant_id = %s))"
            )
            params: tuple = (
                self.workspace_id,
                str(project_id),
                str(value),
                str(value),
            )
        else:
            sql = (
                "SELECT 1 FROM workspaces WHERE id = %s AND tenant_id = %s"
                if table == "tenants"
                else f"SELECT 1 FROM {table} WHERE workspace_id = %s AND id = %s"
            )
            params = (self.workspace_id, str(value))
        if table != "tenants" and project_id is not None:
            sql += " AND project_id = %s"
            params += (str(project_id),)
        if not valid_uuid(value) or not conn.execute(sql, params).fetchone():
            what = "account" if table == "tenants" else table.removesuffix("s")
            raise NotFound(f"{what} does not exist")

    def _locked(self, conn: Any, session_id: str) -> Mapping[str, Any]:
        row = None
        if valid_uuid(session_id):
            row = conn.execute(
                "SELECT * FROM authoring_sessions "
                "WHERE workspace_id = %s AND id = %s FOR UPDATE",
                (self.workspace_id, str(session_id)),
            ).fetchone()
        if row is None:
            raise NotFound("session does not exist")
        return row

    def _open_for_writes(self, conn: Any, session_id: str) -> Mapping[str, Any]:
        """The locked session; a closed one takes no more writes."""
        row = self._locked(conn, session_id)
        if row["state"] == "closed":
            raise Conflict("session is closed")
        return row

    # ── sessions ─────────────────────────────────────────────────────────────

    def create(
        self, project_id: str, account_id: str | None, *, kind: str = "authoring"
    ) -> Session:
        if kind not in ("authoring", "setup"):
            raise Rejected(f"unknown authoring session kind {kind!r}")
        sid = str(uuid.uuid4())
        with self.db.transaction() as conn:
            self._exists(conn, "projects", project_id)
            self._exists(conn, "tenants", account_id, project_id)
            ids = (sid, self.workspace_id, str(project_id), _str(account_id))
            row = conn.execute(
                "INSERT INTO authoring_sessions (id, workspace_id, project_id, "
                "created_by, branch, kind) VALUES (%s, %s, %s, %s, %s, %s) "
                "RETURNING *",
                (*ids, f"authoring/{sid}", kind),
            ).fetchone()
            detail = {"session_id": sid, "project_id": ids[2], "account_id": ids[3]}
            _audit(conn, self.workspace_id, "authoring.created", detail)
        return _session(row)

    def list(self, project_id: str, *, kind: str | None = None) -> list[SessionSummary]:
        """The project's sessions, newest activity first (FR-002)."""
        if not valid_uuid(project_id):
            raise NotFound("project does not exist")
        if kind is not None and kind not in ("authoring", "setup"):
            raise Rejected(f"unknown authoring session kind {kind!r}")
        with self.db.transaction() as conn:
            sql = (
                f"SELECT {_SUMMARY} FROM authoring_sessions "
                "WHERE workspace_id = %s AND project_id = %s"
            )
            params: tuple[Any, ...] = (self.workspace_id, str(project_id))
            if kind is not None:
                sql += " AND kind = %s"
                params += (kind,)
            rows = conn.execute(
                sql + " ORDER BY updated_at DESC, created_at DESC, id", params
            ).fetchall()
        return [_record(SessionSummary, r) for r in rows]

    def list_workspace(self) -> list[WorkspaceSessionSummary]:
        """Every session in the workspace, labelled by its owning project."""
        with self.db.transaction() as conn:
            rows = conn.execute(
                "SELECT s.id, s.project_id, p.name AS project_name, s.title, "
                "s.state, s.created_at, s.updated_at FROM authoring_sessions s "
                "JOIN projects p ON p.workspace_id = s.workspace_id "
                "AND p.id = s.project_id WHERE s.workspace_id = %s "
                "ORDER BY s.updated_at DESC, s.created_at DESC, s.id",
                (self.workspace_id,),
            ).fetchall()
        return [_record(WorkspaceSessionSummary, row) for row in rows]

    def delete(
        self,
        project_id: str,
        session_id: str,
        account_id: str | None,
        *,
        conn: Any = None,
    ) -> None:
        """Permanently remove one idle conversation and its messages.

        The session lock is shared with turn, confirm and discard, so the busy
        checks and deletion serialize with every path that can start work.
        Operational jobs, actions and prior audits deliberately remain.
        """
        if not valid_uuid(project_id) or not valid_uuid(session_id):
            raise NotFound("session does not exist")
        with self._tx(conn) as c:
            row = c.execute(
                "SELECT * FROM authoring_sessions WHERE workspace_id = %s "
                "AND project_id = %s AND id = %s FOR UPDATE",
                (self.workspace_id, str(project_id), str(session_id)),
            ).fetchone()
            if row is None:
                raise NotFound("session does not exist")
            sid, pid = str(row["id"]), str(row["project_id"])
            self._exists(c, "tenants", account_id, pid)
            if row["state"] in ("turn_queued", "turn_running", "filing"):
                raise Conflict(
                    "authoring work must finish or stop before deleting this session"
                )
            kind = str(row["kind"])
            target = f"{kind}:{sid}"
            live_turn = c.execute(
                "SELECT 1 FROM jobs WHERE workspace_id = %s AND project_id = %s "
                "AND kind = %s AND target = %s AND state NOT IN "
                "('succeeded', 'failed', 'exhausted', 'cancelled', "
                "'needs_human', 'skipped')",
                (
                    self.workspace_id,
                    pid,
                    f"{kind}_turn",
                    target,
                ),
            ).fetchone()
            live_action = c.execute(
                "SELECT 1 FROM plane_actions WHERE workspace_id = %s "
                "AND project_id = %s AND group_key = %s "
                "AND state IN ('pending', 'running') LIMIT 1",
                (self.workspace_id, pid, target),
            ).fetchone()
            if live_turn or live_action:
                raise Conflict(
                    "authoring work must finish or stop before deleting this session"
                )
            c.execute(
                "DELETE FROM authoring_sessions WHERE workspace_id = %s "
                "AND project_id = %s AND id = %s",
                (self.workspace_id, pid, sid),
            )
            _audit(
                c,
                self.workspace_id,
                "authoring.deleted",
                {
                    "session_id": sid,
                    "project_id": pid,
                    "account_id": _str(account_id),
                },
            )

    def get(self, session_id: str, *, conn: Any = None) -> Session:
        """The session with its messages in sequence; `NotFound` when it is
        unknown or another workspace's."""
        if not valid_uuid(session_id):
            raise NotFound("session does not exist")
        with self._tx(conn) as c:
            row = c.execute(
                "SELECT * FROM authoring_sessions WHERE workspace_id = %s AND id = %s",
                (self.workspace_id, str(session_id)),
            ).fetchone()
            if row is None:
                raise NotFound("session does not exist")
            messages = c.execute(
                "SELECT * FROM authoring_messages "
                "WHERE workspace_id = %s AND session_id = %s ORDER BY seq",
                (self.workspace_id, str(session_id)),
            ).fetchall()
        return _session(row, map(_message, messages))

    def by_job(self, job_id: str, *, conn: Any = None) -> Session | None:
        """The session whose live turn is `job_id` (the settler's lookup)."""
        if not valid_uuid(job_id):
            return None
        with self._tx(conn) as c:
            row = c.execute(
                "SELECT id FROM authoring_sessions "
                "WHERE workspace_id = %s AND turn_job_id = %s",
                (self.workspace_id, str(job_id)),
            ).fetchone()
            return self.get(str(row["id"]), conn=c) if row else None

    # ── messages ─────────────────────────────────────────────────────────────

    def add_message(
        self,
        session_id: str,
        role: str,
        content: str,
        *,
        choices: Iterable[str] | None = None,
        job_id: str | None = None,
        account_id: str | None = None,
        conn: Any = None,
    ) -> Message:
        """Append the next message (dense `seq` under the session's row lock);
        the first person message titles the session (FR-003)."""
        if role not in ROLES:
            raise Rejected(f"role must be one of {', '.join(sorted(ROLES))}")
        if not isinstance(content, str):
            raise Rejected("message must be text")
        size = len(_utf8("message", content))
        if not 1 <= size <= MESSAGE_MAX:
            raise Rejected(f"message must be 1 to {MESSAGE_MAX} bytes")
        if "\x00" in content:
            raise Rejected("message contains a NUL character")
        picks = list(choices or ())
        if not all(isinstance(c, str) for c in picks):
            raise Rejected("choices must be strings")
        with self._tx(conn) as c:
            session = self._open_for_writes(c, session_id)
            self._exists(c, "jobs", job_id, session["project_id"])
            self._exists(c, "tenants", account_id, session["project_id"])
            refs = (_jsonb("choices", picks), _str(job_id), _str(account_id))
            seq = c.execute(
                "SELECT COALESCE(MAX(seq), 0) + 1 AS seq FROM authoring_messages "
                "WHERE workspace_id = %s AND session_id = %s",
                (self.workspace_id, session["id"]),
            ).fetchone()["seq"]
            row = c.execute(
                "INSERT INTO authoring_messages (workspace_id, session_id, seq, "
                "role, content, choices, job_id, author_id) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s, %s) RETURNING *",
                (self.workspace_id, session["id"], seq, role, content, *refs),
            ).fetchone()
            title = session["title"]
            if not title and role == "person":
                title = _title(content)
            c.execute(
                f"UPDATE authoring_sessions SET title = %s, updated_at = {_NOW} "
                "WHERE workspace_id = %s AND id = %s",
                (title, self.workspace_id, session["id"]),
            )
        return _message(row)

    # ── state ────────────────────────────────────────────────────────────────

    def transition(
        self,
        conn: Any,
        session_id: str,
        from_states: Iterable[str],
        to_state: str,
        *,
        actor_tenant_id: str | None = None,
        **fields: Any,
    ) -> Session:
        """Move the session to `to_state` inside the caller's transaction, with
        `fields` written in the same update and one `authoring.<to_state>`
        audit event; `Conflict` from any state outside `from_states` or the
        state machine (FR-004, FR-005)."""
        unknown = set(fields) - _FIELDS
        if unknown:
            raise TypeError(f"unknown session fields: {', '.join(sorted(unknown))}")
        if isinstance(from_states, str):
            from_states = (from_states,)
        row = self._locked(conn, session_id)
        current = row["state"]
        if current not in set(from_states) or to_state not in _ALLOWED[current]:
            raise Conflict(f"session is {current}, not {to_state}-able")
        if to_state in ("turn_queued", "turn_running"):
            self._live_turn(conn, row, fields)
        return self._update(conn, row, to_state, fields, actor_tenant_id)

    def _live_turn(self, conn: Any, row: Mapping[str, Any], fields: dict) -> None:
        """A queued or running turn names its job and the person message it
        answers: a new turn (from `open` or `failed`) gives both, a running or
        re-queued one keeps its own and cannot clear or replace them, or
        `by_job` loses it (S1.3). The job is checked with the other fields."""
        kept = row if row["state"] not in ("open", "failed") else {}
        job = fields.get("turn_job_id", kept.get("turn_job_id"))
        seq = fields.get("turn_seq", kept.get("turn_seq"))
        if kept and (str(job) != str(kept["turn_job_id"]) or seq != kept["turn_seq"]):
            raise Rejected("a live turn keeps its job and person message")
        if job is None or seq is None:
            raise Rejected("a live turn needs its job and person message")
        if isinstance(seq, bool) or not isinstance(seq, int):
            raise Rejected("turn_seq must be a message sequence number")
        if not conn.execute(
            "SELECT 1 FROM authoring_messages WHERE workspace_id = %s "
            "AND session_id = %s AND seq = %s AND role = 'person'",
            (self.workspace_id, row["id"], seq),
        ).fetchone():
            raise NotFound("person message does not exist")

    def _update(
        self,
        conn: Any,
        row: Mapping[str, Any],
        state: str | None,
        fields: dict,
        actor_tenant_id: str | None = None,
    ) -> Session:
        values = dict(fields)
        if values.get("spec") is not None and not _is_pin(values["spec"]):
            raise Rejected("spec pin needs repo, sha and path")
        if len(values.get("title") or "") > TITLE_MAX:
            raise Rejected(f"title exceeds {TITLE_MAX} characters")
        for name in ("title", "provider_session"):
            if _has_nul(values.get(name)):
                raise Rejected(f"{name} contains a NUL character")
        for name, table in _REFS.items():
            if name in values:
                scope = row["project_id"] if table in ("jobs", "tenants") else None
                self._exists(conn, table, values[name], scope)
        for name in _JSON_FIELDS:
            if name in values:
                values[name] = _jsonb(name, values[name])
        if state is not None:
            values["state"] = state
        # Column names come from _FIELDS (checked by every caller), never input.
        sets = "".join(f", {name} = %s" for name in values)
        updated = conn.execute(
            f"UPDATE authoring_sessions SET updated_at = {_NOW}{sets} "
            "WHERE workspace_id = %s AND id = %s RETURNING *",
            (*values.values(), self.workspace_id, row["id"]),
        ).fetchone()
        if state is not None:
            detail = {"session_id": str(row["id"]), "from": row["state"]}
            detail["project_id"] = str(row["project_id"])
            if fields.get("turn_job_id"):
                detail["job_id"] = str(fields["turn_job_id"])
            _audit(
                conn,
                self.workspace_id,
                f"authoring.{state}",
                detail,
                actor_tenant_id,
            )
        return _session(updated)

    def record_turn(
        self,
        session_id: str,
        job_id: str,
        seq: int,
        *,
        actor_tenant_id: str | None = None,
        conn: Any = None,
    ) -> Session:
        """A turn was queued for person message `seq`: `turn_queued` with the
        job recorded (S1.3); in the caller's transaction when given."""
        with self._tx(conn) as c:
            self._locked(c, session_id)
            latest = c.execute(
                "SELECT seq, author_id FROM authoring_messages WHERE "
                "workspace_id = %s AND session_id = %s AND role = 'person' "
                "ORDER BY seq DESC LIMIT 1",
                (self.workspace_id, str(session_id)),
            ).fetchone()
            if latest is None or int(seq) != latest["seq"]:
                raise NotFound("person message is not the session's latest")
            try:
                with c.transaction():  # savepoint: the caller's work survives
                    return self.transition(
                        c,
                        session_id,
                        ("open", "failed"),
                        "turn_queued",
                        actor_tenant_id=(actor_tenant_id or _str(latest["author_id"])),
                        turn_job_id=job_id,
                        turn_seq=int(seq),
                    )
            except psycopg.errors.UniqueViolation as err:
                raise Conflict("job is another session's turn") from err

    def record_result(
        self,
        session_id: str,
        *,
        runner_id: str | None = None,
        provider_session: str | None = None,
        spec: Mapping[str, Any] | None = None,
        proposal: Mapping[str, Any] | None = None,
        validation: list | None = None,
        conn: Any = None,
    ) -> Session:
        """Store what a settled turn reported; a field left `None` is kept."""
        given = {
            "runner_id": runner_id,
            "provider_session": provider_session,
            "spec": dict(spec) if spec is not None else None,
            "proposal": dict(proposal) if proposal is not None else None,
            "validation": validation,
        }
        with self._tx(conn) as c:
            row = self._open_for_writes(c, session_id)
            fields = {k: v for k, v in given.items() if v is not None}
            # A provider session belongs to the runner that holds it (FR-016).
            moved = runner_id is not None and not _same_id(runner_id, row["runner_id"])
            if moved and provider_session is None:
                fields["provider_session"] = None
            return self._update(c, row, None, fields)

    def record_filing(
        self,
        session_id: str,
        items: Mapping[int, Mapping[str, Any]] | None = None,
        merge: Mapping[str, Any] | None = None,
        confirmed_by: str | None = None,
        *,
        repos: Mapping[int, Mapping[str, Any]] | None = None,
        repo_step: str | None = None,
        conn: Any = None,
    ) -> Session:
        """Merge per-item filing results (`{index: {"issue": "o/r#N"}}`,
        `{index: {"error": "…"}}`, or both when a filed issue's link step
        failed), or setup results by repository id, into the session's filing
        result. Setup actions name their step so only that step's prior error
        is cleared; partial label and PR results are retained for a later step."""
        if repo_step not in (None, "labels", "pr"):
            raise Rejected(f"unknown filing repository step {repo_step!r}")
        entries: dict[str, dict] = {}
        for index, entry in (items or {}).items():
            outcome = {
                k: v
                for k, v in dict(entry).items()
                if k
                in (
                    "issue",
                    "error",
                    "assignees",
                    "not_assigned",
                    "assign_error",
                )
            }
            strings = {
                k: v
                for k, v in outcome.items()
                if k in ("issue", "error", "assign_error")
            }
            lists = {
                k: v for k, v in outcome.items() if k in ("assignees", "not_assigned")
            }
            if (
                isinstance(index, bool)
                or not isinstance(index, int)
                or index < 0
                or not any(k in outcome for k in ("issue", "error"))
                or not all(isinstance(v, str) and v for v in strings.values())
                or not all(
                    isinstance(v, list) and all(isinstance(login, str) for login in v)
                    for v in lists.values()
                )
            ):
                raise Rejected(f"filing item {index!r} needs an issue or an error")
            entries[str(index)] = outcome
        repo_entries: dict[str, dict[str, Any]] = {}
        for repo_id, entry in (repos or {}).items():
            value = dict(entry)
            allowed = {
                key: value[key] for key in ("labels", "pr", "error") if key in value
            }
            pr = allowed.get("pr")
            if (
                isinstance(repo_id, bool)
                or not isinstance(repo_id, int)
                or repo_id < 1
                or not allowed
                or allowed.get("labels") not in (None, "done")
                or (
                    pr is not None
                    and (
                        not isinstance(pr, Mapping)
                        or not isinstance(pr.get("ref"), str)
                        or not pr["ref"]
                        or not isinstance(pr.get("url"), str)
                        or not pr["url"]
                    )
                )
                or (
                    "error" in allowed
                    and (not isinstance(allowed["error"], str) or not allowed["error"])
                )
            ):
                raise Rejected(f"filing repository {repo_id!r} has no result")
            repo_entries[str(repo_id)] = allowed
        with self._tx(conn) as c:
            row = self._open_for_writes(c, session_id)
            filing = dict(row["filing"] or {})
            if entries:
                current_items = dict(filing.get("items", {}))
                assignment_keys = ("assignees", "not_assigned", "assign_error")
                for index, outcome in entries.items():
                    previous = dict(current_items.get(index) or {})
                    carried = {
                        key: previous[key]
                        for key in assignment_keys
                        if key in previous and key not in outcome
                    }
                    current_items[index] = {**carried, **outcome}
                filing["items"] = current_items
            if repo_entries:
                current = dict(filing.get("repos") or {})
                step_errors = {
                    str(key): dict(value)
                    for key, value in dict(filing.get("repo_step_errors") or {}).items()
                }
                for repo_id, result in repo_entries.items():
                    merged = {**dict(current.get(repo_id) or {}), **result}
                    if repo_step is None:
                        if "error" not in result:
                            merged.pop("error", None)
                    else:
                        errors = dict(step_errors.get(repo_id) or {})
                        if "error" in result:
                            errors.pop(repo_step, None)
                            errors[repo_step] = result["error"]
                        else:
                            errors.pop(repo_step, None)
                        if errors:
                            step_errors[repo_id] = errors
                            merged["error"] = next(reversed(errors.values()))
                        else:
                            step_errors.pop(repo_id, None)
                            merged.pop("error", None)
                    current[repo_id] = merged
                filing["repos"] = current
                if step_errors:
                    filing["repo_step_errors"] = step_errors
                else:
                    filing.pop("repo_step_errors", None)
            if merge is not None:
                filing["merge"] = dict(merge)
            fields: dict[str, Any] = {"filing": filing}
            if confirmed_by is not None:
                fields["confirmed_by"] = confirmed_by
            return self._update(c, row, None, fields)

    def set_pin(
        self, session_id: str, runner_id: str | None, *, conn: Any = None
    ) -> Session:
        """Pin the session to a runner, or clear the pin; a provider session
        belongs to the runner that holds it, so a new pin drops it (FR-016)."""
        with self._tx(conn) as c:
            row = self._open_for_writes(c, session_id)
            fields: dict[str, Any] = {"runner_id": runner_id}
            if not _same_id(row["runner_id"], runner_id):
                fields["provider_session"] = None
            return self._update(c, row, None, fields)
