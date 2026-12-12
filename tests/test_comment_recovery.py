"""Recovery and live publication fences for unified comments (spec 074 US13)."""

from __future__ import annotations

import concurrent.futures
from types import SimpleNamespace

import httpx
import pytest

from atc import actions
from atc.flows import (
    comment_coordinator,
    comment_intake,
    comment_issue,
    comment_pr,
    comment_recovery,
    comment_replies,
    comment_review,
)
from atc.github import issues, pulls, reads
from atc.github.client import GitHubUnavailable
from atc.store import actions as outbox
from atc.store.comment_requests import CommentRequestStore
from atc.store.workspace import WorkspaceStore
from tests.conftest import requires_db
from tests.test_unified_comments_seam import _complete_role
from tests.world import APP, REVIEW_ON, SHA, World

pytestmark = requires_db
STAMP = "2026-11-13T12:00:00Z"


@pytest.fixture
def recovered(api):
    world = World(api, REVIEW_ON)
    project = WorkspaceStore(api.db, world.workspace_id).project(world.project)
    api.fake.permissions[(APP["full_name"], "bob")] = "write"
    return world, project


def _request(
    api,
    recovered,
    source_id=801,
    template="code",
    *,
    number=7,
    target_kind="issue",
    head=None,
    state="ready",
):
    world, project = recovered
    body = f"@autop {template.replace('_', ' then ')}"
    comment = {
        "id": source_id,
        "body": body,
        "html_url": (
            f"https://github.test/acme/app/issues/{number}#issuecomment-{source_id}"
        ),
        "created_at": STAMP,
        "updated_at": STAMP,
        "user": {"login": "bob", "type": "User"},
    }
    issue = {"number": number, "state": "open", "labels": []}
    if target_kind == "pr":
        issue["pull_request"] = {}
    api.fake.issues[(APP["full_name"], number)] = issue
    invocation = comment_intake.normalize(
        "issue_comment", "created", {"issue": issue, "comment": comment}
    )
    assert invocation is not None
    api.fake.issue_comment_by_id[(APP["full_name"], source_id)] = {
        **comment,
        "issue_url": f"https://api.github.test/repos/acme/app/issues/{number}",
    }
    store = CommentRequestStore(api.db, world.workspace_id)
    with api.db.transaction() as conn:
        request = store.create(
            conn,
            project.id,
            APP["id"],
            {
                "source_surface": invocation.surface,
                "source_id": source_id,
                "source_author": "bob",
                "source_digest": invocation.digest,
                "source_updated_at": invocation.updated_at,
                "source_permalink": invocation.permalink,
                "number": number,
                "target_kind": target_kind,
                "target_head": head,
                "template": template,
                "state": state,
            },
            comment_coordinator.stage_specs(template, target_kind, number, head)
            if state == "ready"
            else (),
        )
    return store, request


