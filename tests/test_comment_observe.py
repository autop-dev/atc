"""Verified lifecycle association for unified comments (spec 074 US11)."""

from __future__ import annotations

import dataclasses
import datetime as dt
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor

from psycopg.types.json import Jsonb

from atc.flows import comment_observe
from atc.store.comment_requests import CommentRequestStore
from tests import factories as f
from tests.conftest import requires_db

pytestmark = requires_db

SHA = "a" * 40
OTHER = "b" * 40


def _world(db):
    workspace_id, project, jobs = f.workspace_with_project(db, "observer", 91)
    return CommentRequestStore(db, workspace_id), project, jobs


def _request(
    store,
    project,
    *,
    action="review",
    source_id=700,
    source_surface="issue_comment",
    head=SHA,
):
    with store.db.transaction() as conn:
        return store.create(
            conn,
            project.id,
            project.repo_ids[0],
            {
                "source_surface": source_surface,
                "source_id": source_id,
                "source_author": "collaborator",
                "source_digest": "c" * 64,
                "source_updated_at": dt.datetime(2026, 11, 14, tzinfo=dt.UTC),
                "source_permalink": f"https://example.test/comments/{source_id}",
                "number": 7,
                "target_kind": "pr",
                "target_head": head,
                "template": action,
                "state": "running",
            },
            (
                {
                    "ordinal": 0,
                    "action": action,
                    "target_number": 7,
                    "target_head": head,
                },
            ),
        )


def _job(
    jobs, project, *, kind="pr_review", state="queued", packet=None, mutating=False
):
    job = jobs.create_job(
        dataclasses.replace(
            f.job(project.id, key=str(uuid.uuid4())),
            kind=kind,
            target="observer-org/app#7",
            repo_id=project.repo_ids[0],
            packet=packet or {"pr": {"number": 7, "head_sha": SHA}},
            mutating=mutating,
        )
    )
    if state != "queued":
        jobs.db.execute("UPDATE jobs SET state = %s WHERE id = %s", (state, job.id))
    return jobs.get_job(job.id)


def _post(
    db,
    store,
    project,
    job_id,
    *,
    head=SHA,
    detail=None,
    verdict="APPROVE",
    github_ids=(),
):
    with db.transaction() as conn:
        conn.execute(
            "INSERT INTO review_posts (workspace_id, job_id, kind, repo_id, "
            "pr_number, head_sha, attempt_id, epoch, state, verdict, detail, "
            "github_ids) VALUES (%s, %s, 'pr_review', %s, 7, %s, %s, 1, "
            "'posted', %s, %s, %s)",
            (
                store.workspace_id,
                job_id,
                project.repo_ids[0],
                head,
                str(uuid.uuid4()),
                verdict,
                Jsonb(detail or {}),
                Jsonb(list(github_ids)),
            ),
        )


def _attempt(db, store, job_id, outcome):
    with db.transaction() as conn:
        conn.execute(
            "INSERT INTO attempts (id, workspace_id, job_id, ordinal, runner_id, "
            "state, outcome) VALUES (%s, %s, %s, 1, 'runner', 'succeeded', %s)",
            (str(uuid.uuid4()), store.workspace_id, job_id, Jsonb(outcome)),
        )


