"""Unified issue coding adapter acceptance (spec 074 US7)."""

from __future__ import annotations

import concurrent.futures

import pytest

from atc.db import Conflict, Rejected
from atc.flows import comment_guard, comment_intake, comment_issue, issue_mention
from atc.flows.outcomes import MAX_ISSUE_COMMENT_ATTEMPTS
from atc.store.comment_requests import CommentRequestStore
from atc.store.workspace import WorkspaceStore
from tests.conftest import requires_db
from tests.world import APP, SHA, World, run

pytestmark = requires_db

STAMP = "2026-11-13T12:00:00Z"


@pytest.fixture
def unified(api):
    world = World(api)
    project = WorkspaceStore(api.db, world.workspace_id).project(world.project)
    api.fake.permissions[(APP["full_name"], "bob")] = "write"
    return world, project


def _request(
    api,
    world,
    project,
    *,
    number=7,
    source_id=501,
    body="@autop Implement the export endpoint",
    labels=(),
    template="code",
):
    issue = {
        "number": number,
        "state": "open",
        "title": "Export data",
        "body": "Add an export endpoint.",
        "labels": [{"name": label} for label in labels],
    }
    comment = {
        "id": source_id,
        "body": body,
        "html_url": f"https://github.test/acme/app/issues/{number}#issuecomment-{source_id}",
        "created_at": STAMP,
        "updated_at": STAMP,
        "user": {"login": "bob", "type": "User"},
    }
    invocation = comment_intake.normalize(
        "issue_comment", "created", {"issue": issue, "comment": comment}
    )
    assert invocation is not None
    api.fake.issues[(APP["full_name"], number)] = issue
    api.fake.issue_comment_by_id[(APP["full_name"], source_id)] = {
        **comment,
        "issue_url": f"https://api.github.test/repos/acme/app/issues/{number}",
    }
    validation = comment_guard.validate(
        api.app.state.services,
        project,
        APP["id"],
        invocation.source_identity,
        # A sequence authorizes each stage at its own boundary.
        template="code",
    )
    bound = comment_intake.attach_validation(invocation, validation)
    source = invocation.source_identity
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
                "template": template,
                "state": "ready",
            },
            steps=({"ordinal": 0, "action": "code", "target_number": number},),
        )
    return store, request, bound


def _dispatch(api, project, request, bound):
    return comment_issue.dispatch(
        api.app.state.services,
        project,
        APP["id"],
        str(request["id"]),
        0,
        int(request["revision"]),
        bound,
    )


def test_unified_issue_code(unified, api):
    """S7.1/FR-003/FR-006/FR-012: code reuses publication-gated work."""
    world, project = unified
    store, request, bound = _request(api, world, project)

    created = _dispatch(api, project, request, bound)

    assert created.kind == "issue_mention" and created.state == "queued"
    assert created.packet["instruction"] == "Implement the export endpoint"
    assert created.packet["mention_author"] == "bob"
    assert created.packet["branch"] == "feat/issue-7"
    assert created.packet["reply_only"] is False
    linked = store.get(str(request["id"]))
    assert linked["revision"] == 2
    assert str(linked["steps"][0]["job_id"]) == created.id

    api.fake.add_pull(
        APP["full_name"], 12, sha=SHA, ref="feat/issue-7", draft=True, labels=()
    )
    claimed = world.runner.claim().json()["job"]
    assert claimed["job_id"] == created.id
    world.report(
        claimed,
        {
            "run": run(True, pushed=True, pr="12"),
            "completion": {"replied": False, "pr": 12, "advanced": False},
            "pushed_sha": SHA,
        },
    )
    world.run_actions()
    pull = api.fake.pulls[(APP["full_name"], 12)]
    assert pull["draft"] is False
    assert {label["name"] for label in pull["labels"]} == {"autop"}


def test_unified_issue_constraints(unified, api):
    """S7.2/FR-007: holds, closure, cap and reply-only epics stay closed."""
    world, project = unified

    _store, held, held_source = _request(
        api, world, project, number=8, source_id=508, labels=("needs-human",)
    )
    assert held_source.validation.reason == "policy_hold"
    with pytest.raises(Rejected, match="not authorized"):
        _dispatch(api, project, held, held_source)

    _store, closed, closed_source = _request(
        api, world, project, number=9, source_id=509
    )
    api.fake.issues[(APP["full_name"], 9)]["state"] = "closed"
    with pytest.raises(Rejected, match="not open"):
        _dispatch(api, project, closed, closed_source)

    _store, capped, capped_source = _request(
        api, world, project, number=10, source_id=510
    )
    with api.db.transaction() as conn:
        conn.execute(
            "INSERT INTO retry_state (workspace_id, scope, state_key, attempts) "
            "VALUES (%s, %s, %s, %s)",
            (
                world.workspace_id,
                world.project,
                "issuecomment:acme/app#10",
                MAX_ISSUE_COMMENT_ATTEMPTS,
            ),
        )
    with pytest.raises(Rejected, match="max issue-comment rounds"):
        _dispatch(api, project, capped, capped_source)

    _store, epic, epic_source = _request(
        api,
        world,
        project,
        number=11,
        source_id=511,
        labels=("epic",),
        template="code_review",
    )
    with pytest.raises(Rejected, match="reply-only epic"):
        _dispatch(api, project, epic, epic_source)

    with api.db.transaction() as conn:
        rows = conn.execute(
            "SELECT target FROM jobs WHERE kind = 'issue_mention' ORDER BY target"
        ).fetchall()
    assert rows == []


def test_unified_issue_dedup(unified, api):
    """S7.3/FR-007: a racing source links once; legacy commands still parse."""
    world, project = unified
    store, request, bound = _request(api, world, project)

    def dispatch(_worker):
        try:
            return _dispatch(api, project, request, bound).id
        except Conflict:
            return None

    with concurrent.futures.ThreadPoolExecutor(2) as pool:
        outcomes = list(pool.map(dispatch, range(2)))
    assert sum(outcome is not None for outcome in outcomes) == 1
    linked = store.get(str(request["id"]))
    assert str(linked["steps"][0]["job_id"]) in outcomes
    with api.db.transaction() as conn:
        count = conn.execute(
            "SELECT count(*) AS n FROM jobs WHERE kind = 'issue_mention'"
        ).fetchone()["n"]
    assert count == 1

    legacy = "@autop-coder keep the old route"
    api.fake.issue_comment_by_id[(APP["full_name"], 700)] = {
        "id": 700,
        "body": legacy,
        "user": {"login": "bob", "type": "User"},
        "issue_url": "https://api.github.test/repos/acme/app/issues/7",
    }
    assert issue_mention.coder_pattern("autop-coder[bot]").search(legacy)
    old = issue_mention.build_job(api.app.state.services, project, APP["id"], 7, 700)
    assert old.packet["instruction"] == legacy
