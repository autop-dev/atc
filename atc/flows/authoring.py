"""`authoring_turn`: one person message becomes one runner turn (control spec
042 US3, `contracts/protocol-19.md`, read at protocol 20 per R042-4).

`send_message` stores a person message and `queue_turn` (a retry) re-queues
an earlier one; either builds the turn (`build_turn_job`, through `followups.create`
so the gates apply) and records it on the session in one transaction; a live
turn refuses a second one naming its job (S3.1). The packet carries the
transcript (oldest dropped first past 256 KiB), the project's facts, the
resolved route and, only while the session's runner is online, not draining
and serves the control repository, the pin and the provider session (S3.2,
S3.3). The packet holds no token and no URL: the runner fetches with its
per-job helper.

`settle_turn` runs in the lease transaction (D44): an `ask` becomes an
assistant message, a valid `propose` a stored proposal and the `proposed`
state, an invalid one a `plane` message listing its rules; a failure,
abandon or cancel a one-line redacted `plane` message, the session `open`
while it may go on and `failed` once the turn is exhausted (S3.4 to S3.8).
The pinned spec is read before that transaction (`spec_read`), never in it.

A turn the lease reconcile ends (`reconciled`) settles the same way, except
`needs_human`: that holds the session on its turn, refusing every message,
until a person clears it (`clear_hold`; constitution IV).
"""

from __future__ import annotations

import contextlib
import contextvars
import datetime as dt
import json
import posixpath
import uuid
from collections.abc import Iterator, Mapping
from dataclasses import replace
from typing import Any, cast

from atc import projectconfig, protocol, routing
from atc.db import Conflict, NotFound, Rejected
from atc.flows import (
    authoring_filing,
    authoring_models,
    authoring_validate,
    setup_plan,
    spec_inputs,
)
from atc.github import queries
from atc.github.apps import AppNotConfigured
from atc.github.client import GitHubError, GitHubUnavailable
from atc.redact import redact_text
from atc.services import Services
from atc.store import intake
from atc.store.authoring import MESSAGE_MAX, AuthoringStore, Message, Session
from atc.store.identity import valid_uuid
from atc.store.jobs import _TERMINAL_STATES
from atc.store.records import JobRecord, Project
from atc.store.runners import Runner, RunnerStore

KIND = "authoring_turn"
MIN_PROTOCOL = protocol.AUTHORING
TRANSCRIPT_MAX = 256 * 1024  # bytes of transcript in the packet (FR-014)
RESULT_MAX = 512 * 1024  # a turn result's bound (S3.8)
OVERSIZED = "the turn result exceeds 512 KiB"
NOTE_MAX = 500  # a `plane` message about a failed turn (FR-019)
MAX_ATTEMPTS = 2
# The console's "online" window at the default 30 s claim wait (v1_runners).
ONLINE_SECONDS = 75
# The session states whose authoring branch a reap must keep (research §5).
# `failed` too: a retry (`failed → turn_queued`) works on the same branch.
BRANCH_STATES = ("open", "turn_queued", "turn_running", "proposed", "filing", "failed")
_PRE_SETTLE = ("turn_queued", "turn_running")
HOLD = "needs_human"  # a turn a person must clear before the next one
# A turn report as the runner sent it, before redaction (the validator must
# see what redaction would alter), and its pinned spec read before the lease
# transaction (`spec_read`): `{"job": id, "turn": {...}, "spec": (key, text)}`.
_REPORT: contextvars.ContextVar[dict | None] = contextvars.ContextVar(
    "authoring_report", default=None
)


def _store(workspace_id: str) -> AuthoringStore:
    """The store for calls inside a caller's transaction (`conn=` given)."""
    return AuthoringStore(None, workspace_id)  # type: ignore[arg-type]


def _online(runner: Runner) -> bool:
    seen = runner.last_seen_at
    return seen is not None and dt.datetime.now(dt.UTC) - seen < dt.timedelta(
        seconds=ONLINE_SECONDS
    )


