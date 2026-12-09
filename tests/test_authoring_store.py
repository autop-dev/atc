"""Authoring sessions and messages store (control spec 042 US1, S1.1 to S1.6)
on the disposable database."""

from __future__ import annotations

import datetime as dt
import inspect
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor

import psycopg
import pytest
from psycopg.conninfo import conninfo_to_dict, make_conninfo

from atc.db import Conflict, Database, NotFound, Rejected
from atc.db.migrate import load_migrations, migrate
from atc.store import actions as outbox
from atc.store import authoring
from atc.store.authoring import MESSAGE_MAX, AuthoringStore
from atc.store.project_members import ProjectMemberStore
from tests import factories as f
from tests.conftest import TEST_DATABASE_URL, requires_db

pytestmark = requires_db

SHA = "a" * 40


def _tenant_of(db: Database, ws_id: str) -> str:
    with db.transaction() as conn:
        return str(
            conn.execute(
                "SELECT tenant_id FROM workspaces WHERE id = %s", (ws_id,)
            ).fetchone()["tenant_id"]
        )


def _runner(db: Database, ws_id: str, name: str = "mini") -> str:
    with db.transaction() as conn:
        return str(
            conn.execute(
                "INSERT INTO runners (workspace_id, name) VALUES (%s, %s) RETURNING id",
                (ws_id, name),
            ).fetchone()["id"]
        )


def _audit(db: Database, ws_id: str) -> list[tuple[str, dict]]:
    with db.transaction() as conn:
        rows = conn.execute(
            "SELECT action, detail FROM audit_log WHERE workspace_id = %s "
            "AND action LIKE 'authoring.%%' ORDER BY id",
            (ws_id,),
        ).fetchall()
    return [(r["action"], r["detail"]) for r in rows]


@pytest.fixture
def ws(db):
    """(store, project, account, jobs) for alice."""
    ws_id, project, jobs = f.workspace_with_project(db, "alice", 1)
    return AuthoringStore(db, ws_id), project, _tenant_of(db, ws_id), jobs


def _job(ws, key: str = "turn"):
    _, project, _, jobs = ws
    return jobs.create_job(f.job(project.id, key=key))


def _sibling_project(db: Database, project, name: str = "Beta") -> str:
    with db.transaction() as conn:
        return str(
            conn.execute(
                "INSERT INTO projects (workspace_id, account_id, name, slug, "
                "board_number, board_node_id, control_repo_id) SELECT workspace_id, "
                "account_id, %s, lower(%s), board_number + 1, board_node_id || '-b', "
                "control_repo_id FROM projects WHERE id = %s RETURNING id",
                (name, name, project.id),
            ).fetchone()["id"]
        )


# ── S1.1 ─────────────────────────────────────────────────────────────────────


def test_a_new_session_is_open_and_empty_and_listed_newest_first(db, ws):
    store, project, account, _ = ws
    first = store.create(project.id, account)
    assert first.workspace_id == store.workspace_id
    assert first.project_id == project.id and first.created_by == account
    assert (first.title, first.state, first.branch) == (
        "",
        "open",
        f"authoring/{first.id}",
    )
    assert first.runner_id is None and first.spec is None and first.proposal is None
    assert first.spec_pin is None and first.filing is None and first.messages == ()
    assert first.created_at and first.updated_at

    second = store.create(project.id, account)
    assert [s.id for s in store.list(project.id)] == [second.id, first.id]
    # Activity moves a session to the top.
    store.add_message(first.id, "person", "Back to the first idea")
    listed = store.list(project.id)
    assert [s.id for s in listed] == [first.id, second.id]
    assert listed[0].title == "Back to the first idea"
    assert listed[0].state == "open" and listed[0].created_by == account
    assert _audit(db, store.workspace_id)[0][0] == "authoring.created"


def test_create_refuses_an_unknown_project_or_account(ws):
    store, project, _, _ = ws
    with pytest.raises(NotFound):
        store.create(str(uuid.uuid4()), None)
    with pytest.raises(NotFound):
        store.create("not-a-uuid", None)
    with pytest.raises(NotFound):
        store.create(project.id, str(uuid.uuid4()))
    assert store.create(project.id, None).created_by is None