@pytest.mark.parametrize(
    "boundary",
    (
        "current",
        "edited",
        "deleted",
        "revoked",
        "source_unavailable",
        "access_unavailable",
        "stale_revision",
        "missing_revision",
        "superseded",
        "different_body",
        "different_token",
        "work_action",
    ),
)
@pytest.mark.parametrize("reason", ["unsupported", "policy_unavailable"])
def test_refusal_reply_publication(api, recovered, monkeypatch, boundary, reason):
    """FR-008/FR-010: only a current canonical refusal may publish after refusal."""
    world, _project = recovered
    store, request = _request(api, recovered, state="refused")
    api.db.execute(
        "UPDATE comment_requests SET reason = %s WHERE id = %s",
        (reason, request["id"]),
    )
    if reason == "policy_unavailable":
        monkeypatch.setattr(
            api.fake, "_dependencies", lambda *_args: httpx.Response(404)
        )
    request = store.get(str(request["id"]))
    reply = comment_replies.refusal(request, reason)
    payload = {
        **reply.payload,
        "request_id": str(request["id"]),
        "request_revision": int(request["revision"]),
    }
    kind = reply.kind
    if boundary == "edited":
        api.fake.issue_comment_by_id[(APP["full_name"], 801)]["body"] = "@autop edited"
    elif boundary == "deleted":
        del api.fake.issue_comment_by_id[(APP["full_name"], 801)]
    elif boundary == "revoked":
        api.fake.permissions[(APP["full_name"], "bob")] = "read"
    elif boundary in {"source_unavailable", "access_unavailable"}:

        def unavailable(*_args, **_kwargs):
            raise GitHubUnavailable(503, "authority unavailable")

        if boundary == "source_unavailable":
            monkeypatch.setattr(pulls, "issue_comment", unavailable)
        else:
            monkeypatch.setattr(reads, "has_write_access", unavailable)
    elif boundary == "stale_revision":
        payload["request_revision"] -= 1
    elif boundary == "missing_revision":
        del payload["request_revision"]
    elif boundary == "superseded":
        api.db.execute(
            "UPDATE comment_requests SET state = 'superseded' WHERE id = %s",
            (request["id"],),
        )
    elif boundary == "different_body":
        payload["body"] += " Extra work was started."
    elif boundary == "different_token":
        payload["token"] = "other-marker"
    elif boundary == "work_action":
        kind = "comment"
    with api.db.transaction() as conn:
        outbox.plan(
            conn,
            world.workspace_id,
            world.project,
            f"comment-request:{request['id']}",
            [
                outbox.Planned(
                    kind,
                    reply.dedup,
                    repo_id=reply.repo_id,
                    number=reply.number,
                    payload=payload,
                )
            ],
        )
    (action,) = outbox.claim_due(api.db)
    result = actions.execute(api.app.state.services, action)
    if boundary == "current":
        assert result == "done"
        (posted,) = api.fake.comments[(APP["full_name"], 7)]
        assert posted["body"] == reply.payload["body"]
        if reason == "unsupported":
            assert "does not support" in posted["body"]
    else:
        assert result == (
            "pending"
            if boundary in {"source_unavailable", "access_unavailable"}
            else "failed"
        )
        assert api.fake.writes == []
    assert store.get(str(request["id"]))["steps"] == []
    with api.db.transaction() as conn:
        assert conn.execute("SELECT count(*) AS n FROM jobs").fetchone()["n"] == 0


def _verdict(number=12):
    return {
        "verdict": {
            "repo": APP["full_name"],
            "pr": number,
            "head_sha": SHA,
            "verdict": "APPROVE",
            "findings": "",
            "range_start": None,
            "oversized": [],
        }
    }


def test_unified_restart_recovery(api, recovered, monkeypatch):
    """S13.1: result/reply acknowledgement loss never duplicates effects."""
    world, _project = recovered
    api.fake.add_pull(APP["full_name"], 12, sha=SHA)
    store, request = _request(
        api,
        recovered,
        template="review",
        number=12,
        target_kind="pr",
        head=SHA,
    )
    with api.db.transaction() as conn:
        conn.execute("UPDATE comment_requests SET next_check_at = CURRENT_TIMESTAMP")
    with concurrent.futures.ThreadPoolExecutor(3) as pool:
        assert (
            sum(
                pool.map(
                    lambda _: comment_recovery.recover_due(api.app.state.services),
                    range(3),
                )
            )
            == 1
        )
    world.run_actions()
    with api.db.transaction() as conn:
        jobs = conn.execute(
            "SELECT packet FROM jobs WHERE workspace_id = %s", (world.workspace_id,)
        ).fetchall()
    assert len(jobs) == 1
    assert jobs[0]["packet"]["comment_request_origin"]["request_id"] == str(
        request["id"]
    )
    assert store.get(str(request["id"]))["state"] == "running"

    job = world.runner.claim().json()["job"]
    api.fake.fail_writes = 1
    assert world.report(job, _verdict()).status_code == 502
    assert len(api.fake.reviews[(APP["full_name"], 12)]) == 1
    api.fake.permissions[(APP["full_name"], "bob")] = "read"
    retried = world.report(job, _verdict())
    assert retried.status_code == 200
    assert retried.json()["job_state"] == "succeeded"
    assert len(api.fake.reviews[(APP["full_name"], 12)]) == 1
    assert store.get(str(request["id"]))["state"] == "running"

    api.fake.permissions[(APP["full_name"], "bob")] = "write"
    real_comment = issues.comment
    lost = False

    def lose_reply_ack(*args, **kwargs):
        nonlocal lost
        posted = real_comment(*args, **kwargs)
        body = str(args[-1])
        if "<!-- autop-comment-reply " in body and not lost:
            lost = True
            raise GitHubUnavailable(503, "comment reply")
        return posted

    monkeypatch.setattr(issues, "comment", lose_reply_ack)
    with api.db.transaction() as conn:
        conn.execute(
            "UPDATE comment_requests SET next_check_at = CURRENT_TIMESTAMP "
            "WHERE id = %s",
            (request["id"],),
        )
    assert comment_recovery.recover_due(api.app.state.services) == 1
    world.run_actions()
    assert store.get(str(request["id"]))["state"] == "succeeded"
    replies = [
        comment
        for comment in api.fake.comments[(APP["full_name"], 12)]
        if "<!-- autop-comment-reply " in comment["body"]
    ]
    assert len(replies) == 1
    assert lost
    api.fake.permissions[(APP["full_name"], "bob")] = "read"
    api.db.execute(
        "UPDATE plane_actions SET not_before = CURRENT_TIMESTAMP "
        "WHERE state = 'pending' AND kind = 'comment_once' "
        "AND payload->>'request_id' = %s",
        (str(request["id"]),),
    )
    world.run_actions()
    replies = [
        comment
        for comment in api.fake.comments[(APP["full_name"], 12)]
        if "<!-- autop-comment-reply " in comment["body"]
    ]
    assert len(replies) == 1
    assert store.get(str(request["id"]))["state"] == "succeeded"
    with api.db.transaction() as conn:
        assert conn.execute("SELECT count(*) AS n FROM jobs").fetchone()["n"] == 1
        reply_action = conn.execute(
            "SELECT state FROM plane_actions WHERE kind = 'comment_once' "
            "AND payload->>'request_id' = %s",
            (str(request["id"]),),
        ).fetchone()
    assert reply_action["state"] == "done"