def serves(
    runner: Runner,
    control_repo_id: int,
    runtime: str | None = None,
    min_protocol: int = MIN_PROTOCOL,
) -> bool:
    """Online, registered at `AUTHORING`, not draining or revoked, holding the
    control repository (as `prepare._servable` and the inventory read) and,
    given one, offering `runtime` (the claim requires it)."""
    have = {int(i) for i in runner.capabilities.get("repo_ids") or ()}
    offers = runtime is None or runtime in (runner.capabilities.get("runtimes") or ())
    return (
        offers
        and runner.revoked_at is None
        and runner.registered_at is not None
        and not runner.drain_requested
        and (runner.protocol or 0) >= min_protocol
        and int(control_repo_id) in have
        and _online(runner)
    )


def _runners(conn: Any, workspace_id: str) -> list[Runner]:
    return RunnerStore(None, workspace_id).runners_in(conn)  # type: ignore[arg-type]


def _transcript(session: Session) -> tuple[list[dict[str, Any]], bool]:
    """The messages oldest-first, the oldest dropped until the rest fit."""
    out: list[dict[str, Any]] = []
    size = 0
    for m in reversed(session.messages):
        entry: dict[str, Any] = {"seq": m.seq, "role": m.role, "content": m.content}
        if m.choices:
            entry["choices"] = list(m.choices)
        cost = len(json.dumps(entry, ensure_ascii=False).encode()) + 2  # ", "
        if size + cost > TRANSCRIPT_MAX:
            return out[::-1], True
        out.append(entry)
        size += cost
    return out[::-1], False


def _repos(conn: Any, project: Project) -> dict[int, dict[str, Any]]:
    """The project's repositories, the organisation's only (constitution I)."""
    ids = [*(int(i) for i in project.repo_ids), int(project.control_repo_id)]
    rows = conn.execute(
        "SELECT id, full_name, default_branch, private FROM github_repos "
        "WHERE id = ANY(%s) AND account_id = %s",
        (ids, int(project.account_id)),
    ).fetchall()
    return {
        int(r["id"]): {
            "full_name": str(r["full_name"]),
            "default_branch": str(r["default_branch"] or "main"),
            "private": bool(r["private"]),
        }
        for r in rows
    }


def build_turn_job(
    svc: Services,
    session: Session,
    project: Project,
    *,
    person_seq: int,
    conn: Any = None,
    min_protocol: int = MIN_PROTOCOL,
) -> JobRecord:
    """The turn answering person message `person_seq` (S3.1 to S3.3);
    `Rejected` with the route's reason or a project that cannot run one.
    `conn`: read in the caller's transaction (`queue_turn`'s session lock)."""
    if session.project_id != project.id or session.workspace_id != (
        project.workspace_id
    ):
        # Another project's transcript never reaches this one's runner (FR-012).
        raise Rejected("session belongs to another project")
    if project.status != "active":
        raise Rejected("the project is paused")
    cfg = projectconfig.for_project(project)
    route = (
        authoring_models.route(cfg, session.model)
        if session.model
        else routing.flow_route(cfg, "issue_authoring")
    )
    transcript, truncated = _transcript(session)
    with contextlib.ExitStack() as stack:
        if conn is None:
            conn = stack.enter_context(svc.database().transaction())
        repos = _repos(conn, project)
        pinned = next(
            (
                r
                for r in _runners(conn, project.workspace_id)
                if r.id == session.runner_id
            ),
            None,
        )
    control = repos.get(int(project.control_repo_id))
    if control is None:
        raise Rejected("the control repository is not the organisation's")
    packet: dict[str, Any] = {
        "min_protocol": min_protocol,
        "session_id": session.id,
        "person_seq": int(person_seq),
        "transcript": transcript,
        "transcript_truncated": truncated,
        "route": route,
        "org": project.org_login,
        "board": project.board_number,
        "control": control,
        "repositories": [
            v for k, v in repos.items() if k != int(project.control_repo_id)
        ],
        "prompt_append": redact_text(
            cfg.prompt_append("issue_authoring"), max_len=TRANSCRIPT_MAX
        ),
        "authoring_branch": session.branch,
        "discarded_proposal": bool((session.proposal or {}).get("discarded"))
        and session.state == "open",
    }
    runtime = route["full"]["provider"]
    if pinned is not None and serves(
        pinned, project.control_repo_id, runtime, min_protocol
    ):
        packet["runner_id"] = pinned.id
        if session.provider_session:
            packet["provider_session"] = session.provider_session
    return JobRecord(
        id=str(uuid.uuid4()),
        idempotency_key=f"authoring:{session.id}:{int(person_seq)}",
        project_id=project.id,
        kind=KIND,
        target=f"authoring:{session.id}",
        priority="P0",
        state="queued",
        packet=packet,
        repo_id=int(project.control_repo_id),
        runtime=runtime,
        mutating=True,
        max_attempts=MAX_ATTEMPTS,
    )


