"""Unified pull-request coding adapter acceptance (spec 074 US8)."""

from __future__ import annotations

import concurrent.futures

import pytest

from atc.db import Conflict, Rejected
from atc.flows import comment_guard, comment_intake, comment_pr
from atc.flows.outcomes import MAX_HUMAN_REVIEW_ATTEMPTS
from atc.flows.review_completion import handled_key
from atc.store.comment_requests import CommentRequestStore
from atc.store.workspace import WorkspaceStore
from tests.conftest import requires_db
from tests.world import APP, REVIEW_ON, SHA, World, run

pytestmark = requires_db

STAMP = "2026-11-13T12:00:00Z"


@pytest.fixture
def unified(api):
    world = World(api, REVIEW_ON)
    project = WorkspaceStore(api.db, world.workspace_id).project(world.project)
    api.fake.permissions[(APP["full_name"], "bob")] = "write"
    return world, project


def _source(api, surface: str, *, number: int, source_id: int, instruction: str):
    body = f"@autop {instruction}"
    user = {"login": "bob", "type": "User"}
    pull = api.fake.pulls[(APP["full_name"], number)]
    if surface == "issue_comment":
        item = {
            "id": source_id,
            "body": body,
            "html_url": f"https://github.test/acme/app/issues/{number}#issuecomment-{source_id}",
            "created_at": STAMP,
            "updated_at": STAMP,
            "user": user,
        }
        target = {
            "number": number,
            "state": "open",
            "pull_request": {},
            "labels": pull["labels"],
        }
        event, action, payload = (
            "issue_comment",
            "created",
            {"issue": target, "comment": item},
        )
        api.fake.issue_comment_by_id[(APP["full_name"], source_id)] = {
            **item,
            "issue_url": f"https://api.github.test/repos/acme/app/issues/{number}",
        }
    elif surface == "review_comment":
        item = {
            "id": source_id,
            "body": body,
            "html_url": f"https://github.test/acme/app/pull/{number}#discussion_r{source_id}",
            "created_at": STAMP,
            "updated_at": STAMP,
            "user": user,
            "path": "app.py",
            "line": 41,
            "original_line": 40,
            "start_line": 39,
            "original_start_line": 38,
            "side": "RIGHT",
            "diff_hunk": "@@ -39,3 +39,3 @@\n-old\n+new",
            "pull_request_url": f"https://api.github.test/repos/acme/app/pulls/{number}",
        }
        event, action, payload = (
            "pull_request_review_comment",
            "created",
            {"pull_request": pull, "comment": item},
        )
        api.fake.review_comments[(APP["full_name"], source_id)] = item
    else:
        item = {
            "id": source_id,
            "body": body,
            "html_url": f"https://github.test/acme/app/pull/{number}#pullrequestreview-{source_id}",
            "submitted_at": STAMP,
            "state": "COMMENTED",
            "user": user,
        }
        event, action, payload = (
            "pull_request_review",
            "submitted",
            {"pull_request": pull, "review": item},
        )
        api.fake.reviews.setdefault((APP["full_name"], number), []).append(item)
    invocation = comment_intake.normalize(event, action, payload)
    assert invocation is not None
    return invocation


def _request(
    api,
    world,
    project,
    *,
    surface="issue_comment",
    number=12,
    source_id=501,
    instruction="Implement the requested correction",
):
    invocation = _source(
        api,
        surface,
        number=number,
        source_id=source_id,
        instruction=instruction,
    )
    validation = comment_guard.validate(
        api.app.state.services,
        project,
        APP["id"],
        invocation.source_identity,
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
                "target_head": validation.target_head,
                "template": "code",
                "state": "ready",
            },
            steps=(
                {
                    "ordinal": 0,
                    "action": "code",
                    "target_number": number,
                    "target_head": validation.target_head,
                },
            ),
        )
    return store, request, bound


def _dispatch(api, project, request, bound):
    return comment_pr.dispatch(
        api.app.state.services,
        project,
        APP["id"],
        str(request["id"]),
        0,
        int(request["revision"]),
        bound,
    )


def test_unified_pr_code_surfaces(unified, api):
    """S8.1/FR-003/FR-006: every surface retains instruction/head/focus."""
    world, project = unified
    api.fake.add_pull(APP["full_name"], 12, sha=SHA, ref="feat/issue-12")
    requests = [
        _request(
            api,
            world,
            project,
            surface=surface,
            source_id=source_id,
            instruction=f"Correct {surface}",
        )
        for surface, source_id in (
            ("issue_comment", 501),
            ("review_body", 502),
            ("review_comment", 503),
        )
    ]

    store, request, bound = requests[0]

    def race(_worker):
        try:
            return _dispatch(api, project, request, bound)
        except Conflict:
            return None

    with concurrent.futures.ThreadPoolExecutor(2) as pool:
        raced = list(pool.map(race, range(2)))
    created = [next(job for job in raced if job is not None)]
    created.extend(
        _dispatch(api, project, req, src) for _store, req, src in requests[1:]
    )

    assert [job.packet["feedback"] for job in created] == [
        "Correct issue_comment",
        "Correct review_body",
        "Correct review_comment",
    ]
    assert all(
        job.kind == "address_review"
        and job.packet["head_sha"] == SHA
        and job.packet["branch"] == "feat/issue-12"
        and job.packet["source"] == "human"
        for job in created
    )
    assert created[1].packet["review_id"] == 502
    assert "review 502 (commented)" in created[1].packet["mention_context"]
    assert created[2].packet["anchor"]["path"] == "app.py"
    assert "app.py:39-41 (RIGHT)" in created[2].packet["mention_context"]
    assert sum(job is not None for job in raced) == 1
    assert str(store.get(str(request["id"]))["steps"][0]["job_id"]) == created[0].id