def test_unified_boundary_revalidation(api, recovered):
    """S13.2: publication fences precede live request revalidation."""
    world, _project = recovered
    store, request = _request(api, recovered, template="code_review")
    with api.db.transaction() as conn:
        conn.execute(
            "UPDATE comment_request_steps SET state = 'succeeded' "
            "WHERE request_id = %s AND ordinal = 0",
            (request["id"],),
        )
        conn.execute(
            "UPDATE comment_requests SET state = 'running' WHERE id = %s",
            (request["id"],),
        )
    current = store.get(str(request["id"]))
    reply = comment_replies.intent(current, "boundary", "must not post")
    with api.db.transaction() as conn:
        outbox.plan(
            conn,
            world.workspace_id,
            world.project,
            f"comment-request:{request['id']}",
            [
                outbox.Planned(
                    reply.kind,
                    reply.dedup,
                    repo_id=reply.repo_id,
                    number=reply.number,
                    payload={
                        **reply.payload,
                        "request_id": str(request["id"]),
                        "request_revision": int(current["revision"]),
                    },
                )
            ],
        )
    api.fake.issue_comment_by_id[(APP["full_name"], 801)]["body"] = "@autop changed"
    (publication,) = outbox.claim_due(api.db)
    assert actions.execute(api.app.state.services, publication) == "failed"
    stopped = store.get(str(request["id"]))
    assert stopped["state"] == "superseded"
    assert [step["state"] for step in stopped["steps"]] == ["succeeded", "blocked"]
    assert api.fake.comments.get((APP["full_name"], 7), []) == []

    revoked_store, revoked = _request(api, recovered, source_id=802)
    with api.db.transaction() as conn:
        conn.execute(
            "UPDATE comment_requests SET next_check_at = CURRENT_TIMESTAMP "
            "WHERE id = %s",
            (revoked["id"],),
        )
    assert comment_recovery.recover_due(api.app.state.services) == 1
    world.run_actions()
    job = world.runner.claim().json()["job"]

    api.db.execute(
        "UPDATE leases SET expires_at = CURRENT_TIMESTAMP - INTERVAL '1 second' "
        "WHERE job_id = %s",
        (job["job_id"],),
    )
    api.fake.permissions[(APP["full_name"], "bob")] = "read"

    def coder_mints():
        return [
            mint
            for mint in api.fake.minted
            if mint.get("repository_ids")
            and api.fake.installations[mint["installation_id"]].app == "coder"
        ]

    minted = len(coder_mints())
    stale = world.runner.lease(job, "token")
    assert stale.status_code == 409 and stale.json()["reason"] == "expired"
    assert revoked_store.get(str(revoked["id"]))["state"] == "running"
    assert len(coder_mints()) == minted

    api.db.execute(
        "UPDATE leases SET expires_at = CURRENT_TIMESTAMP + INTERVAL '5 minutes' "
        "WHERE job_id = %s",
        (job["job_id"],),
    )
    assert world.runner.lease(job, "token").status_code == 422
    assert revoked_store.get(str(revoked["id"]))["state"] == "refused"
    api.fake.permissions[(APP["full_name"], "bob")] = "write"
    assert world.runner.lease(job, "token").status_code == 422
    assert len(coder_mints()) == minted

    lost_store, lost = _request(api, recovered, source_id=803, template="code_review")
    with api.db.transaction() as conn:
        conn.execute(
            "UPDATE comment_requests SET next_check_at = CURRENT_TIMESTAMP "
            "WHERE id = %s",
            (lost["id"],),
        )
    assert comment_recovery.recover_due(api.app.state.services) == 1
    api.db.execute(
        "UPDATE app_installations SET status = 'suspended' WHERE app = 'atc'"
    )
    (advance,) = outbox.claim_due(api.db)
    assert actions.execute(api.app.state.services, advance) == "done"
    stopped = lost_store.get(str(lost["id"]))
    assert stopped["state"] == "refused"
    assert stopped["reason"] == "Autop ATC is not installed on the organisation"
    assert [step["state"] for step in stopped["steps"]] == ["blocked", "blocked"]

    api.db.execute("UPDATE app_installations SET status = 'active' WHERE app = 'atc'")
    api.db.execute(
        "UPDATE comment_requests SET next_check_at = CURRENT_TIMESTAMP WHERE id = %s",
        (lost["id"],),
    )
    assert comment_recovery.recover_due(api.app.state.services) == 0
    assert lost_store.get(str(lost["id"]))["state"] == "refused"