def _live(conn: Any, workspace_id: str, session_id: str) -> Mapping | None:
    return conn.execute(
        "SELECT id, state, packet, runtime FROM jobs WHERE workspace_id = %s "
        "AND kind = ANY(%s) "
        "AND target = ANY(%s) AND NOT (state = ANY(%s)) "
        "ORDER BY created_at LIMIT 1",
        (
            workspace_id,
            [KIND, "setup_turn"],
            [f"authoring:{session_id}", f"setup:{session_id}"],
            list(_TERMINAL_STATES),
        ),
    ).fetchone()


def _held(conn: Any, workspace_id: str, session: Session) -> Mapping | None:
    """The session's turn when it ended `needs_human` and nobody cleared it."""
    if session.state not in _PRE_SETTLE or not session.turn_job_id:
        return None
    return conn.execute(
        "SELECT id FROM jobs WHERE workspace_id = %s AND id = %s AND state = %s",
        (workspace_id, session.turn_job_id, HOLD),
    ).fetchone()


def clear_hold(
    svc: Services, ws: AuthoringStore, session_id: str, account_id: str | None
) -> Session:
    """A person clears the hold of a turn that ended `needs_human`: one
    `plane` line and the session `open` for the next message; `Conflict`
    when the session holds no such turn."""
    with svc.database().transaction() as conn:
        conn.execute(
            "SELECT 1 FROM authoring_sessions WHERE workspace_id = %s AND id = %s "
            "FOR UPDATE",
            (ws.workspace_id, session_id),
        )
        current = ws.get(session_id, conn=conn)
        held = _held(conn, ws.workspace_id, current)
        if held is None:
            raise Conflict(f"session is {current.state} and holds no turn")
        note = f"A person cleared the hold on turn {held['id']}."
        ws.add_message(
            current.id,
            "plane",
            note,
            job_id=str(held["id"]),
            account_id=account_id,
            conn=conn,
        )
        ws.transition(conn, current.id, _PRE_SETTLE, "open")
        return ws.get(current.id, conn=conn)


def queue_turn(
    svc: Services,
    ws: AuthoringStore,
    session: Session,
    project: Project,
    seq: int,
    *,
    actor_tenant_id: str | None = None,
) -> JobRecord:
    """Queue the turn for person message `seq` (a retry of the last one) and
    record it on the session (`open | failed → turn_queued`) in one
    transaction; `Conflict` naming the live turn when one is queued or
    running (S3.1, FR-013)."""
    return _queue(
        svc,
        ws,
        session,
        project,
        seq=seq,
        actor_tenant_id=actor_tenant_id,
    )[1]


def send_message(
    svc: Services,
    ws: AuthoringStore,
    session: Session,
    project: Project,
    content: str,
    *,
    account_id: str | None = None,
    model: str | None = None,
) -> tuple[Message, JobRecord]:
    """Store a person message and queue its turn in one transaction: a
    refusal (a live turn, the session's state, a route reason, a gate) leaves
    no message behind (FR-012, FR-013)."""
    message, job = _queue(
        svc, ws, session, project, content=content, account_id=account_id, model=model
    )
    return cast(Message, message), job