def test_workspace_authoring_history_scope_and_order(db, ws):
    store, project, account, _ = ws
    sibling = _sibling_project(db, project)
    sessions = [
        store.create(project.id if i % 2 == 0 else sibling, account) for i in range(25)
    ]
    stamp = dt.datetime(2026, 1, 2, tzinfo=dt.UTC)
    with db.transaction() as conn:
        for i, session in enumerate(sessions):
            state = authoring.STATES[i % len(authoring.STATES)]
            created = stamp - dt.timedelta(minutes=i)
            updated = stamp - dt.timedelta(hours=i // 2)
            conn.execute(
                "UPDATE authoring_sessions SET state = %s, title = %s, "
                "created_at = %s, updated_at = %s WHERE id = %s",
                (state, "" if i == 0 else state, created, updated, session.id),
            )
        # An exact time tie exercises the final UUID order.
        conn.execute(
            "UPDATE authoring_sessions SET created_at = %s, updated_at = %s "
            "WHERE id = ANY(%s::uuid[])",
            (stamp, stamp, [sessions[0].id, sessions[1].id]),
        )
    foreign_ws, foreign_project, _ = f.workspace_with_project(db, "mallory", 93)
    AuthoringStore(db, foreign_ws).create(foreign_project.id, None)

    rows = store.list_workspace()
    tied = sorted((sessions[0].id, sessions[1].id))
    expected_ids = [*tied, *(session.id for session in sessions[2:])]
    assert [row.id for row in rows] == expected_ids
    assert {row.state for row in rows} == set(authoring.STATES)
    assert {row.project_id for row in rows} == {project.id, sibling}
    assert {row.project_name for row in rows} == {project.name, "Beta"}
    assert rows[0].title == "" or rows[1].title == ""
    assert len(rows) == len(sessions)


# ── S1.2 ─────────────────────────────────────────────────────────────────────


def test_messages_get_a_dense_sequence_roles_jobs_and_move_updated_at(db, ws):
    store, project, account, _ = ws
    session = store.create(project.id, account)
    job = _job(ws)
    one = store.add_message(
        session.id, "person", "## Add billing\n\nmore", account_id=account
    )
    two = store.add_message(
        session.id, "assistant", "Which plan?", choices=["Free", "Pro"], job_id=job.id
    )
    three = store.add_message(session.id, "plane", "Turn failed: timeout")
    assert [m.seq for m in (one, two, three)] == [1, 2, 3]
    assert one.author_id == account and one.job_id is None
    assert two.job_id == job.id and two.choices == ("Free", "Pro")

    read = store.get(session.id)
    assert [(m.seq, m.role, m.content) for m in read.messages] == [
        (1, "person", "## Add billing\n\nmore"),
        (2, "assistant", "Which plan?"),
        (3, "plane", "Turn failed: timeout"),
    ]
    assert read.title == "Add billing"  # from the first person message only
    assert read.updated_at > session.updated_at
    assert all(m.created_at for m in read.messages)


def test_concurrent_appends_get_dense_unique_sequences(db, ws):
    store, project, _, _ = ws
    session = store.create(project.id, None)
    n = 12
    start = threading.Barrier(n)

    def append(i: int) -> int:
        start.wait()
        return store.add_message(session.id, "person", f"message {i}").seq

    with ThreadPoolExecutor(n) as pool:  # one connection and transaction each
        seqs = list(pool.map(append, range(n)))
    assert sorted(seqs) == list(range(1, n + 1))
    read = store.get(session.id)
    assert [m.seq for m in read.messages] == list(range(1, n + 1))
    assert sorted(m.content for m in read.messages) == sorted(
        f"message {i}" for i in range(n)
    )

    # A second writer waits on the session's lock, then takes the next number.
    with ThreadPoolExecutor(1) as pool:
        with db.transaction() as first:
            mine = store.add_message(session.id, "person", "held", conn=first)
            later = pool.submit(store.add_message, session.id, "assistant", "next")
            time.sleep(0.3)
            assert not later.done()
        assert (mine.seq, later.result(timeout=10).seq) == (n + 1, n + 2)
    assert [m.content for m in store.get(session.id).messages][-2:] == [
        "held",
        "next",
    ]


def test_an_older_transaction_writing_last_sorts_newest(db, ws):
    store, project, _, _ = ws
    a = store.create(project.id, None)
    b = store.create(project.id, None)
    for write in (
        lambda conn: store.add_message(a.id, "person", "late", conn=conn),
        lambda conn: store.record_result(a.id, provider_session="c-1", conn=conn),
    ):
        with db.transaction() as old:
            old.execute("SELECT 1")  # the transaction has started
            time.sleep(0.05)
            store.add_message(b.id, "person", "committed first")
            newer = store.get(b.id).updated_at
            write(old)
        assert store.get(a.id).updated_at > newer
        assert [s.id for s in store.list(project.id)] == [a.id, b.id]


def test_message_role_size_and_references_are_checked(ws):
    store, project, _, _ = ws
    session = store.create(project.id, None)
    with pytest.raises(Rejected, match="role"):
        store.add_message(session.id, "system", "hi")
    with pytest.raises(Rejected, match="bytes"):
        store.add_message(session.id, "person", "")
    with pytest.raises(Rejected, match="bytes"):
        store.add_message(session.id, "person", "é" * (MESSAGE_MAX // 2 + 1))
    exact = store.add_message(session.id, "person", "x" * MESSAGE_MAX)
    assert exact.seq == 1  # the refused ones took no sequence number
    with pytest.raises(NotFound):
        store.add_message(session.id, "assistant", "ok", job_id=str(uuid.uuid4()))
    with pytest.raises(Rejected, match="choices"):
        store.add_message(session.id, "assistant", "ok", choices=[1])
    long = store.add_message(store.create(project.id, None).id, "person", "w " * 90)
    assert len(store.get(long.session_id).title) == authoring.TITLE_MAX


# ── S1.3 ─────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("path", "end"),
    [
        (["turn_running", "open"], "open"),
        (["turn_running", "proposed", "filing", "filing", "filed"], "filed"),
        (["turn_running", "proposed", "open"], "open"),
        (["turn_running", "failed", "turn_queued", "open"], "open"),
        (["turn_running", "failed", "closed"], "closed"),
        (["turn_running", "turn_queued", "turn_running", "open"], "open"),
        (["proposed"], "proposed"),
        (["failed"], "failed"),
        (["open", "closed"], "closed"),
    ],
)
def test_every_allowed_transition_is_audited_in_its_transaction(db, ws, path, end):
    store, project, account, _ = ws
    session = store.create(project.id, account)
    store.add_message(session.id, "person", "Plan it")
    job = _job(ws)
    queued = store.record_turn(session.id, job.id, 1)
    assert (queued.state, queued.turn_job_id, queued.turn_seq) == (
        "turn_queued",
        job.id,
        1,
    )
    state = "turn_queued"
    for to in path:
        # A retry from `failed` is a new turn and names it again.
        turn = {"turn_job_id": job.id, "turn_seq": 1} if state == "failed" else {}
        with db.transaction() as conn:
            moved = store.transition(conn, session.id, (state,), to, **turn)
        assert moved.state == to
        state = to
    assert store.get(session.id).state == end
    audit = _audit(db, store.workspace_id)
    assert [a for a, _ in audit] == [
        "authoring.created",
        "authoring.turn_queued",
        *(f"authoring.{to}" for to in path),
    ]
    assert audit[1][1] == {
        "session_id": session.id,
        "project_id": project.id,
        "from": "open",
        "job_id": job.id,
    }


def test_a_refused_transition_changes_and_audits_nothing(db, ws):
    store, project, _, _ = ws
    session = store.create(project.id, None)
    store.add_message(session.id, "person", "Plan it")
    with db.transaction() as conn, pytest.raises(Conflict, match="session is open"):
        store.transition(conn, session.id, ("open",), "filed")
    with db.transaction() as conn, pytest.raises(Conflict, match="session is open"):
        store.transition(conn, session.id, ("proposed",), "filing")
    with pytest.raises(Conflict):  # a second turn while one is queued
        store.record_turn(session.id, _job(ws).id, 1)
        store.record_turn(session.id, _job(ws, "second").id, 1)
    assert store.get(session.id).state == "turn_queued"
    with db.transaction() as conn:
        store.transition(conn, session.id, ("turn_queued",), "open")
        store.transition(conn, session.id, ("open",), "closed")
    for to in ("open", "turn_queued", "failed"):
        with db.transaction() as conn, pytest.raises(Conflict, match="closed"):
            store.transition(conn, session.id, ("closed",), to)
    assert [a for a, _ in _audit(db, store.workspace_id)] == [
        "authoring.created",
        "authoring.turn_queued",
        "authoring.open",
        "authoring.closed",
    ]
    for write in (
        lambda: store.add_message(session.id, "person", "again"),
        lambda: store.record_result(session.id, provider_session="x"),
        lambda: store.record_filing(session.id, {0: {"issue": "a/b#1"}}),
        lambda: store.set_pin(session.id, None),
    ):
        with pytest.raises(Conflict, match="closed"):
            write()
    with db.transaction() as conn, pytest.raises(TypeError, match="state"):
        store.transition(conn, session.id, ("closed",), "open", state="open")


@pytest.mark.parametrize("grant", ["project", "sibling", "revoked", "none"])
def test_confirmer_must_be_an_owner_or_current_member_of_the_project(db, ws, grant):
    store, project, account, _ = ws
    member, _ = f.tenant(db, "bob", 43)
    members = ProjectMemberStore(db, store.workspace_id)
    if grant != "none":
        target = _sibling_project(db, project) if grant == "sibling" else project.id
        members.grant(target, member.id, actor_tenant_id=account)
        if grant == "revoked":
            members.revoke(target, member.id, actor_tenant_id=account)
    session = store.create(project.id, account)
    before = _audit(db, store.workspace_id)

    if grant == "project":
        with db.transaction() as conn:
            moved = store.transition(
                conn, session.id, ("open",), "closed", confirmed_by=member.id
            )
        assert moved.confirmed_by == member.id
        assert store.get(session.id).confirmed_by == member.id
        assert _audit(db, store.workspace_id)[-1][0] == "authoring.closed"
    else:
        with pytest.raises(NotFound), db.transaction() as conn:
            store.transition(
                conn, session.id, ("open",), "closed", confirmed_by=member.id
            )
        unchanged = store.get(session.id)
        assert unchanged.state == "open" and unchanged.confirmed_by is None
        assert _audit(db, store.workspace_id) == before


def test_a_rolled_back_transition_leaves_no_audit_row(db, ws):
    store, project, _, _ = ws
    session = store.create(project.id, None)
    store.add_message(session.id, "person", "Plan it")
    store.record_turn(session.id, _job(ws).id, 1)
    with pytest.raises(RuntimeError), db.transaction() as conn:
        store.transition(conn, session.id, ("turn_queued",), "turn_running")
        raise RuntimeError("settle failed after the transition")
    assert store.get(session.id).state == "turn_queued"
    assert [a for a, _ in _audit(db, store.workspace_id)][-1] == "authoring.turn_queued"


# ── S1.4 ─────────────────────────────────────────────────────────────────────


def test_result_pin_and_filing_round_trip_verbatim(db, ws):
    store, project, account, _ = ws
    session = store.create(project.id, account)
    job = _job(ws)
    store.add_message(session.id, "person", "Plan billing")
    store.record_turn(session.id, job.id, 1)
    runner = _runner(db, store.workspace_id)
    spec = {"repo": "alice-org/app", "sha": SHA, "path": "specs/001-x/spec.md"}
    proposal = {
        "items": [
            {"index": 0, "kind": "epic", "title": "Billing", "priority": "P1"},
            {"index": 1, "kind": "story", "parent": 0, "title": "Plans ✓"},
        ],
        "discarded": False,
    }
    reasons = ["items[1]: size_budget"]
    stored = store.record_result(
        session.id,
        runner_id=runner,
        provider_session="claude-session-1",
        spec=spec,
        proposal=proposal,
        validation=reasons,
    )
    assert stored.state == "turn_queued"  # recording is not a transition
    assert store.by_job(job.id).id == session.id
    assert store.by_job(str(uuid.uuid4())) is None and store.by_job("x") is None

    read = store.get(session.id)
    assert (read.spec, read.proposal, read.validation) == (spec, proposal, reasons)
    assert read.spec_pin == f"alice-org/app@{SHA}:specs/001-x/spec.md"
    assert (read.runner_id, read.provider_session) == (runner, "claude-session-1")

    store.record_filing(
        session.id,
        {0: {"issue": "alice-org/app#7"}, 1: {"error": "422: label"}},
        confirmed_by=account,
    )
    linked = {"issue": "alice-org/app#8", "error": "422: sub-issue"}
    assert store.record_filing(session.id, {1: linked}).filing["items"]["1"] == linked
    store.record_filing(
        session.id, {1: {"issue": "alice-org/app#8"}}, merge={"merged": True}
    )
    read = store.get(session.id)
    assert read.filing == {
        "items": {"0": {"issue": "alice-org/app#7"}, "1": {"issue": "alice-org/app#8"}},
        "merge": {"merged": True},
    }
    assert read.confirmed_by == account

    # The same runner keeps its provider session; another or none drops it.
    assert store.set_pin(session.id, runner).provider_session == "claude-session-1"
    other = _runner(db, store.workspace_id, "studio")
    moved = store.set_pin(session.id, other)
    assert (moved.runner_id, moved.provider_session) == (other, None)
    assert store.set_pin(session.id, None).runner_id is None

    # A result from another runner drops the old runner's provider session.
    store.record_result(session.id, runner_id=runner, provider_session="claude-2")
    moved = store.record_result(session.id, runner_id=other)
    assert (moved.runner_id, moved.provider_session) == (other, None)
    kept = store.record_result(session.id, runner_id=other, provider_session="c-3")
    assert store.record_result(session.id, runner_id=other).provider_session == "c-3"
    assert kept.spec == spec  # fields left None are kept


def test_result_and_filing_shapes_are_checked(db, ws):
    store, project, _, _ = ws
    session = store.create(project.id, None)
    with pytest.raises(Rejected, match="spec pin"):
        store.record_result(session.id, spec={"sha": SHA})
    with pytest.raises(Rejected, match="KiB"):
        store.record_result(session.id, proposal={"body": "x" * authoring.JSON_MAX})
    for bad in (
        {-1: {"issue": "a/b#1"}},
        {0: {}},
        {0: {"issue": "", "x": 1}},
        {0: {"x": "e"}},
        {0: {"issue": "a/b#1", "error": ""}},
        {"0": {"issue": "a/b#1"}},
    ):
        with pytest.raises(Rejected, match="filing item"):
            store.record_filing(session.id, bad)
    with pytest.raises(NotFound):
        store.set_pin(session.id, str(uuid.uuid4()))
    assert store.get(session.id).filing is None
    with pytest.raises(Rejected, match="NUL"):
        store.add_message(session.id, "person", "a\x00b")
    with pytest.raises(Rejected, match="NUL"):
        store.record_result(session.id, proposal={"title": "a\x00b"})
    with pytest.raises(Rejected, match="not JSON"):
        store.record_result(session.id, proposal={"x": object()})
    # Non-ASCII text is measured in UTF-8 bytes, not escaped JSON.
    wide = {"body": "界" * (authoring.JSON_MAX // 4)}
    assert store.record_result(session.id, proposal=wide).proposal == wide
    # A transition's fields get the same checks as the record_* calls.
    store.add_message(session.id, "person", "Plan it")
    with pytest.raises(NotFound, match="person message"):
        store.record_turn(session.id, _job(ws).id, 2)
    store.add_message(session.id, "assistant", "Which?")
    with pytest.raises(NotFound, match="person message"):
        store.record_turn(session.id, _job(ws).id, 3)
    store.record_turn(session.id, _job(ws).id, 1)
    with db.transaction() as conn, pytest.raises(Rejected, match="spec pin"):
        store.transition(conn, session.id, ("turn_queued",), "proposed", spec={})
    # The pin is an object of strings, never an array of its key names.
    for bad in (["repo", "sha", "path"], {"repo": "o/r", "sha": 1, "path": "p"}):
        with db.transaction() as conn, pytest.raises(Rejected, match="spec pin"):
            store.transition(conn, session.id, ("turn_queued",), "proposed", spec=bad)
    assert store.get(session.id).state == "turn_queued"
    with db.transaction() as conn, pytest.raises(Rejected, match="title"):
        store.transition(conn, session.id, ("turn_queued",), "open", title="t" * 101)
    # One session per turn job.
    other = store.create(project.id, None)
    store.add_message(other.id, "person", "Plan it")
    with pytest.raises(Conflict, match="another session"):
        store.record_turn(other.id, _job(ws).id, 1)
    # A literal backslash-u0000 is text, not a NUL; a lone surrogate is refused.
    literal = {"body": "escape \\u0000 in C"}
    assert store.record_result(other.id, proposal=literal).proposal == literal
    with pytest.raises(Rejected, match="UTF-8"):
        store.add_message(other.id, "person", "\ud800")
    with pytest.raises(NotFound):
        store.record_turn("not-a-uuid", _job(ws).id, 1)
    with pytest.raises(Rejected, match="not JSON"):
        store.record_result(other.id, proposal={"score": float("nan")})
    with pytest.raises(Rejected, match="provider_session"):
        store.record_result(other.id, provider_session="x\x00")
    with pytest.raises(Rejected, match="text"):
        store.add_message(other.id, "person", b"bytes")  # type: ignore[arg-type]


def test_record_filing_accepts_and_carries_assignment_keys(db, ws):
    store, project, account, _ = ws
    session = store.create(project.id, account)
    first = {
        "issue": "alice-org/app#7",
        "assignees": ["alice"],
        "not_assigned": ["zed"],
        "assign_error": "GitHub refused one login",
    }
    stored = store.record_filing(session.id, {0: first})
    assert stored.filing["items"]["0"] == first
    linked = store.record_filing(session.id, {0: {"issue": "alice-org/app#7"}})
    assert linked.filing["items"]["0"] == first


def test_job_references_stay_within_the_session_project(db, ws):
    store, project, _, jobs = ws
    session = store.create(project.id, None)
    store.add_message(session.id, "person", "Plan it")
    with db.transaction() as conn:
        sibling = conn.execute(
            "INSERT INTO projects (workspace_id, account_id, name, slug, "
            "board_number, board_node_id, control_repo_id) SELECT workspace_id, "
            "account_id, 'Beta', 'beta', 2, 'PVT_b', control_repo_id FROM projects "
            "WHERE id = %s RETURNING id",
            (project.id,),
        ).fetchone()["id"]
    foreign = jobs.create_job(f.job(str(sibling), key="beta"))
    with pytest.raises(NotFound, match="job"):
        store.record_turn(session.id, foreign.id, 1)
    with pytest.raises(NotFound, match="job"):
        store.add_message(session.id, "assistant", "x", job_id=foreign.id)
    # The same runner written differently keeps its provider session.
    runner = _runner(db, store.workspace_id)
    store.record_result(session.id, runner_id=runner, provider_session="c-1")
    same = store.record_result(session.id, runner_id=runner.upper())
    assert same.provider_session == "c-1"


def test_entering_turn_queued_needs_the_turn_job_and_person_message(db, ws):
    store, project, _, _ = ws
    session = store.create(project.id, None)
    store.add_message(session.id, "person", "Plan it")
    store.add_message(session.id, "assistant", "Which?")
    job = _job(ws)
    for fields, error in (
        ({}, Rejected),
        ({"turn_job_id": job.id}, Rejected),
        ({"turn_seq": 1}, Rejected),
        ({"turn_job_id": job.id, "turn_seq": "1"}, Rejected),
        ({"turn_job_id": job.id, "turn_seq": 9}, NotFound),
        ({"turn_job_id": job.id, "turn_seq": 2}, NotFound),  # not a person's
        ({"turn_job_id": str(uuid.uuid4()), "turn_seq": 1}, NotFound),
    ):
        with db.transaction() as conn, pytest.raises(error):
            store.transition(conn, session.id, ("open",), "turn_queued", **fields)
    assert store.get(session.id).state == "open"
    assert [a for a, _ in _audit(db, store.workspace_id)] == ["authoring.created"]

    with db.transaction() as conn:
        queued = store.transition(
            conn, session.id, ("open",), "turn_queued", turn_job_id=job.id, turn_seq=1
        )
        store.transition(conn, session.id, ("turn_queued",), "turn_running")
        # A lost lease re-queues the same turn.
        again = store.transition(conn, session.id, ("turn_running",), "turn_queued")
        store.transition(conn, session.id, ("turn_queued",), "failed")
    assert (queued.turn_job_id, queued.turn_seq) == (job.id, 1)
    assert (again.turn_job_id, again.turn_seq) == (job.id, 1)
    # A retry is a new turn: the failed one's job is not reused silently.
    with db.transaction() as conn, pytest.raises(Rejected):
        store.transition(conn, session.id, ("failed",), "turn_queued")
    assert store.get(session.id).state == "failed"


def test_a_live_turn_keeps_its_job_and_person_message(db, ws):
    store, project, _, _ = ws
    session = store.create(project.id, None)
    store.add_message(session.id, "person", "Plan it")
    job = _job(ws)
    store.record_turn(session.id, job.id, 1)
    store.add_message(session.id, "person", "Plan it again")
    other = _job(ws, "other")
    changes = (
        {"turn_job_id": None},
        {"turn_seq": None},
        {"turn_job_id": other.id},
        {"turn_seq": 2},
    )
    for fields in changes:
        with db.transaction() as conn, pytest.raises(Rejected):
            store.transition(
                conn, session.id, ("turn_queued",), "turn_running", **fields
            )
    assert store.get(session.id).state == "turn_queued"
    with db.transaction() as conn:
        store.transition(conn, session.id, ("turn_queued",), "turn_running")
    for fields in changes:
        with db.transaction() as conn, pytest.raises(Rejected):
            store.transition(
                conn, session.id, ("turn_running",), "turn_queued", **fields
            )
    assert store.by_job(other.id) is None
    running = store.by_job(job.id)
    assert running is not None
    assert (running.id, running.state, running.turn_seq) == (
        session.id,
        "turn_running",
        1,
    )


def test_a_turn_answers_the_latest_person_message(ws):
    store, project, _, _ = ws
    session = store.create(project.id, None)
    store.add_message(session.id, "person", "First")
    store.add_message(session.id, "assistant", "Which?")
    store.add_message(session.id, "person", "Second")
    with pytest.raises(NotFound, match="latest"):
        store.record_turn(session.id, _job(ws).id, 1)
    assert store.record_turn(session.id, _job(ws).id, 3).turn_seq == 3


@pytest.mark.parametrize("state", ["open", "failed", "proposed", "filed", "closed"])
def test_delete_idle_authoring_cascades_and_audits(db, ws, state):
    store, project, account, _ = ws
    session = store.create(project.id, account)
    store.add_message(session.id, "person", "secret transcript", account_id=account)
    store.add_message(session.id, "assistant", "secret reply")
    with db.transaction() as conn:
        conn.execute(
            "UPDATE authoring_sessions SET state = %s, title = 'secret title', "
            'proposal = \'{"items":[{"body":"secret proposal"}]}\'::jsonb '
            "WHERE id = %s",
            (state, session.id),
        )

    store.delete(project.id, session.id, account)

    with pytest.raises(NotFound):
        store.get(session.id)
    with db.transaction() as conn:
        messages = conn.execute(
            "SELECT count(*) AS n FROM authoring_messages WHERE session_id = %s",
            (session.id,),
        ).fetchone()["n"]
    assert messages == 0
    action, detail = _audit(db, store.workspace_id)[-1]
    assert action == "authoring.deleted"
    assert detail == {
        "session_id": session.id,
        "project_id": project.id,
        "account_id": account,
    }
    assert not ({"title", "transcript", "proposal"} & set(detail))


def test_delete_authoring_serializes_with_work(db, ws):
    store, project, account, _ = ws

    work_wins = store.create(project.id, account)
    store.add_message(work_wins.id, "person", "start work")
    work_job = _job(ws, "work-wins")
    with ThreadPoolExecutor(1) as pool:
        with db.transaction() as work:
            store.record_turn(work_wins.id, work_job.id, 1, conn=work)
            deletion = pool.submit(store.delete, project.id, work_wins.id, account)
            time.sleep(0.3)
            assert not deletion.done()
        with pytest.raises(Conflict, match="finish or stop"):
            deletion.result(timeout=10)
    assert store.get(work_wins.id).state == "turn_queued"

    deletion_wins = store.create(project.id, account)
    store.add_message(deletion_wins.id, "person", "lose the race")
    losing_job = _job(ws, "deletion-wins")
    with ThreadPoolExecutor(1) as pool:
        with db.transaction() as deleting:
            store.delete(project.id, deletion_wins.id, account, conn=deleting)
            work = pool.submit(store.record_turn, deletion_wins.id, losing_job.id, 1)
            time.sleep(0.3)
            assert not work.done()
        with pytest.raises(NotFound):
            work.result(timeout=10)
    with pytest.raises(NotFound):
        store.get(deletion_wins.id)


def test_delete_filed_authoring_preserves_work_and_repeat_404(db, ws):
    store, project, account, _ = ws
    session = store.create(project.id, account)
    job = _job(ws, "filed-work")
    store.add_message(session.id, "person", "file it", job_id=job.id)
    with db.transaction() as conn:
        conn.execute(
            "UPDATE jobs SET state = 'succeeded', finished_at = CURRENT_TIMESTAMP "
            "WHERE id = %s",
            (job.id,),
        )
        conn.execute(
            "UPDATE authoring_sessions SET state = 'filed', turn_job_id = %s, "
            "proposal = '{\"items\":[]}'::jsonb WHERE id = %s",
            (job.id, session.id),
        )
        outbox.plan(
            conn,
            store.workspace_id,
            project.id,
            f"authoring:{session.id}",
            [outbox.Planned("authoring_merge", f"authoring:{session.id}:merge")],
            job_id=job.id,
        )
        conn.execute(
            "UPDATE plane_actions SET state = 'done' WHERE dedup_key = %s",
            (f"authoring:{session.id}:merge",),
        )
        conn.execute(
            "INSERT INTO audit_log (workspace_id, action, detail) "
            "VALUES (%s, 'authoring.worked', '{\"result\":\"kept\"}'::jsonb)",
            (store.workspace_id,),
        )
    before = _audit(db, store.workspace_id)

    store.delete(project.id, session.id, account)
    with pytest.raises(NotFound):
        store.delete(project.id, session.id, account)

    with db.transaction() as conn:
        kept_job = conn.execute(
            "SELECT state FROM jobs WHERE id = %s", (job.id,)
        ).fetchone()["state"]
        kept_action = conn.execute(
            "SELECT state FROM plane_actions WHERE dedup_key = %s",
            (f"authoring:{session.id}:merge",),
        ).fetchone()["state"]
        worked = conn.execute(
            "SELECT count(*) AS n FROM audit_log WHERE workspace_id = %s "
            "AND action = 'authoring.worked'",
            (store.workspace_id,),
        ).fetchone()["n"]
    assert kept_job == "succeeded"
    assert kept_action == "done"
    assert worked == 1
    assert _audit(db, store.workspace_id)[:-1] == before


# ── S1.5 ─────────────────────────────────────────────────────────────────────


def test_another_workspace_sees_nothing(db, ws):
    store, project, account, _ = ws
    session = store.create(project.id, account)
    job = _job(ws)
    store.add_message(session.id, "person", "secret plan")
    store.record_turn(session.id, job.id, 1)
    bob_ws, bob_project, _ = f.workspace_with_project(db, "bob", 2)
    bob = AuthoringStore(db, bob_ws)
    bob_runner = _runner(db, bob_ws)

    for call in (
        lambda: bob.get(session.id),
        lambda: bob.add_message(session.id, "person", "hi"),
        lambda: bob.record_result(session.id, provider_session="x"),
        lambda: bob.record_filing(session.id, {0: {"issue": "a/b#1"}}),
        lambda: bob.set_pin(session.id, None),
        lambda: bob.create(project.id, None),
    ):
        with pytest.raises(NotFound):
            call()
    with db.transaction() as conn, pytest.raises(NotFound):
        bob.transition(conn, session.id, ("turn_queued",), "open")
    assert bob.list(project.id) == []
    assert bob.by_job(job.id) is None
    # Alice cannot point her session at bob's runner, job or project.
    with pytest.raises(NotFound):
        store.set_pin(session.id, bob_runner)
    with pytest.raises(NotFound):
        store.create(bob_project.id, account)
    bob_account = _tenant_of(db, bob_ws)
    with pytest.raises(NotFound, match="account"):
        store.create(project.id, bob_account)
    with pytest.raises(NotFound, match="account"):
        store.add_message(session.id, "person", "hi", account_id=bob_account)
    assert store.get(session.id).messages[0].content == "secret plan"
    assert _audit(db, bob_ws) == []


def test_no_store_function_runs_without_a_workspace():
    with pytest.raises(NotFound):
        AuthoringStore(None, "")  # type: ignore[arg-type]
    public = [
        name
        for name, value in vars(authoring).items()
        if inspect.isfunction(value)
        and value.__module__ == authoring.__name__
        and not name.startswith("_")
    ]
    assert public == []  # every operation is a method of the bound store


# ── S1.6 ─────────────────────────────────────────────────────────────────────


@pytest.fixture
def scratch_url():
    name = f"atc_authoring_{uuid.uuid4().hex[:8]}"
    with psycopg.connect(TEST_DATABASE_URL, autocommit=True) as admin:
        admin.execute(f'CREATE DATABASE "{name}"')
    params = conninfo_to_dict(TEST_DATABASE_URL)
    params["dbname"] = name
    try:
        yield make_conninfo(**params)
    finally:
        with psycopg.connect(TEST_DATABASE_URL, autocommit=True) as admin:
            admin.execute(f'DROP DATABASE "{name}" WITH (FORCE)')


def _columns(url: str) -> list[tuple]:
    with psycopg.connect(url) as conn:
        return conn.execute(
            "SELECT table_name, column_name, data_type, is_nullable, "
            "column_default FROM information_schema.columns "
            "WHERE table_schema = 'public' ORDER BY 1, 2"
        ).fetchall()


def test_the_migration_is_additive_and_rerun_is_a_no_op(scratch_url):
    migrations = load_migrations()
    ours = next(m for m in migrations if m.name == "authoring_sessions")
    assert ours.version == 11
    previous = [m for m in migrations if m.version < ours.version]
    migrate(scratch_url, migrations=previous)
    before = _columns(scratch_url)

    assert migrate(scratch_url, migrations=[*previous, ours]) == [11]
    after = _columns(scratch_url)
    assert [c for c in after if not c[0].startswith("authoring_")] == before
    assert {c[0] for c in after} - {c[0] for c in before} == {
        "authoring_sessions",
        "authoring_messages",
    }
    assert migrate(scratch_url, migrations=[*previous, ours]) == []
    with psycopg.connect(scratch_url) as conn:
        indexes = {
            r[0]
            for r in conn.execute(
                "SELECT indexdef FROM pg_indexes WHERE tablename LIKE 'authoring_%'"
            ).fetchall()
        }
    assert any("(workspace_id, project_id, updated_at DESC)" in i for i in indexes)
    assert any("(workspace_id, turn_job_id)" in i for i in indexes)
    assert any("UNIQUE" in i and "(session_id, seq)" in i for i in indexes)
