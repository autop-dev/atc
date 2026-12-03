"""Unified-comment durable request ledger (spec 074 US1, S1.1 to S1.3)."""

from __future__ import annotations

import datetime as dt
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor

import pytest

from atc.db import Conflict, NotFound
from atc.store import actions as outbox
from atc.store.actions import Planned
from atc.store.comment_requests import CommentRequestStore
from tests import factories as f
from tests.conftest import requires_db

pytestmark = requires_db


def _world(db, login="alice", org=71):
    workspace_id, project, jobs = f.workspace_with_project(db, login, org)
    return CommentRequestStore(db, workspace_id), project, jobs


def _create(store, project, source_id=1001, *, source_overrides=None, steps=None):
    source = {
        "source_surface": "issue_comment",
        "source_id": source_id,
        "source_author": "collaborator",
        "source_digest": "a" * 64,
        "source_updated_at": dt.datetime(2026, 11, 13, tzinfo=dt.UTC),
        "source_permalink": f"https://example.test/issues/7#issuecomment-{source_id}",
        "number": 7,
        "target_kind": "issue",
    }
    source.update(source_overrides or {})
    if steps is None:
        steps = (
            {"ordinal": 0, "action": "code", "target_number": 7},
            {"ordinal": 1, "action": "review", "condition": "code_succeeded"},
        )
    with store.db.transaction() as conn:
        return store.create(
            conn,
            project.id,
            project.repo_ids[0],
            source,
            steps=steps,
        )


def _audits(db, workspace_id):
    with db.transaction() as conn:
        return conn.execute(
            "SELECT action, detail FROM audit_log WHERE workspace_id = %s "
            "AND action LIKE 'comment_request.%%' ORDER BY id",
            (workspace_id,),
        ).fetchall()


def test_request_identity_restart(db):
    store, project, _ = _world(db)
    workers = 8
    start = threading.Barrier(workers)

    def deliver(_):
        start.wait()
        return str(_create(store, project)["id"])

    with ThreadPoolExecutor(workers) as pool:
        request_ids = list(pool.map(deliver, range(workers)))

    assert len(set(request_ids)) == 1
    restarted = CommentRequestStore(db, store.workspace_id)
    request = restarted.get(request_ids[0])
    assert request["revision"] == 1 and request["state"] == "received"
    assert [(step["ordinal"], step["action"]) for step in request["steps"]] == [
        (0, "code"),
        (1, "review"),
    ]
    assert [row["action"] for row in _audits(db, store.workspace_id)] == [
        "comment_request.created"
    ]


def test_request_workspace_links(db):
    alice, project, alice_jobs = _world(db)
    request = _create(alice, project)
    bob, bob_project, bob_jobs = _world(db, "bob", 72)
    foreign_job = bob_jobs.create_job(f.job(bob_project.id, key="foreign"))

    with pytest.raises(NotFound, match="comment request does not exist"):
        bob.get(str(request["id"]))
    with (
        pytest.raises(NotFound, match="comment request does not exist"),
        db.transaction() as conn,
    ):
        bob.link_job(conn, request["id"], 0, 1, foreign_job.id)
    with pytest.raises(NotFound, match="job does not exist"), db.transaction() as conn:
        alice.link_job(conn, request["id"], 0, 1, foreign_job.id)

    unchanged = alice.get(str(request["id"]))
    assert unchanged["revision"] == 1
    assert unchanged["steps"][0]["job_id"] is None
    assert unchanged["steps"][0]["evidence_ref"] is None
    assert [row["action"] for row in _audits(db, alice.workspace_id)] == [
        "comment_request.created"
    ]
    own_job = alice_jobs.create_job(
        f.job(project.id, key="own", repo_id=project.repo_ids[0])
    )
    with db.transaction() as conn:
        linked = alice.link_job(conn, request["id"], 0, 1, own_job.id)
    assert linked["revision"] == 2
    assert str(linked["steps"][0]["job_id"]) == own_job.id


def test_request_source_cannot_override_checked_repository(db):
    store, project, _ = _world(db)
    _, foreign_project, _ = _world(db, "bob", 72)

    request = _create(
        store,
        project,
        source_overrides={"repo_id": foreign_project.repo_ids[0]},
        steps=(),
    )

    assert request["repo_id"] == project.repo_ids[0]
    assert str(store.get(str(request["id"]))["project_id"]) == project.id


def test_request_source_cannot_override_workspace_project_or_id(db):
    store, project, _ = _world(db)
    foreign, foreign_project, _ = _world(db, "bob", 72)
    forged_id = str(uuid.uuid4())

    request = _create(
        store,
        project,
        source_overrides={
            "id": forged_id,
            "workspace_id": foreign.workspace_id,
            "project_id": foreign_project.id,
            "repo_id": foreign_project.repo_ids[0],
        },
        steps=(),
    )

    assert str(request["id"]) != forged_id
    assert str(request["workspace_id"]) == store.workspace_id
    assert str(request["project_id"]) == project.id
    assert request["repo_id"] == project.repo_ids[0]
    with pytest.raises(NotFound, match="comment request does not exist"):
        foreign.get(str(request["id"]))


def test_request_transition_race(db):
    store, project, _ = _world(db)
    request = _create(store, project)
    start = threading.Barrier(2)

    def advance(worker):
        start.wait()
        try:
            with db.transaction() as conn:
                changed = store.transition(
                    conn,
                    str(request["id"]),
                    1,
                    ({"received"}, "running"),
                    (0, {"pending"}, "running"),
                )
                outbox.plan(
                    conn,
                    store.workspace_id,
                    project.id,
                    f"comment:{request['id']}:worker:{worker}",
                    [
                        Planned(
                            "comment_once", f"request:{request['id']}:worker:{worker}"
                        )
                    ],
                )
            return changed["revision"]
        except Conflict:
            return None

    with ThreadPoolExecutor(2) as pool:
        outcomes = list(pool.map(advance, range(2)))
    assert sorted(outcomes, key=lambda value: value is None) == [2, None]

    changed = store.get(str(request["id"]))
    assert (changed["revision"], changed["state"], changed["steps"][0]["state"]) == (
        2,
        "running",
        "running",
    )
    audits = _audits(db, store.workspace_id)
    assert [row["action"] for row in audits].count("comment_request.transition") == 1
    with db.transaction() as conn:
        actions = conn.execute(
            "SELECT group_key, state FROM plane_actions WHERE workspace_id = %s",
            (store.workspace_id,),
        ).fetchall()
    assert len(actions) == 1 and actions[0]["state"] == "pending"