def _queue(
    svc: Services,
    ws: AuthoringStore,
    session: Session,
    project: Project,
    *,
    seq: int | None = None,
    content: str | None = None,
    account_id: str | None = None,
    actor_tenant_id: str | None = None,
    model: str | None = None,
) -> tuple[Message | None, JobRecord]:
    from atc.flows import followups  # followups imports this module

    if session.project_id != project.id:
        raise Conflict("session belongs to another project")
    with svc.database().transaction() as conn:
        conn.execute(  # the row lock orders two messages' checks
            "SELECT 1 FROM authoring_sessions WHERE workspace_id = %s AND id = %s "
            "FOR UPDATE",
            (ws.workspace_id, session.id),
        )
        current = ws.get(session.id, conn=conn)
        live = _live(conn, ws.workspace_id, session.id)
        if live is not None:
            raise Conflict(f"turn {live['id']} is still {live['state']}")
        held = _held(conn, ws.workspace_id, current)
        if held is not None:
            raise Conflict(f"turn {held['id']} needs a human; clear its hold first")
        if current.state in _PRE_SETTLE:
            # Its job ended without a settle (a reconciled lease): say so and
            # reopen, or the session would refuse every message from now on.
            note = "The last turn ended without a result."
            ws.add_message(session.id, "plane", note, conn=conn)
            ws.transition(conn, session.id, _PRE_SETTLE, "open")
            current = ws.get(session.id, conn=conn)
        if current.state not in ("open", "failed"):
            raise Conflict(f"session is {current.state}")
        if model is not None and model != current.model:
            authoring_models.route(projectconfig.for_project(project), model)
            # A provider session belongs to its original runtime/model. Keep
            # the transcript/branch but never resume it after changing model.
            conn.execute(
                "UPDATE authoring_sessions SET model = %s, provider_session = NULL "
                "WHERE workspace_id = %s AND id = %s",
                (model, ws.workspace_id, session.id),
            )
            current = ws.get(session.id, conn=conn)
        message = None
        if content is not None:
            # Stored under the same lock: a refused turn rolls it back.
            message = ws.add_message(
                session.id, "person", content, account_id=account_id, conn=conn
            )
            current = ws.get(session.id, conn=conn)
            seq = message.seq
        # Built from the locked session, on this connection: a settle that
        # committed meanwhile is in its transcript and pin (FR-014, FR-016).
        builder = build_turn_job
        if current.kind == "setup":
            from atc.flows import setup

            builder = setup.build_turn_job
        job = builder(svc, current, project, person_seq=int(seq or 0), conn=conn)
        created = followups.create_in(conn, svc, project, job)
        if created.state != "queued":
            raise Rejected(created.note or f"the turn is {created.state}")
        ws.record_turn(
            session.id,
            created.id,
            int(seq or 0),
            actor_tenant_id=actor_tenant_id or account_id,
            conn=conn,
        )
    return message, created


# ── settle ───────────────────────────────────────────────────────────────────


def _session(conn: Any, job: Any) -> Session | None:
    """The session this turn answers, by the packet: a copy of the job (a
    login fault's requeue) settles it too. A session that has moved on to
    another person message is not this turn's."""
    store = _store(job.workspace_id)
    session = store.by_job(job.id, conn=conn)
    sid = job.packet.get("session_id")
    if session is None and isinstance(sid, str):
        try:
            session = store.get(sid, conn=conn)
        except NotFound:
            return None
        if session.turn_seq != job.packet.get("person_seq"):
            return None
    return session


def _attempt_runner(conn: Any, job: Any) -> str | None:
    row = conn.execute(
        "SELECT runner_id FROM attempts WHERE workspace_id = %s AND job_id = %s "
        "ORDER BY ordinal DESC LIMIT 1",
        (job.workspace_id, job.id),
    ).fetchone()
    return str(row["runner_id"]) if row and row["runner_id"] else None


def exhausted(conn: Any, job: Any) -> bool:
    """Every attempt at this person message is used: its turns' attempts
    (a retry of the message is a new job of the same session and sequence)
    reach `MAX_ATTEMPTS` (S3.6)."""
    row = conn.execute(
        "SELECT count(*) AS used FROM attempts a JOIN jobs j ON j.id = a.job_id "
        "AND j.workspace_id = a.workspace_id WHERE j.workspace_id = %s "
        "AND j.kind = %s AND j.target = %s AND j.packet->'person_seq' = %s::jsonb",
        (
            job.workspace_id,
            job.kind,
            f"{'setup' if job.kind == 'setup_turn' else 'authoring'}:"
            f"{job.packet.get('session_id')}",
            json.dumps(job.packet.get("person_seq")),
        ),
    ).fetchone()
    return int(row["used"]) >= MAX_ATTEMPTS