def test_unified_recovery_unknown(api, recovered):
    """S13.3: transient reads/writes wait and reconcile without duplication."""
    world, _project = recovered
    store, request = _request(api, recovered)
    action = SimpleNamespace(
        workspace_id=world.workspace_id,
        project_id=world.project,
        payload={"request_id": str(request["id"]), "revision": 1},
    )
    api.fake.down = True
    with pytest.raises(GitHubUnavailable):
        comment_recovery.advance(api.app.state.services, action)
    assert store.get(str(request["id"]))["state"] == "ready"
    api.fake.down = False

    with api.db.transaction() as conn:
        conn.execute(
            "UPDATE projects SET status = 'paused' WHERE id = %s", (world.project,)
        )
        conn.execute("UPDATE comment_requests SET next_check_at = CURRENT_TIMESTAMP")
    assert comment_recovery.recover_due(api.app.state.services) == 0
    api.db.execute(
        "UPDATE projects SET status = 'active' WHERE id = %s", (world.project,)
    )

    with api.db.transaction() as conn:
        conn.execute(
            "UPDATE comment_request_steps SET state = 'succeeded' "
            "WHERE request_id = %s",
            (request["id"],),
        )
        conn.execute(
            "UPDATE comment_requests SET state = 'succeeded' WHERE id = %s",
            (request["id"],),
        )
    assert comment_recovery.advance(api.app.state.services, action)["state"] == "stale"
    (reply,) = outbox.claim_due(api.db)
    api.fake.fail_writes = 1
    assert actions.execute(api.app.state.services, reply) == "pending"
    assert len(api.fake.comments[(APP["full_name"], 7)]) == 1
    api.db.execute(
        "UPDATE plane_actions SET not_before = CURRENT_TIMESTAMP WHERE id = %s",
        (reply.id,),
    )
    (retry,) = outbox.claim_due(api.db)
    assert retry.reconcile is True
    assert actions.execute(api.app.state.services, retry) == "done"
    assert len(api.fake.comments[(APP["full_name"], 7)]) == 1


