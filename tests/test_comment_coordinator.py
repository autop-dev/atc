"""Bounded unified-comment sequence coordination acceptance (spec 074 US10)."""

from __future__ import annotations

import concurrent.futures
import uuid

import pytest
from psycopg.types.json import Jsonb

from atc.db import Conflict, Rejected
from atc.flows import (
    comment_commands,
    comment_coordinator,
    comment_guard,
    comment_intake,
    comment_observe,
)
from atc.store.comment_requests import CommentRequestStore
from atc.store.workspace import WorkspaceStore
from tests.conftest import requires_db
from tests.world import APP, REVIEW_ON, SHA, World

pytestmark = requires_db

STAMP = "2026-11-13T12:00:00Z"
SHA2 = "b" * 40


@pytest.fixture
def unified(api):
    world = World(api, REVIEW_ON)
    project = WorkspaceStore(api.db, world.workspace_id).project(world.project)
    api.fake.permissions[(APP["full_name"], "bob")] = "write"
    return world, project


def _source(api, number: int, source_id: int, instruction: str, *, pr: bool):
    body = f"@autop {instruction}"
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
    else:
        api.fake.issues[(APP["full_name"], number)] = target
    invocation = comment_intake.normalize(
        "issue_comment", "created", {"issue": target, "comment": comment}
    )
    assert invocation is not None
    api.fake.issue_comment_by_id[(APP["full_name"], source_id)] = {
        **comment,
        "issue_url": f"https://api.github.test/repos/acme/app/issues/{number}",
    }
    return invocation


def _validated(api, project, invocation, action: str, *, number=None, head=None):
    validation = comment_guard.validate(
        api.app.state.services,
        project,
        APP["id"],
        invocation.source_identity,
        template=action,
        expected_review_target=number if action == "review" else None,
        expected_head=head,
    )
    assert validation.reason is None
    return comment_intake.attach_validation(invocation, validation)


def _request(api, world, project, invocation, template: str, validated):
    source = invocation.source_identity
    target_number = validated.validation.review_target or source.number
    head = validated.validation.target_head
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
                "target_head": head,
                "template": template,
                "state": "ready",
            },
            comment_coordinator.stage_specs(
                template, source.target_kind, target_number, head
            ),
        )
    return store, request


def _complete(api, store, request_id: str, ordinal: int, evidence: dict):
    current = store.get(request_id)
    with api.db.transaction() as conn:
        conn.execute(
            "UPDATE comment_request_steps SET state = 'succeeded', result_evidence = %s "
            "WHERE workspace_id = %s AND request_id = %s AND ordinal = %s",
            (Jsonb(evidence), store.workspace_id, request_id, ordinal),
        )
    return current["revision"]


def test_unified_code_then_review(unified, api):
    """S10.1/FR-006/FR-011/FR-012: publication hands its exact head to review."""
    world, project = unified
    invocation = _source(api, 7, 507, "code then review", pr=False)
    code = _validated(api, project, invocation, "code")
    store, request = _request(api, world, project, invocation, "code_review", code)

    first = comment_coordinator.advance(
        api.app.state.services,
        project,
        APP["id"],
        str(request["id"]),
        request["revision"],
        code,
    )
    assert first.ordinal == 0 and first.job.kind == "issue_mention"

    pull = api.fake.add_pull(
        APP["full_name"], 12, sha=SHA, ref="feat/issue-7", draft=False
    )
    pull["closes"] = [7]
    revision = _complete(
        api,
        store,
        str(request["id"]),
        0,
        {"verified": True, "outcome": "published", "number": 12, "head": SHA},
    )
    review = _validated(api, project, invocation, "review", number=12, head=SHA)

    def race(_worker):
        try:
            return comment_coordinator.advance(
                api.app.state.services,
                project,
                APP["id"],
                str(request["id"]),
                revision,
                review,
            )
        except Conflict:
            return None

    with concurrent.futures.ThreadPoolExecutor(2) as pool:
        outcomes = list(pool.map(race, range(2)))
    dispatched = [outcome for outcome in outcomes if outcome is not None]
    assert len(dispatched) == 1
    assert dispatched[0].ordinal == 1 and dispatched[0].job.kind == "pr_review"
    assert dispatched[0].job.packet["pr"] == {
        "number": 12,
        "head_sha": SHA,
        "branch": "feat/issue-7",
        "base": "main",
    }
    linked = store.get(str(request["id"]))
    assert linked["steps"][1]["target_head"] == SHA
    assert str(linked["steps"][1]["job_id"]) == dispatched[0].job.id