def _line(text: str) -> str:
    one = " ".join(str(text).replace("\x00", " ").split()) or "the turn failed"
    return redact_text(one, max_len=NOTE_MAX)[:NOTE_MAX]


def fail_turn(
    conn: Any, job: Any, what: str, *, exhausted: bool, cancelled: bool = False
) -> tuple[str, str]:
    """A one-line `plane` message and the session `open` (cancelled, or
    attempts left) or `failed` (exhausted) (S3.6, FR-019)."""
    session = _session(conn, job)
    note = _line(what)
    if session is not None and session.state in _PRE_SETTLE:
        store = _store(job.workspace_id)
        store.add_message(session.id, "plane", note, job_id=job.id, conn=conn)
        # The pin follows the runner that settled the turn, a failed one too;
        # another runner's pin drops the stale provider session (FR-016).
        runner = _attempt_runner(conn, job)
        if runner is not None:
            store.set_pin(session.id, runner, conn=conn)
        to = "failed" if exhausted and not cancelled else "open"
        store.transition(conn, session.id, _PRE_SETTLE, to)
    state = "cancelled" if cancelled else ("exhausted" if exhausted else "failed")
    return state, note[:120]


def reconciled(conn: Any, job: Any, state: str, why: str) -> None:
    """A turn the lease reconcile ended (D4), in its transaction: a re-queued
    one makes its session `turn_queued` again (FR-004); exhausted or failed
    settles as a failure (S3.6); `needs_human` keeps the session on its turn
    with one `plane` line, held until `clear_hold`."""
    if state == "queued":
        session = _session(conn, job)
        if session is not None and session.state == "turn_running":
            _store(job.workspace_id).transition(
                conn, session.id, ("turn_running",), "turn_queued"
            )
        return
    if state in ("exhausted", "failed"):
        fail_turn(
            conn,
            job,
            "The turn was lost with its runner.",
            exhausted=state == "exhausted",
        )
        return
    session = _session(conn, job)
    if state == HOLD and session is not None and session.state in _PRE_SETTLE:
        note = _line(f"The turn needs a human: {why}")
        _store(job.workspace_id).add_message(
            session.id, "plane", note, job_id=job.id, conn=conn
        )


def _result(detail: Mapping[str, Any]) -> tuple[dict | None, str]:
    turn = detail.get("turn")
    if not isinstance(turn, Mapping):
        return None, "the turn reported no result"
    try:
        size = len(json.dumps(turn, ensure_ascii=False, allow_nan=False).encode())
    except (TypeError, ValueError):
        return None, "the turn result is not valid JSON"
    if size > RESULT_MAX:
        return None, "the turn result exceeds 512 KiB"
    if turn.get("kind") not in ("ask", "propose", "plan"):
        return (
            None,
            f"the turn result names an unknown kind {str(turn.get('kind'))[:40]!r}",
        )
    reply = turn.get("reply")
    choices = turn.get("choices")  # optional: absent or null is none
    choices = [] if choices is None else choices
    if not isinstance(reply, str) or not reply.strip():
        return None, "the turn result has no reply"
    if not isinstance(choices, list) or not all(isinstance(c, str) for c in choices):
        return None, "the turn result's choices are not strings"
    if len(reply.encode()) > MESSAGE_MAX:
        return None, f"the turn result's reply exceeds {MESSAGE_MAX} bytes"
    held = turn.get("provider_session")
    if held is not None and (not isinstance(held, str) or len(held) > 256):
        return None, "the turn result's provider session is invalid"
    if any("\x00" in t for t in (reply, held or "", *choices)):
        return None, "the turn result contains a NUL character"
    return dict(turn), ""