@pytest.mark.parametrize("failure", ["outage", "dependencies_404"])
def test_unavailable_validation_defers_silently_within_bound(
    api, recovered, monkeypatch, failure
):
    _world, _project = recovered
    store, request = _request(api, recovered)
    api.db.execute(
        "UPDATE comment_requests SET next_check_at = CURRENT_TIMESTAMP WHERE id = %s",
        (request["id"],),
    )
    assert comment_recovery.recover_due(api.app.state.services) == 1
    (advance,) = outbox.claim_due(api.db)
    if failure == "outage":
        api.fake.down = True
    else:
        monkeypatch.setattr(
            api.fake, "_dependencies", lambda *_args: httpx.Response(404)
        )

    assert actions.execute(api.app.state.services, advance) == "pending"

    current = store.get(str(request["id"]))
    assert (current["state"], current["revision"]) == ("ready", 1)
    with api.db.transaction() as conn:
        assert conn.execute("SELECT count(*) AS n FROM jobs").fetchone()["n"] == 0
        deferred = conn.execute(
            "SELECT state, not_before FROM plane_actions WHERE id = %s", (advance.id,)
        ).fetchone()
        assert deferred["state"] == "pending"
        assert conn.execute(
            "SELECT %s BETWEEN CURRENT_TIMESTAMP + INTERVAL '25 seconds' "
            "AND CURRENT_TIMESTAMP + INTERVAL '35 seconds' AS bounded",
            (deferred["not_before"],),
        ).fetchone()["bounded"]
        assert (
            conn.execute(
                "SELECT count(*) AS n FROM plane_actions WHERE kind = 'comment_once'"
            ).fetchone()["n"]
            == 0
        )


@pytest.mark.parametrize("target_kind", ["issue", "pr"])
@pytest.mark.parametrize("status", [403, 404, 503])
def test_unavailable_validation_refuses_once_after_bound(
    api, recovered, monkeypatch, target_kind, status
):
    world, _project = recovered
    if target_kind == "pr":
        api.fake.add_pull(APP["full_name"], 7, sha=SHA)
    store, request = _request(
        api,
        recovered,
        target_kind=target_kind,
        head=SHA if target_kind == "pr" else None,
    )
    api.db.execute(
        "UPDATE comment_requests SET created_at = "
        "CURRENT_TIMESTAMP - INTERVAL '30 minutes' WHERE id = %s",
        (request["id"],),
    )
    monkeypatch.setattr(
        api.fake, "_dependencies", lambda *_args: httpx.Response(status)
    )

    assert _advance(api, store, request["id"]) == {"state": "refused"}

    current = store.get(str(request["id"]))
    assert (current["state"], current["reason"]) == (
        "refused",
        "policy_unavailable",
    )
    with api.db.transaction() as conn:
        actions_before = conn.execute(
            "SELECT count(*) AS n FROM plane_actions"
        ).fetchone()["n"]
        replies = conn.execute(
            "SELECT count(*) AS n FROM plane_actions "
            "WHERE kind = 'comment_once' AND payload->>'request_id' = %s "
            "AND payload->>'body' LIKE '%%outcome=refused%%'",
            (str(request["id"]),),
        ).fetchone()["n"]
    assert replies == 1
    assert current["next_check_at"] is None
    world.run_actions()
    (posted,) = api.fake.comments[(APP["full_name"], 7)]
    assert (
        posted["body"]
        == comment_replies.refusal(current, "policy_unavailable").payload["body"]
    )

    assert _advance(api, store, request["id"]) == {"state": "stale"}
    assert comment_recovery.recover_due(api.app.state.services) == 0
    world.run_actions()
    assert len(api.fake.comments[(APP["full_name"], 7)]) == 1
    with api.db.transaction() as conn:
        assert conn.execute("SELECT count(*) AS n FROM jobs").fetchone()["n"] == 0
        actions_after = conn.execute(
            "SELECT count(*) AS n FROM plane_actions"
        ).fetchone()["n"]
    assert actions_after == actions_before


def test_validation_recovering_within_bound_proceeds(api, recovered):
    _world, _project = recovered
    store, request = _request(api, recovered)
    api.fake.down = True
    with pytest.raises(GitHubUnavailable):
        _advance(api, store, request["id"])

    api.fake.down = False
    outcome = _advance(api, store, request["id"])
    assert outcome["state"] == "running"
    assert outcome["job_id"] is not None
    current = store.get(str(request["id"]))
    assert current["state"] == "running"
    assert current["reason"] is None
    with api.db.transaction() as conn:
        assert conn.execute("SELECT count(*) AS n FROM jobs").fetchone()["n"] == 1
        assert (
            conn.execute(
                "SELECT count(*) AS n FROM plane_actions "
                "WHERE kind = 'comment_once' AND payload->>'request_id' = %s "
                "AND payload->>'body' LIKE '%%outcome=refused%%'",
                (str(request["id"]),),
            ).fetchone()["n"]
            == 0
        )