def test_unified_review_repair_review(unified, api):
    """S10.2/FR-011: clean skips repair; findings use one verified new head."""
    world, project = unified
    pull = api.fake.add_pull(APP["full_name"], 20, sha=SHA, ref="feat/issue-20")
    invocation = _source(api, 20, 520, "review then fix", pr=True)
    review = _validated(api, project, invocation, "review", number=20, head=SHA)
    store, request = _request(
        api, world, project, invocation, "review_fix_review", review
    )

    first = comment_coordinator.advance(
        api.app.state.services,
        project,
        APP["id"],
        str(request["id"]),
        request["revision"],
        review,
    )
    assert first.job.kind == "pr_review"
    revision = _complete(
        api,
        store,
        str(request["id"]),
        0,
        {"verified": True, "outcome": "findings"},
    )
    repair = _validated(api, project, invocation, "code", head=SHA)
    second = comment_coordinator.advance(
        api.app.state.services,
        project,
        APP["id"],
        str(request["id"]),
        revision,
        repair,
    )
    assert second.ordinal == 1 and second.job.kind == "address_review"

    revision = _complete(
        api,
        store,
        str(request["id"]),
        1,
        {"verified": True, "outcome": "published", "number": 20, "head": SHA2},
    )
    pull["head"]["sha"] = SHA2
    final_review = _validated(api, project, invocation, "review", number=20, head=SHA2)
    third = comment_coordinator.advance(
        api.app.state.services,
        project,
        APP["id"],
        str(request["id"]),
        revision,
        final_review,
    )
    assert third.ordinal == 2 and third.job.kind == "pr_review"
    assert third.job.packet["pr"]["head_sha"] == SHA2

    clean = comment_coordinator.reduce(
        "review_fix_review",
        (
            {
                "ordinal": 0,
                "action": "review",
                "condition": None,
                "state": "succeeded",
                "result_evidence": {"verified": True, "outcome": "clean"},
            },
            {
                "ordinal": 1,
                "action": "code",
                "condition": "findings",
                "state": "pending",
            },
            {
                "ordinal": 2,
                "action": "review",
                "condition": "repair_published",
                "state": "pending",
            },
        ),
    )
    assert clean.state == "succeeded"
    assert [change[1] for change in clean.changes] == ["skipped", "skipped"]


def test_unified_held_review_starts_no_conditional_repair(unified, api):
    """SC-003: a held first review blocks every later automatic stage."""
    world, project = unified
    api.fake.add_pull(APP["full_name"], 20, sha=SHA, ref="feat/issue-20")
    invocation = _source(api, 20, 521, "review then fix", pr=True)
    review = _validated(api, project, invocation, "review", number=20, head=SHA)
    store, request = _request(
        api, world, project, invocation, "review_fix_review", review
    )

    first = comment_coordinator.advance(
        api.app.state.services,
        project,
        APP["id"],
        str(request["id"]),
        request["revision"],
        review,
    )
    assert first.job is not None and first.job.kind == "pr_review"
    with api.db.transaction() as conn:
        conn.execute(
            "UPDATE jobs SET state = 'succeeded' WHERE id = %s", (first.job.id,)
        )
        conn.execute(
            "INSERT INTO review_posts (workspace_id, job_id, kind, repo_id, "
            "pr_number, head_sha, attempt_id, epoch, state, verdict, detail, "
            "github_ids) VALUES (%s, %s, 'pr_review', %s, 20, %s, %s, 1, "
            "'posted', 'REQUEST_CHANGES', %s, %s)",
            (
                world.workspace_id,
                first.job.id,
                APP["id"],
                SHA,
                str(uuid.uuid4()),
                Jsonb({"spec_defect_hold": True}),
                Jsonb([9001]),
            ),
        )

    observed = comment_observe.observe(store, str(request["id"]), 0)
    assert observed.state == "blocked"
    assert observed.reason == "review has a spec-defect hold"
    current = store.get(str(request["id"]))
    repair = _validated(api, project, invocation, "code", head=SHA)
    advanced = comment_coordinator.advance(
        api.app.state.services,
        project,
        APP["id"],
        str(request["id"]),
        current["revision"],
        repair,
    )

    assert advanced.state == "blocked" and advanced.job is None
    assert [step["state"] for step in store.get(str(request["id"]))["steps"]] == [
        "blocked",
        "blocked",
        "blocked",
    ]
    with api.db.transaction() as conn:
        count = conn.execute(
            "SELECT count(*) AS n FROM jobs WHERE workspace_id = %s "
            "AND project_id = %s AND kind = 'address_review'",
            (world.workspace_id, project.id),
        ).fetchone()["n"]
    assert count == 0


def test_unified_sequence_blocked(unified, api, monkeypatch):
    """S10.3/FR-004/FR-011: unsupported and failed chains dispatch nothing."""
    assert comment_commands.match("  CoDe ThEn ReViEw  ") == "code_review"
    assert comment_commands.match("code then review and deploy") is None
    with pytest.raises(Rejected, match="unsupported"):
        comment_coordinator.stage_specs("code_deploy", "issue", 7, None)

    decision = comment_coordinator.reduce(
        "code_review",
        (
            {
                "ordinal": 0,
                "action": "code",
                "condition": None,
                "state": "failed",
            },
            {
                "ordinal": 1,
                "action": "review",
                "condition": "published",
                "state": "pending",
            },
        ),
    )
    assert decision.state == "blocked" and decision.dispatch is None
    assert decision.changes == ((1, "blocked", None, None),)

    world, project = unified
    invocation = _source(api, 8, 508, "code then review", pr=False)
    code = _validated(api, project, invocation, "code")
    store, request = _request(api, world, project, invocation, "code_review", code)

    def refuse(*_args, **_kwargs):
        raise Rejected("max issue-comment rounds reached")

    monkeypatch.setattr(comment_coordinator.comment_issue, "dispatch", refuse)
    refused = comment_coordinator.advance(
        api.app.state.services,
        project,
        APP["id"],
        str(request["id"]),
        request["revision"],
        code,
    )

    assert refused.state == "blocked" and refused.job is None
    assert refused.ordinal == 0
    stored = store.get(str(request["id"]))
    assert stored["state"] == "blocked"
    assert stored["reason"] == "max issue-comment rounds reached"
    assert [step["state"] for step in stored["steps"]] == ["failed", "blocked"]
    assert stored["steps"][0]["result_evidence"] == {
        "verified": False,
        "outcome": "refused",
        "reason": "max issue-comment rounds reached",
    }
    assert all(step["job_id"] is None for step in stored["steps"])