def settle_turn(conn, plan, job, outcome, detail, charged):
    """The terminal report of a turn (S3.4 to S3.6, S3.8)."""
    del plan, charged
    if outcome != "succeeded":
        what = detail.get("note") or detail.get("reason") or detail.get("error")
        return fail_turn(
            conn,
            job,
            f"The turn failed: {what or outcome}",
            exhausted=exhausted(conn, job),
        )
    turn, reason = _result(detail)
    if turn is None:
        return fail_turn(
            conn, job, f"The turn failed: {reason}", exhausted=exhausted(conn, job)
        )
    session = _session(conn, job)
    if session is None or session.state not in _PRE_SETTLE:
        return "succeeded", "the session moved on"
    try:
        with conn.transaction():  # a store refusal undoes this settle's writes
            return _succeeded(conn, job, session, turn)
    except Rejected as exc:
        return fail_turn(
            conn, job, f"The turn failed: {exc}", exhausted=exhausted(conn, job)
        )


def _succeeded(conn, job, session: Session, turn: dict) -> tuple[str, str]:
    store = _store(job.workspace_id)
    store.add_message(
        session.id,
        "assistant",
        turn["reply"],
        choices=turn.get("choices") or (),  # a list, checked by `_result`
        job_id=job.id,
        conn=conn,
    )
    # The pin follows the runner that settled the turn (FR-016).
    runner = _attempt_runner(conn, job)
    held = turn.get("provider_session")
    store.record_result(
        session.id,
        runner_id=runner,
        provider_session=held if isinstance(held, str) and held else None,
        conn=conn,
    )
    if turn["kind"] == "ask":
        store.transition(conn, session.id, _PRE_SETTLE, "open")
        return "succeeded", "asked"
    report = _REPORT.get()
    checked = report["turn"] if report is not None and report["job"] == job.id else turn
    if (session.kind, checked["kind"]) == ("authoring", "propose"):
        return _propose(conn, store, job, session, checked)
    if (session.kind, checked["kind"]) == ("setup", "plan"):
        setup_plan.settle_plan(conn, job, session, checked, job.packet["facts"])
        return "succeeded", "plan settled"
    raise Rejected("unknown_kind")


def _propose(conn, store: AuthoringStore, job, session: Session, turn: dict):
    control = str((job.packet.get("control") or {}).get("full_name") or job.repo)
    report = _REPORT.get()
    if report is not None and report["job"] == job.id:
        turn = report["turn"]  # unredacted: redaction must refuse, not rewrite
    spec = _pin(turn.get("spec"), control)
    read = report.get("spec") if report is not None else None
    text = inputs = None
    if spec is not None and read is not None and read[0] == _spec_key(job.id, spec):
        text, inputs = read[1], read[2]
    proposal = {"items": turn.get("proposal")}
    repos = [str(r.get("full_name")) for r in job.packet.get("repositories") or ()]
    errors = authoring_validate.validate(
        proposal,
        project_repos=repos,
        control=control,
        org=str(job.packet.get("org") or ""),
        spec=spec,
        spec_text=text,
        inputs_problem=inputs,
    )
    if not errors:
        candidate = replace(session, spec=spec, proposal=proposal)
        for index in range(len(proposal["items"])):
            try:
                authoring_filing.assemble(candidate, proposal["items"], index)
            except Rejected as exc:
                errors.append(str(exc))
    if errors:
        listed = "; ".join(errors[:40])
        message = redact_text(f"The proposal was not valid: {listed}", max_len=4000)
        store.add_message(session.id, "plane", message, job_id=job.id, conn=conn)
        store.transition(conn, session.id, _PRE_SETTLE, "open")
        return "succeeded", "proposal invalid"
    store.transition(
        conn,
        session.id,
        _PRE_SETTLE,
        "proposed",
        spec=spec,
        proposal=proposal,
        validation=[],
    )
    return "succeeded", f"proposed {len(proposal['items'])} item(s)"


def _pin(raw: Any, control: str) -> dict[str, Any] | None:
    """The pin a turn names: its sha and path in the control repository,
    nothing else the runner sent (an extra key is never stored)."""
    if not isinstance(raw, Mapping):
        return None
    return {"repo": control, "sha": raw.get("sha"), "path": raw.get("path")}