def _advance(api, store, request_id):
    current = store.get(str(request_id))
    action = SimpleNamespace(
        workspace_id=store.workspace_id,
        project_id=str(current["project_id"]),
        payload={"request_id": str(request_id), "revision": current["revision"]},
    )
    return comment_recovery.advance(api.app.state.services, action)


@pytest.mark.parametrize(
    ("target_kind", "template"),
    [("issue", "code_review"), ("pr", "code_review"), ("pr", "review_fix_review")],
)
@pytest.mark.parametrize("moved_again", [None, "before_review", "after_review"])
def test_recovery_binds_published_head_before_review(
    api, recovered, target_kind, template, moved_again
):
    """S10.1/S10.2: observe publication before validating its dependent review."""
    world, _project = recovered
    if target_kind == "pr":
        api.fake.add_pull(APP["full_name"], 12, sha=SHA, ref="feat/issue-12")
    store, request = _request(
        api,
        recovered,
        template=template,
        target_kind=target_kind,
        number=12 if target_kind == "pr" else 7,
        head=SHA if target_kind == "pr" else None,
    )
    assert _advance(api, store, request["id"])["state"] == "running"
    if template == "review_fix_review":
        current = store.get(str(request["id"]))
        _complete_role(api, world, current, world.runner.claim().json()["job"])
        assert _advance(api, store, request["id"])["state"] == "running"
    current = store.get(str(request["id"]))
    coding = next(step for step in current["steps"] if step["state"] == "running")
    assert coding["action"] == "code"
    _complete_role(api, world, current, world.runner.claim().json()["job"])
    number = 1801 if target_kind == "issue" else 12
    pull = api.fake.pulls[(APP["full_name"], number)]
    published_head = pull["head"]["sha"]
    assert published_head != SHA
    if moved_again == "before_review":
        pull["head"]["sha"] = "d" * 40
    outcome = _advance(api, store, request["id"])
    current = store.get(str(request["id"]))
    completed = current["steps"][coding["ordinal"]]
    assert completed["state"] == "succeeded"
    assert completed["result_evidence"]["head"] == published_head
    review = current["steps"][-1]
    assert (review["target_number"], review["target_head"]) == (number, published_head)
    if moved_again == "before_review":
        assert outcome["state"] == "superseded"
        assert review["state"] == "blocked" and review["job_id"] is None
    else:
        assert outcome["state"] == "running"
        assert review["state"] == "running" and review["job_id"] is not None
        job = world.runner.claim().json()["job"]
        assert job["kind"] == "pr_review"
        assert job["packet"]["pr"] == {
            "number": number,
            "head_sha": published_head,
            "branch": "feat/issue-7" if target_kind == "issue" else "feat/issue-12",
            "base": "main",
        }
        _complete_role(api, world, current, job)
        if moved_again == "after_review":
            pull["head"]["sha"] = "d" * 40
        assert _advance(api, store, request["id"])["state"] == (
            "superseded" if moved_again == "after_review" else "succeeded"
        )


@pytest.mark.parametrize(
    ("target_kind", "template", "completed"),
    [
        ("issue", "code", False),
        ("issue", "code", True),
        ("pr", "review", False),
        ("pr", "review", True),
        ("pr", "code", False),
    ],
)
def test_recovery_resumes_job_linked_before_dispatch_crash(
    api, recovered, monkeypatch, target_kind, template, completed
):
    """S13.1: a committed pending link resumes without buying another job."""
    world, _project = recovered
    if target_kind == "pr":
        api.fake.add_pull(APP["full_name"], 12, sha=SHA, ref="feat/issue-12")
    store, request = _request(
        api,
        recovered,
        template=template,
        target_kind=target_kind,
        number=12 if target_kind == "pr" else 7,
        head=SHA if target_kind == "pr" else None,
    )
    adapter = (
        comment_review
        if template == "review"
        else comment_issue
        if target_kind == "issue"
        else comment_pr
    )
    dispatch = adapter.dispatch

    def crash_after_link(*args, **kwargs):
        dispatch(*args, **kwargs)
        raise RuntimeError("crash after committed job link")

    with monkeypatch.context() as patch:
        patch.setattr(adapter, "dispatch", crash_after_link)
        with pytest.raises(RuntimeError, match="committed job link"):
            _advance(api, store, request["id"])
    linked = store.get(str(request["id"]))
    assert linked["steps"][0]["state"] == "pending"
    job_id = str(linked["steps"][0]["job_id"])
    assert linked["steps"][0]["job_id"] is not None
    if completed:
        job = world.runner.claim().json()["job"]
        if template == "review":
            assert world.report(job, _verdict()).json()["job_state"] == "succeeded"
        else:
            _complete_role(api, world, linked, job)
    for _ in range(2):
        _advance(api, store, request["id"])
    current = store.get(str(request["id"]))
    assert current["state"] == ("succeeded" if completed else "running")
    assert current["steps"][0]["state"] == current["state"]
    assert str(current["steps"][0]["job_id"]) == job_id
    with api.db.transaction() as conn:
        assert conn.execute("SELECT count(*) AS n FROM jobs").fetchone()["n"] == 1