def test_unified_lifecycle_reuse(db):
    """S11.1/FR-007/FR-011: racing observers link one current-head review."""
    store, project, jobs = _world(db)
    request = _request(store, project)
    existing = _job(jobs, project, state="succeeded")
    _post(db, store, project, existing.id)
    start = threading.Barrier(4)

    def race(_worker):
        start.wait()
        return comment_observe.observe(store, str(request["id"]), 0)

    with ThreadPoolExecutor(4) as pool:
        outcomes = list(pool.map(race, range(4)))

    assert {outcome.state for outcome in outcomes} == {"succeeded"}
    stored = store.get(str(request["id"]))
    assert str(stored["steps"][0]["job_id"]) == existing.id
    assert stored["steps"][0]["result_evidence"]["outcome"] == "clean"
    with db.transaction() as conn:
        count = conn.execute(
            "SELECT count(*) AS n FROM jobs WHERE workspace_id = %s AND target = %s",
            (store.workspace_id, "observer-org/app#7"),
        ).fetchone()["n"]
    assert count == 1

    with store.db.transaction() as conn:
        repair_request = store.create(
            conn,
            project.id,
            project.repo_ids[0],
            {
                "source_surface": "issue_comment",
                "source_id": 706,
                "source_author": "collaborator",
                "source_digest": "d" * 64,
                "source_updated_at": dt.datetime(2026, 11, 14, tzinfo=dt.UTC),
                "source_permalink": "https://example.test/comments/706",
                "number": 7,
                "target_kind": "pr",
                "target_head": SHA,
                "template": "review_fix_review",
                "state": "running",
            },
            (
                {
                    "ordinal": 0,
                    "action": "review",
                    "target_number": 7,
                    "target_head": SHA,
                },
                {
                    "ordinal": 1,
                    "action": "code",
                    "condition": "findings",
                    "target_number": 7,
                    "target_head": SHA,
                },
            ),
        )
    findings_review = _job(jobs, project, state="succeeded")
    with store.db.transaction() as conn:
        store.link_job(conn, str(repair_request["id"]), 0, 1, findings_review.id)
    _post(
        db,
        store,
        project,
        findings_review.id,
        verdict="REQUEST_CHANGES",
        github_ids=(9001,),
    )
    assert comment_observe.observe(store, str(repair_request["id"]), 0).state == (
        "succeeded"
    )
    repair = _job(
        jobs,
        project,
        kind="address_review",
        state="succeeded",
        packet={
            "head_sha": SHA,
            "source": "bot",
            "review_id": 9001,
        },
        mutating=True,
    )
    _attempt(
        db,
        store,
        repair.id,
        {
            "run": {"ok": True},
            "remote_head_before": SHA,
            "remote_head_after": OTHER,
            "final_sha": OTHER,
            "completion": {"pr": 7},
        },
    )
    reused = comment_observe.observe(store, str(repair_request["id"]), 1)
    assert reused.state == "succeeded" and reused.job_id == repair.id
    assert str(store.get(str(repair_request["id"]))["steps"][1]["job_id"]) == repair.id


def test_unified_verified_outcome(db):
    """S11.2/FR-010/FR-011: stale, partial and unproved work cannot succeed."""
    store, project, jobs = _world(db)

    stale = _request(store, project, source_id=701)
    stale_job = _job(jobs, project, state="succeeded")
    with db.transaction() as conn:
        store.link_job(conn, str(stale["id"]), 0, 1, stale_job.id)
    _post(db, store, project, stale_job.id, head=OTHER)
    assert comment_observe.observe(store, str(stale["id"]), 0).state == "failed"

    partial = _request(store, project, source_id=702)
    partial_job = _job(jobs, project, state="succeeded")
    with db.transaction() as conn:
        store.link_job(conn, str(partial["id"]), 0, 1, partial_job.id)
    _post(
        db,
        store,
        project,
        partial_job.id,
        detail={"review_coverage": {"partial": True}},
    )
    observed = comment_observe.observe(store, str(partial["id"]), 0)
    assert observed.state == "failed" and "coverage" in observed.reason

    unproved = _request(store, project, action="code", source_id=703)
    code = _job(
        jobs,
        project,
        kind="address_review",
        state="succeeded",
        packet={
            "head_sha": SHA,
            "comment_request_source": {"surface": "issue_comment", "id": 703},
        },
        mutating=True,
    )
    with db.transaction() as conn:
        store.link_job(conn, str(unproved["id"]), 0, 1, code.id)
    _attempt(db, store, code.id, {"run": {"ok": True}, "remote_head_before": SHA})
    observed = comment_observe.observe(store, str(unproved["id"]), 0)
    assert observed.state == "failed" and observed.evidence == {}

    for source_id, before, number in ((707, OTHER, 7), (708, SHA, 8)):
        mismatched = _request(store, project, action="code", source_id=source_id)
        repair = _job(
            jobs,
            project,
            kind="address_review",
            state="succeeded",
            packet={
                "head_sha": SHA,
                "comment_request_source": {
                    "surface": "issue_comment",
                    "id": source_id,
                },
            },
            mutating=True,
        )
        with db.transaction() as conn:
            store.link_job(conn, str(mismatched["id"]), 0, 1, repair.id)
        _attempt(
            db,
            store,
            repair.id,
            {
                "run": {"ok": True},
                "remote_head_before": before,
                "remote_head_after": "e" * 40,
                "final_sha": "e" * 40,
                "completion": {"pr": number},
            },
        )
        observed = comment_observe.observe(store, str(mismatched["id"]), 0)
        assert observed.state == "failed" and "target" in observed.reason