def _spec_key(job_id: str, spec: Mapping[str, Any]) -> str:
    return f"{job_id}:{spec.get('repo')}@{spec.get('sha')}:{spec.get('path')}"


@contextlib.contextmanager
def spec_read(
    svc: Services, workspace_id: str, job_id: str, outcome: str, raw: Mapping
) -> Iterator[None]:
    """For a `propose` turn's settle: the report as sent (`raw`, never
    stored) and its pinned spec read at the sha before the lease transaction;
    an unreadable spec validates as `spec_missing`, and a declared-inputs
    manifest every implement job would refuse as `spec_inputs`."""
    turn = raw.get("turn") if outcome == "succeeded" else None
    token = None
    if isinstance(turn, Mapping) and turn.get("kind") == "propose":
        spec = turn.get("spec")
        read = _read_spec(svc, workspace_id, job_id, spec)
        if read is not None:  # a turn of this workspace (a no-spec one too)
            token = _REPORT.set({"job": job_id, "turn": dict(turn), "spec": read})
    elif isinstance(turn, Mapping) and turn.get("kind") == "plan":
        token = _REPORT.set({"job": job_id, "turn": dict(turn), "spec": None})
    try:
        yield
    finally:
        if token is not None:
            _REPORT.reset(token)


def _read_spec(
    svc: Services, workspace_id: str, job_id: str, spec: Any
) -> tuple[str, str | None, str | None] | None:
    """(key, spec text or None, inputs problem or None) for the pin."""
    if not valid_uuid(job_id):  # the lease store answers the 404
        return None
    with svc.database().transaction() as conn:
        row = conn.execute(
            "SELECT j.kind, j.packet, p.account_id FROM jobs j JOIN projects p ON "
            "p.id = j.project_id WHERE j.workspace_id = %s AND j.id = %s",
            (workspace_id, job_id),
        ).fetchone()
        if row is None or row["kind"] != KIND:
            return None
        inst = intake.live_installation(conn, "atc", int(row["account_id"]))
    control = str(((row["packet"] or {}).get("control") or {}).get("full_name") or "")
    pin = _pin(spec, control)
    if pin is None:
        return "", None, None
    if (
        authoring_validate.pin_errors(pin, control)
        or inst is None
        or inst.status != "active"
    ):
        return _spec_key(job_id, pin), None, None
    try:
        text = queries.repo_file(
            svc.apps, svc.github, inst.installation_id, control, pin["path"], pin["sha"]
        )
    except (GitHubUnavailable, GitHubError, AppNotConfigured):
        text = None
    inputs = None
    if text is not None:
        inputs = _inputs_problem(svc, inst.installation_id, control, pin)
    return _spec_key(job_id, pin), text, inputs


def _inputs_problem(
    svc: Services, installation_id: int, control: str, pin: Mapping[str, Any]
) -> str | None:
    """Why implement would refuse the feature's `inputs.json` at the pin, or
    None: the same `spec_inputs.resolve` every implement job runs, so a
    proposal never files stories that cannot start (web#1464)."""
    feature = posixpath.dirname(str(pin["path"]))

    def read(path: str, cap: int) -> bytes | None:
        try:
            return queries.repo_bytes(
                svc.apps,
                svc.github,
                installation_id,
                control,
                posixpath.join(feature, path),
                str(pin["sha"]),
                cap,
            )
        except GitHubUnavailable:
            raise
        except GitHubError as exc:
            raise spec_inputs.SpecInputError(
                f"{path} is unreadable ({exc.status})"
            ) from None

    try:
        spec_inputs.resolve(read)
    except spec_inputs.SpecInputError as exc:
        return str(exc)
    except (GitHubUnavailable, AppNotConfigured):
        return f"{spec_inputs.MANIFEST} is unreadable"
    return None


def on_claim(conn: Any, job: Any) -> None:
    """A claimed turn makes its session `turn_running` (a re-claim after an
    abandon finds it there already)."""
    session = _session(conn, job)
    if session is not None and session.state == "turn_queued":
        _store(job.workspace_id).transition(
            conn, session.id, ("turn_queued",), "turn_running"
        )