@pytest.mark.parametrize("linked_count", [0, 2])
@pytest.mark.parametrize("state", ["received", "ready"])
def test_recovery_publishes_issue_review_target_question(
    api, recovered, linked_count, state
):
    """S9.3/S12.2: ambiguity is durable, published once, and buys no work."""
    world, _project = recovered
    for number in range(12, 12 + linked_count):
        pull = api.fake.add_pull(APP["full_name"], number, sha=SHA)
        pull["closes"] = [7]
    store, request = _request(api, recovered, template="review", state=state)
    assert _advance(api, store, request["id"])["state"] == "needs_clarification"
    current = store.get(str(request["id"]))
    assert current["state"] == "needs_clarification"
    assert current["next_check_at"] is None
    world.run_actions()
    assert _advance(api, store, request["id"])["state"] == "stale"
    world.run_actions()
    replies = api.fake.comments[(APP["full_name"], 7)]
    assert len(replies) == 1
    assert "Which open pull request should Autop review?" in replies[0]["body"]
    assert "outcome=clarification" in replies[0]["body"]
    assert comment_recovery.recover_due(api.app.state.services) == 0
    with api.db.transaction() as conn:
        assert conn.execute("SELECT count(*) AS n FROM jobs").fetchone()["n"] == 0


@pytest.mark.parametrize("template", ["code", "code_review"])
def test_recovery_issue_coding_ignores_existing_linked_head(api, recovered, template):
    """S7.1: linked review eligibility does not bind issue coding to a PR head."""
    world, _project = recovered
    pull = api.fake.add_pull(APP["full_name"], 12, sha=SHA)
    pull["closes"] = [7]
    store, request = _request(api, recovered, template=template, state="received")
    assert _advance(api, store, request["id"])["state"] == "running"
    current = store.get(str(request["id"]))
    assert current["target_head"] is None
    assert current["steps"][0]["target_number"] == 7
    assert current["steps"][0]["target_head"] is None
    job = world.runner.claim().json()["job"]
    assert job["kind"] == "issue_mention"
    pull["head"]["sha"] = "b" * 40
    assert world.runner.lease(job, "token").status_code == 200
    assert store.get(str(request["id"]))["state"] == "running"


@pytest.mark.parametrize("moved_again", [False, True])
def test_completed_pr_code_revalidates_its_verified_publication(
    api, recovered, moved_again
):
    """S13.1/FR-008: settle bookkeeping accepts only the verified pushed head."""
    world, _project = recovered
    pull = api.fake.add_pull(APP["full_name"], 12, sha=SHA, ref="feat/issue-12")
    store, request = _request(
        api, recovered, template="code", target_kind="pr", number=12, head=SHA
    )
    assert _advance(api, store, request["id"])["state"] == "running"
    current = store.get(str(request["id"]))
    _complete_role(api, world, current, world.runner.claim().json()["job"])
    assert pull["head"]["sha"] != SHA
    # The report also drains its real lifecycle outbox before recovery runs.
    assert store.get(str(request["id"]))["state"] == "running"
    if moved_again:
        pull["head"]["sha"] = "d" * 40
    assert _advance(api, store, request["id"])["state"] == (
        "superseded" if moved_again else "succeeded"
    )
    assert store.get(str(request["id"]))["steps"][0]["state"] == "succeeded"