def test_unified_pr_code_refusals(unified, api):
    """S8.2/FR-007: fork, default head, hold and cap cannot buy repair."""
    world, project = unified
    cases = (
        (13, 513, {"head_repo": "stranger/app"}, "policy_refused"),
        (14, 514, {"ref": "main", "base": "production"}, "policy_refused"),
        (15, 515, {"labels": ("needs-human",)}, "policy_hold_needs_human_pr"),
    )
    built = []
    for number, source_id, options, reason in cases:
        api.fake.add_pull(APP["full_name"], number, sha=SHA, **options)
        built.append(
            (_request(api, world, project, number=number, source_id=source_id), reason)
        )

    api.fake.add_pull(APP["full_name"], 16, sha=SHA)
    _store, capped_request, capped_bound = _request(
        api, world, project, number=16, source_id=516
    )
    assert capped_bound.validation.reason is None
    assert "code" in capped_bound.validation.permitted_actions
    with api.db.transaction() as conn:
        conn.execute(
            "INSERT INTO retry_state (workspace_id, scope, state_key, attempts) "
            "VALUES (%s, %s, 'review-human:acme/app#16', %s)",
            (world.workspace_id, world.project, MAX_HUMAN_REVIEW_ATTEMPTS),
        )

    for (_store, request, bound), reason in built:
        assert bound.validation.reason == reason
        with pytest.raises(Rejected, match="not authorized"):
            _dispatch(api, project, request, bound)

    with pytest.raises(Rejected, match="no longer authorized"):
        _dispatch(api, project, capped_request, capped_bound)

    with api.db.transaction() as conn:
        assert (
            conn.execute(
                "SELECT count(*) AS n FROM jobs WHERE kind = 'address_review'"
            ).fetchone()["n"]
            == 0
        )


def test_unified_pr_no_change(unified, api):
    """S8.3/FR-010/FR-011: verified no-change stays explicit and charged."""
    world, project = unified
    api.fake.add_pull(APP["full_name"], 12, sha=SHA, ref="feat/issue-12")
    api.fake.threads[(APP["full_name"], 12)] = [
        {
            "id": "T_verified",
            "isResolved": False,
            "path": "app.py",
            "line": 9,
            "startLine": None,
            "originalLine": 9,
            "originalStartLine": None,
            "diffSide": "RIGHT",
            "comments": {
                "nodes": [
                    {
                        "author": {"login": "autop-reviewer"},
                        "body": "[BLOCKING] Preserve the empty result.",
                        "diffHunk": "@@ -9 +9 @@",
                        "createdAt": STAMP,
                    }
                ],
                "pageInfo": {"hasNextPage": False, "endCursor": None},
            },
        }
    ]
    _store, request, bound = _request(api, world, project)
    created = _dispatch(api, project, request, bound)
    assert "[BLOCKING] Preserve the empty result." in created.packet["mention_context"]
    claimed = world.runner.claim().json()["job"]
    assert claimed["job_id"] == created.id
    assert world.counter("review-human:acme/app#12") == 1

    outcome = {
        "run": run(True, result="NO_CHANGE: verified findings already resolved"),
        "sha": SHA,
        "remote_head_before": SHA,
        "remote_head_after": SHA,
        "status": {"description": "no change required"},
        "completion": {"effect": "reply", "reply_id": "IC_verified"},
    }
    settled = world.report(claimed, outcome)

    assert settled.json()["job_state"] == "succeeded"
    assert world.state(created.id)["note"].startswith("NO_CHANGE:")
    assert world.counter("review-human:acme/app#12") == 1
    assert not outcome["run"]["pushed"] and "pushed_sha" not in outcome
    with api.db.transaction() as conn:
        evidence = conn.execute(
            "SELECT evidence FROM retry_state WHERE workspace_id = %s AND scope = %s "
            "AND state_key = %s",
            (
                world.workspace_id,
                world.project,
                handled_key("acme/app", 12, 501, "issue"),
            ),
        ).fetchone()["evidence"]
    assert evidence == {"reply_id": "IC_verified", "job_id": created.id}
