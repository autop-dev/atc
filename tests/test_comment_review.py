"""Unified draft/ready review adapter acceptance (spec 074 US9)."""

from __future__ import annotations

import concurrent.futures

import pytest

from atc.db import Rejected
from atc.flows import comment_guard, comment_intake, comment_review, gates
from atc.flows.outcomes import MAX_PRE_REVIEW_ATTEMPTS
from atc.store import counters
from atc.store.comment_requests import CommentRequestStore
from atc.store.workspace import WorkspaceStore
from tests.conftest import requires_db
from tests.world import APP, REVIEW_ON, SHA, World

pytestmark = requires_db

STAMP = "2026-11-13T12:00:00Z"


@pytest.fixture
def unified(api):
    world = World(
        api,
        {
            "agents": {
                "flows": {
                    **REVIEW_ON["agents"]["flows"],
                    "pre_review": {"runtime": "codex"},
                }
            }
        },
    )
    project = WorkspaceStore(api.db, world.workspace_id).project(world.project)
    api.fake.permissions[(APP["full_name"], "bob")] = "write"
    return world, project


def _invocation(api, *, number: int, source_id: int, pr: bool):
    body = "@autop review"
    comment = {
        "id": source_id,
        "body": body,
        "html_url": f"https://github.test/acme/app/issues/{number}#issuecomment-{source_id}",
        "created_at": STAMP,
        "updated_at": STAMP,
        "user": {"login": "bob", "type": "User"},
    }
    target = {"number": number, "state": "open", "labels": []}
    if pr:
        target["pull_request"] = {}
    invocation = comment_intake.normalize(
        "issue_comment", "created", {"issue": target, "comment": comment}
    )
    assert invocation is not None
    api.fake.issue_comment_by_id[(APP["full_name"], source_id)] = {
        **comment,
        "issue_url": f"https://api.github.test/repos/acme/app/issues/{number}",
    }
    return invocation


def _validated(api, project, *, number: int, source_id: int, pr: bool):
    invocation = _invocation(api, number=number, source_id=source_id, pr=pr)
    validation = comment_guard.validate(
        api.app.state.services,
        project,
        APP["id"],
        invocation.source_identity,
        template="review",
    )
    return comment_intake.attach_validation(invocation, validation)


def _request(api, world, project, *, number: int, source_id: int):
    validated = _validated(api, project, number=number, source_id=source_id, pr=True)
    source, validation = validated.invocation.source_identity, validated.validation
    store = CommentRequestStore(api.db, world.workspace_id)
    with api.db.transaction() as conn:
        request = store.create(
            conn,
            project.id,
            APP["id"],
            {
                "source_surface": source.surface,
                "source_id": source.id,
                "source_author": source.author,
                "source_digest": source.digest,
                "source_updated_at": source.updated_at,
                "source_permalink": source.permalink,
                "number": source.number,
                "target_kind": source.target_kind,
                "target_head": validation.target_head,
                "template": "review",
                "state": "ready",
            },
            steps=(
                {
                    "ordinal": 0,
                    "action": "review",
                    "target_number": validation.review_target or number,
                    "target_head": validation.target_head,
                },
            ),
        )
    return store, request, validated


def _dispatch(api, project, request, validated):
    return comment_review.dispatch(
        api.app.state.services,
        project,
        APP["id"],
        str(request["id"]),
        0,
        int(request["revision"]),
        validated,
    )


def test_unified_review_draft_ready(unified, api):
    """S9.1/FR-002/FR-003/FR-012: direct review selects and reuses flows."""
    world, project = unified
    api.fake.add_pull(APP["full_name"], 12, sha=SHA, draft=True)
    api.fake.add_pull(APP["full_name"], 13, sha=SHA, ref="feat/issue-13")
    draft = _request(api, world, project, number=12, source_id=512)
    ready_a = _request(api, world, project, number=13, source_id=513)
    ready_b = _request(api, world, project, number=13, source_id=514)

    draft_job = _dispatch(api, project, draft[1], draft[2])
    with concurrent.futures.ThreadPoolExecutor(2) as pool:
        ready_jobs = list(
            pool.map(
                lambda item: _dispatch(api, project, item[1], item[2]),
                (ready_a, ready_b),
            )
        )

    assert draft_job.kind == "pre_review"
    assert draft_job.packet["pr"]["head_sha"] == SHA
    assert {job.kind for job in ready_jobs} == {"pr_review"}
    assert len({job.id for job in ready_jobs}) == 1
    for store, request, _validated_source in (draft, ready_a, ready_b):
        assert store.get(str(request["id"]))["steps"][0]["job_id"] is not None
    with api.db.transaction() as conn:
        counts = conn.execute(
            "SELECT kind, count(*) AS n FROM jobs GROUP BY kind ORDER BY kind"
        ).fetchall()
    assert counts == [
        {"kind": "pre_review", "n": 1},
        {"kind": "pr_review", "n": 1},
    ]