# ── views ────────────────────────────────────────────────────────────────────


def live_turn(conn: Any, session: Session) -> dict[str, Any] | None:
    """The live-turn view (S3.7, FR-020): queued or running, the claiming
    runner's name, and whether an online runner serves the control
    repository; None without a live turn."""
    live = _live(conn, session.workspace_id, session.id)
    if live is None:
        return None
    project = conn.execute(
        "SELECT control_repo_id FROM projects WHERE workspace_id = %s AND id = %s",
        (session.workspace_id, session.project_id),
    ).fetchone()
    control = int(project["control_repo_id"]) if project else 0
    runners = _runners(conn, session.workspace_id)
    claimed = conn.execute(
        "SELECT a.runner_id FROM attempts a JOIN leases l ON l.attempt_id = a.id "
        "WHERE a.workspace_id = %s AND a.job_id = %s",
        (session.workspace_id, live["id"]),
    ).fetchone()
    name = runner_id = None
    if claimed is not None:
        runner_id, name = next(
            ((r.id, r.name) for r in runners if r.id == str(claimed["runner_id"])),
            (None, None),
        )
    return {
        "job_id": str(live["id"]),
        "state": "queued" if live["state"] == "queued" else "running",
        "runner_id": runner_id,
        "runner_name": name,
        # A pinned turn waits for its runner only (the claim's rule).
        "runner_available": any(
            serves(
                r,
                control,
                live["runtime"],
                int((live["packet"] or {}).get("min_protocol") or MIN_PROTOCOL),
            )
            for r in runners
            if r.id == (live["packet"] or {}).get("runner_id", r.id)
        ),
    }


def busy_branches(conn: Any, workspace_id: str, repo_id: int) -> list[str]:
    """`authoring/<sid>` of every session whose branch may still be used, for
    the reap of the control repository (research.md §5)."""
    rows = conn.execute(
        "SELECT s.branch FROM authoring_sessions s JOIN projects p ON p.id = "
        "s.project_id AND p.workspace_id = s.workspace_id WHERE s.workspace_id = %s "
        "AND p.control_repo_id = %s AND s.state = ANY(%s)",
        (workspace_id, int(repo_id), list(BRANCH_STATES)),
    ).fetchall()
    return [str(r["branch"]) for r in rows]


def _redacted(value: Any, depth: int = 0) -> Any:
    """`redact` with the turn's own bounds: issue bodies and replies exceed
    the 8 KiB default string cap, and the 512 KiB total bounds the rest."""
    if depth > 8:
        return "[truncated]"
    if isinstance(value, str):
        return redact_text(value, max_len=RESULT_MAX)
    if isinstance(value, Mapping):
        return {redact_text(str(k)): _redacted(v, depth + 1) for k, v in value.items()}
    if isinstance(value, list):
        return [_redacted(v, depth + 1) for v in value]
    return value


def bound_report(
    svc: Services,
    workspace_id: str,
    job_id: str,
    outcome: str,
    detail: Mapping[str, Any],
    raw: Mapping[str, Any],
) -> tuple[str, Mapping[str, Any]]:
    """A turn's report before the lease transaction: a result above 512 KiB
    fails the attempt with a note (S3.8); any other keeps its result whole,
    redacted under the turn's bounds. Other kinds pass through."""
    if "turn" not in raw or not valid_uuid(job_id):
        return outcome, detail
    with svc.database().transaction() as conn:
        row = conn.execute(
            "SELECT kind FROM jobs WHERE workspace_id = %s AND id = %s",
            (workspace_id, job_id),
        ).fetchone()
    if row is None or row["kind"] not in (KIND, "setup_turn"):
        return outcome, detail
    try:
        size = len(json.dumps(raw["turn"], ensure_ascii=False).encode())
    except (TypeError, ValueError):
        size = 0
    if size > RESULT_MAX:
        rest = {k: v for k, v in detail.items() if k != "turn"}
        return "failed", {**rest, "note": OVERSIZED, "oversized": True}
    return outcome, {**detail, "turn": _redacted(raw["turn"])}