def test_unified_lifecycle_conflict(db):
    """S11.3/FR-005/FR-011: unrelated work is busy; matching holds block."""
    store, project, jobs = _world(db)
    request = _request(store, project, action="code", source_id=704)
    unrelated = _job(
        jobs,
        project,
        kind="address_review",
        packet={"head_sha": SHA, "instruction": "a different mutation"},
        mutating=True,
    )
    _job(
        jobs,
        project,
        kind="address_review",
        state="failed",
        packet={
            "head_sha": SHA,
            "comment_request_source": {"surface": "issue_comment", "id": 704},
        },
        mutating=True,
    )

    busy = comment_observe.observe(store, str(request["id"]), 0)
    assert busy.state == "busy" and busy.job_id is None
    assert store.get(str(request["id"]))["steps"][0]["job_id"] is None
    assert "comment_request_origin" not in unrelated.packet

    held = _job(
        jobs,
        project,
        kind="address_review",
        state="needs_human",
        packet={
            "head_sha": SHA,
            "comment_request_source": {"surface": "issue_comment", "id": 704},
        },
        mutating=True,
    )
    with db.transaction() as conn:
        conn.execute("UPDATE jobs SET note = 'on hold' WHERE id = %s", (held.id,))
        conn.execute(
            "UPDATE jobs SET state = 'cancelled' WHERE id = %s", (unrelated.id,)
        )
    blocked = comment_observe.observe(store, str(request["id"]), 0)
    assert blocked.state == "blocked" and blocked.job_id == held.id
    stored = store.get(str(request["id"]))
    assert stored["steps"][0]["state"] == "blocked"
    assert "comment_request_origin" not in jobs.get_job(held.id).packet

    crowded = _request(store, project, action="code", source_id=709)
    old_active = _job(
        jobs,
        project,
        kind="address_review",
        packet={"head_sha": SHA, "instruction": "older different mutation"},
        mutating=True,
    )
    for index in range(32):
        _job(
            jobs,
            project,
            kind="address_review",
            state="failed",
            packet={"head_sha": SHA, "instruction": f"terminal {index}"},
            mutating=True,
        )
    crowded_result = comment_observe.observe(store, str(crowded["id"]), 0)
    assert crowded_result.state == "busy"
    assert crowded_result.reason == "different lifecycle instruction is active"
    assert old_active.state == "queued"


def test_legacy_comment_id_requires_matching_surface(db):
    """FR-011: equal IDs on different GitHub surfaces are not reusable work."""
    store, project, jobs = _world(db)
    request = _request(store, project, action="code", source_id=710)
    collision = _job(
        jobs,
        project,
        kind="address_review",
        state="succeeded",
        packet={
            "head_sha": SHA,
            "comment_id": 710,
            "comment_kind": "review",
        },
        mutating=True,
    )
    _attempt(
        db,
        store,
        collision.id,
        {
            "run": {"ok": True},
            "remote_head_before": SHA,
            "remote_head_after": OTHER,
            "final_sha": OTHER,
            "completion": {"pr": 7},
        },
    )

    observed = comment_observe.observe(store, str(request["id"]), 0)

    assert observed.state == "pending"
    assert observed.job_id is None
    assert store.get(str(request["id"]))["steps"][0]["job_id"] is None


def test_matching_terminal_work_is_not_hidden_by_history_window(db):
    """FR-011: unrelated target history cannot hide a completion or hold."""
    store, project, jobs = _world(db)
    completed_request = _request(store, project, action="code", source_id=711)
    completed = _job(
        jobs,
        project,
        kind="address_review",
        state="succeeded",
        packet={
            "head_sha": SHA,
            "comment_request_source": {"surface": "issue_comment", "id": 711},
        },
        mutating=True,
    )
    _attempt(
        db,
        store,
        completed.id,
        {
            "run": {"ok": True},
            "remote_head_before": SHA,
            "remote_head_after": OTHER,
            "final_sha": OTHER,
            "completion": {"pr": 7},
        },
    )
    held_request = _request(store, project, action="code", source_id=712)
    held = _job(
        jobs,
        project,
        kind="address_review",
        state="needs_human",
        packet={
            "head_sha": SHA,
            "comment_request_source": {"surface": "issue_comment", "id": 712},
        },
        mutating=True,
    )
    for index in range(32):
        _job(
            jobs,
            project,
            kind="address_review",
            state="failed",
            packet={"head_sha": SHA, "instruction": f"unrelated {index}"},
            mutating=True,
        )

    completed_result = comment_observe.observe(store, str(completed_request["id"]), 0)
    held_result = comment_observe.observe(store, str(held_request["id"]), 0)

    assert completed_result.state == "succeeded"
    assert completed_result.job_id == completed.id
    assert held_result.state == "blocked"
    assert held_result.job_id == held.id