def test_unified_review_no_force(unified, api):
    """S9.2/FR-007: holds and terminal caps survive without force resets."""
    world, project = unified
    held_pull = api.fake.add_pull(
        APP["full_name"], 20, sha=SHA, labels=("autop", "needs-human")
    )
    held = _request(api, world, project, number=20, source_id=520)

    api.fake.add_pull(APP["full_name"], 21, sha=SHA)
    terminal = _request(api, world, project, number=21, source_id=521)
    terminal_key = "prreview-terminal:acme/app#21"
    with api.db.transaction() as conn:
        counters.set_evidence(
            conn, world.workspace_id, world.project, terminal_key, {"head": SHA}
        )

    api.fake.add_pull(APP["full_name"], 22, sha=SHA, draft=True)
    capped = _request(api, world, project, number=22, source_id=522)
    cap_key = gates.pre_review_state_key(APP["full_name"], 22)
    with api.db.transaction() as conn:
        counters.set_evidence(
            conn, world.workspace_id, world.project, cap_key, {"head": SHA}
        )
        conn.execute(
            "UPDATE retry_state SET attempts = %s WHERE workspace_id = %s "
            "AND scope = %s AND state_key = %s",
            (MAX_PRE_REVIEW_ATTEMPTS, world.workspace_id, world.project, cap_key),
        )

    with pytest.raises(Rejected, match=r"not authorized|on hold"):
        _dispatch(api, project, held[1], held[2])
    with pytest.raises(Rejected, match="needs-human on unchanged head"):
        _dispatch(api, project, terminal[1], terminal[2])
    with pytest.raises(Rejected, match="attempts exhausted"):
        _dispatch(api, project, capped[1], capped[2])

    assert {label["name"] for label in held_pull["labels"]} == {
        "autop",
        "needs-human",
    }
    with api.db.transaction() as conn:
        assert counters.evidence(
            conn, world.workspace_id, world.project, terminal_key
        ) == {"head": SHA}
        assert counters.get(conn, world.workspace_id, world.project, cap_key) == 2
        assert counters.evidence(conn, world.workspace_id, world.project, cap_key) == {
            "head": SHA
        }
        assert conn.execute("SELECT count(*) AS n FROM jobs").fetchone()["n"] == 0
        assert (
            conn.execute("SELECT count(*) AS n FROM plane_actions").fetchone()["n"] == 0
        )


def test_pre_review_request_uses_configured_attempts(api):
    world = World(
        api,
        {
            "agents": {
                "flows": {
                    **REVIEW_ON["agents"]["flows"],
                    "pre_review": {"runtime": "codex"},
                }
            },
            "limits": {"pre_review_attempts": 4},
        },
    )
    project = WorkspaceStore(api.db, world.workspace_id).project(world.project)
    api.fake.permissions[(APP["full_name"], "bob")] = "write"
    for number in (23, 24):
        api.fake.add_pull(APP["full_name"], number, sha=SHA, draft=True)
    accepted = _request(api, world, project, number=23, source_id=523)
    refused = _request(api, world, project, number=24, source_id=524)
    with api.db.transaction() as conn:
        for number, attempts in ((23, 3), (24, 4)):
            key = gates.pre_review_state_key(APP["full_name"], number)
            for _ in range(attempts):
                counters.bump(conn, world.workspace_id, world.project, key)
            counters.set_evidence(
                conn, world.workspace_id, world.project, key, {"head": SHA}
            )

    assert _dispatch(api, project, accepted[1], accepted[2]).kind == "pre_review"
    with pytest.raises(
        Rejected, match="pre-review attempts exhausted on unchanged head"
    ):
        _dispatch(api, project, refused[1], refused[2])


@pytest.mark.parametrize("change", ["access", "edit", "delete"])
def test_unified_review_revalidates_authority_and_source(unified, api, change):
    """FR-005: dispatch refuses revoked access and stale source comments."""
    world, project = unified
    api.fake.add_pull(APP["full_name"], 23, sha=SHA)
    store, request, validated = _request(api, world, project, number=23, source_id=523)
    source_key = (APP["full_name"], 523)
    if change == "access":
        api.fake.permissions[(APP["full_name"], "bob")] = "none"
    elif change == "edit":
        api.fake.issue_comment_by_id[source_key]["body"] = "@autop review edited"
    else:
        del api.fake.issue_comment_by_id[source_key]

    with pytest.raises(Rejected, match="not authorized"):
        _dispatch(api, project, request, validated)

    assert store.get(str(request["id"]))["steps"][0]["job_id"] is None
    with api.db.transaction() as conn:
        assert conn.execute("SELECT count(*) AS n FROM jobs").fetchone()["n"] == 0
        assert (
            conn.execute("SELECT count(*) AS n FROM plane_actions").fetchone()["n"] == 0
        )


def test_unified_review_target_ambiguity(unified, api):
    """S9.3/FR-004: zero/multiple native links ask; one is selected exactly."""
    _world, project = unified
    api.fake.issues[(APP["full_name"], 7)] = {
        "number": 7,
        "state": "open",
        "body": "",
        "labels": [],
    }
    zero = _validated(api, project, number=7, source_id=507, pr=False)
    assert (
        comment_review.resolve_target(
            api.app.state.services, project, APP["id"], zero
        ).question
        == comment_review.TARGET_QUESTION
    )

    for number in (12, 13):
        pull = api.fake.add_pull(APP["full_name"], number, sha=SHA)
        pull["closes"] = [7]
    multiple = _validated(api, project, number=7, source_id=508, pr=False)
    assert (
        comment_review.resolve_target(
            api.app.state.services, project, APP["id"], multiple
        ).question
        == comment_review.TARGET_QUESTION
    )

    api.fake.issues[(APP["full_name"], 8)] = {
        "number": 8,
        "state": "open",
        "body": "",
        "labels": [],
    }
    linked = api.fake.add_pull(APP["full_name"], 18, sha=SHA)
    linked["closes"] = [8]
    one = _validated(api, project, number=8, source_id=509, pr=False)
    selected = comment_review.resolve_target(
        api.app.state.services, project, APP["id"], one
    )
    assert (selected.number, selected.head, selected.question) == (18, SHA, None)
    with api.db.transaction() as conn:
        assert conn.execute("SELECT count(*) AS n FROM jobs").fetchone()["n"] == 0
        assert (
            conn.execute("SELECT count(*) AS n FROM plane_actions").fetchone()["n"] == 0
        )
