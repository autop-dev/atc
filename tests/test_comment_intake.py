"""Unified comment recognition and disabled intake seam (spec 074 US2)."""

from __future__ import annotations

import concurrent.futures

import pytest

from atc import actions
from atc.flows import comment_activation, comment_intake
from tests.conftest import requires_db
from tests.world import ACME, APP, CONTROL, SHA, World

pytestmark = requires_db

REPO = {"id": APP["id"], "full_name": "acme/app", "default_branch": "main"}
STAMP = "2026-11-13T12:00:00Z"


@pytest.fixture(autouse=True)
def unified_intake(monkeypatch):
    monkeypatch.setattr(comment_activation, "_ENABLED", True)
    # These intake tests inspect committed intents before the worker drains them.
    run_due = actions.run_due
    monkeypatch.setattr(actions, "run_due", lambda *_a, **_k: 0)
    return run_due


@pytest.fixture
def world(api):
    world = World(api)
    api.fake.permissions[(APP["full_name"], "bob")] = "write"
    return world


def _issue(number=7, *, pr=False):
    value = {"number": number, "state": "open", "labels": [{"name": "P1"}]}
    if pr:
        value["pull_request"] = {}
    return value


def _comment(source_id, body="@autop status", *, login="bob", kind="User"):
    return {
        "id": source_id,
        "body": body,
        "html_url": f"https://github.test/acme/app/issues/7#source-{source_id}",
        "created_at": STAMP,
        "updated_at": STAMP,
        "user": {"login": login, "type": kind},
        "author_association": "MEMBER",
    }


def _payload(surface, source_id, body="@autop status", **user):
    if surface == "issue":
        return "issue_comment", {
            "action": "created",
            "issue": _issue(),
            "comment": _comment(source_id, body, **user),
        }
    if surface == "conversation":
        return "issue_comment", {
            "action": "created",
            "issue": _issue(12, pr=True),
            "comment": _comment(source_id, body, **user),
        }
    if surface == "review_body":
        review = _comment(source_id, body, **user)
        review |= {"submitted_at": STAMP, "state": "commented"}
        return "pull_request_review", {
            "action": "submitted",
            "pull_request": _issue(12, pr=True),
            "review": review,
        }
    return "pull_request_review_comment", {
        "action": "created",
        "pull_request": _issue(12, pr=True),
        "comment": _comment(source_id, body, **user),
    }


def _send(api, event, payload, delivery):
    response = api.webhook(
        "atc",
        event,
        {"repository": REPO, "sender": {"login": "bob", "type": "User"}, **payload},
        delivery=delivery,
    )
    assert response.status_code == 200, response.text
    return response.json()["outcome"]


def _requests(api):
    with api.db.transaction() as conn:
        return [dict(row) for row in conn.execute("SELECT * FROM comment_requests")]


def _actions(api):
    with api.db.transaction() as conn:
        return [dict(row) for row in conn.execute("SELECT * FROM plane_actions")]


def _jobs(api):
    with api.db.transaction() as conn:
        return [dict(row) for row in conn.execute("SELECT * FROM jobs")]


@pytest.mark.parametrize(
    ("surface", "stored_surface", "target_kind"),
    [
        ("issue", "issue_comment", "issue"),
        ("conversation", "issue_comment", "pr"),
        ("review_body", "review_body", "pr"),
        ("review_comment", "review_comment", "pr"),
    ],
)
def test_unified_surfaces(world, api, surface, stored_surface, target_kind):
    event, payload = _payload(surface, 100 + len(surface))

    assert _send(api, event, payload, f"surface-{surface}") == "applied"

    (request,) = _requests(api)
    assert (
        request["source_surface"],
        request["source_author"],
        request["number"],
        request["target_kind"],
        request["template"],
    ) == (
        stored_surface,
        "bob",
        7 if surface == "issue" else 12,
        target_kind,
        "explain",
    )
    assert len(request["source_digest"]) == 64
    planned = {action["kind"]: action for action in _actions(api)}
    ack_kind = {"issue_comment": "issue", "review_comment": "review"}.get(
        stored_surface
    )
    # GitHub's REST API has no reactions on a review body.
    assert set(planned) == {"comment_advance"} | (
        {"comment_ack"} if ack_kind else set()
    )
    assert planned["comment_advance"]["payload"] == {
        "request_id": str(request["id"]),
        "revision": 1,
    }
    if ack_kind:
        assert planned["comment_ack"]["payload"] == {
            "comment_id": request["source_id"],
            "comment_kind": ack_kind,
            "content": "eyes",
            "author": "bob",
        }
        # A failed reaction can never hold or skip the request's work.
        assert (
            planned["comment_ack"]["group_key"]
            != planned["comment_advance"]["group_key"]
        )
    assert _jobs(api) == []


@pytest.mark.parametrize(
    "body",
    [
        "> @autop status",
        "```text\n@autop status\n```",
        "`@autop` status",
        "    @autop status",
        "\t@autop status",
        "@autop-coder change this",
        "/autop change this",
        "@autopilot status",
        "intro @autop status",
    ],
)
def test_unified_boundaries_aliases(world, api, body):
    event, payload = _payload("issue", 201, body)
    _send(api, event, payload, f"boundary-{abs(hash(body))}")
    assert _requests(api) == []


def test_unified_boundaries_aliases_bots_markers_and_legacy(world, api):
    for source_id, body, user in (
        (210, "@autop status", {"login": "helper[bot]", "kind": "Bot"}),
        (211, "<!-- autop -->\n@autop status", {}),
    ):
        event, payload = _payload("issue", source_id, body, **user)
        _send(api, event, payload, f"ignored-{source_id}")
    assert _requests(api) == []

    # A historical coder alias still takes its existing job route.
    source_id, body = 212, "@autop-coder change this"
    api.fake.issues[("acme/app", 7)] = _issue()
    api.fake.issue_comment_by_id[("acme/app", source_id)] = {
        **_comment(source_id, body),
        "issue_url": "https://api.github.test/repos/acme/app/issues/7",
    }
    event, payload = _payload("issue", source_id, body)
    _send(api, event, payload, f"legacy-{source_id}")
    assert _requests(api) == []
    assert [job["kind"] for job in _jobs(api)] == ["issue_mention"]


def test_unified_ambiguous_intake(world, api):
    event, mixed = _payload("issue", 301, "@autop review and ask @autop-coder")

    # Separate deliveries racing for one source still create one durable
    # clarification and one response, with no legacy role fall-through.
    with concurrent.futures.ThreadPoolExecutor(4) as pool:
        outcomes = list(
            pool.map(
                lambda n: _send(api, event, mixed, f"mixed-{n}"),
                range(4),
            )
        )
    assert outcomes == ["applied"] * 4
    assert len(_requests(api)) == 1
    (request,) = _requests(api)
    assert (request["state"], request["reason"], request["template"]) == (
        "needs_clarification",
        comment_intake.MIXED_HANDLES,
        None,
    )
    (clarification,) = _actions(api)
    assert clarification["kind"] == "comment_once"
    assert "multiple explicit role handles" in clarification["payload"]["body"]
    assert "one clear request" in clarification["payload"]["body"]
    assert _jobs(api) == []

    _send(api, event, mixed, "mixed-after-transition")
    assert [action["kind"] for action in _actions(api)] == ["comment_once"]

    # Two active projects covering the repository produce one safe response,
    # no guessed request, and no per-project fan-out.
    api.fake.add_board("acme", 2, "PVT_2")
    response = world.who.post(
        world.who.ws("/projects"),
        json={
            "name": "Q",
            "slug": "q",
            "org_id": ACME["id"],
            "board_number": 2,
            "control_repo_id": CONTROL["id"],
            "repo_ids": [APP["id"]],
        },
    )
    assert response.status_code == 201, response.text
    other_project = response.json()["id"]
    with api.db.transaction() as conn:
        active_projects = {
            str(row["id"]): row["status"]
            for row in conn.execute(
                "SELECT id, status FROM projects WHERE id IN (%s, %s)",
                (world.project, other_project),
            )
        }
    assert active_projects == {
        str(world.project): "active",
        str(other_project): "active",
    }
    # Creating the second project schedules setup audits for both projects.
    # The ambiguous comment must leave those existing jobs untouched.
    setup_jobs = {job["id"]: job for job in _jobs(api)}
    assert len(setup_jobs) == 2
    assert {job["kind"] for job in setup_jobs.values()} == {"project_audit"}
    ambiguous_event, ambiguous = _payload("issue", 302, "@autop code")
    _send(api, ambiguous_event, ambiguous, "project-ambiguous")

    assert len(_requests(api)) == 1
    comments = [action for action in _actions(api) if action["kind"] == "comment_once"]
    assert len(comments) == 2
    project_ambiguity = [
        action
        for action in comments
        if "could not safely select one eligible project" in action["payload"]["body"]
    ]
    assert len(project_ambiguity) == 1
    assert "no work was started" in project_ambiguity[0]["payload"]["body"]
    assert "source=issue_comment:302" in project_ambiguity[0]["payload"]["token"]
    assert {job["id"]: job for job in _jobs(api)} == setup_jobs


@pytest.mark.parametrize(
    ("body", "mixed"),
    [
        ("@autop " + "x" * (32 * 1024) + " @autop-coder", True),
        ("@autop    @autop-coder fix this", True),
        ("@autop do this `literal @autop-coder", True),
        ("@autop do this ``literal @autop-coder`", True),
        ("@autop do this `literal @autop-coder`", False),
        ("@autop help\n~~~\n~~~not-a-close\n~~~\n@autop-coder fix", True),
        ("@autop help\n~~~\n    ~~~\n~~~\n@autop-coder fix", True),
        ("@autop help\n```python`invalid\n@autop-coder fix", True),
    ],
)
def test_unified_mixed_handle_scan_boundaries(world, api, body, mixed):
    event, payload = _payload("issue", 310 + mixed, body)

    assert (
        _send(api, event, payload, f"mixed-boundary-{len(body)}-{mixed}") == "applied"
    )

    (request,) = _requests(api)
    assert request["state"] == ("needs_clarification" if mixed else "received")
    assert request["reason"] == (comment_intake.MIXED_HANDLES if mixed else None)
    assert sorted(action["kind"] for action in _actions(api)) == (
        ["comment_once"] if mixed else ["comment_ack", "comment_advance"]
    )
    assert _jobs(api) == []


def test_unified_approved_review_keeps_approval_lifecycle(api, unified_intake):
    api.fake.permissions[(APP["full_name"], "bob")] = "write"
    api.fake.add_pull("acme/app", 12, sha=SHA)
    api.fake.reviews[("acme/app", 12)] = [
        {
            "id": 302,
            "state": "APPROVED",
            "body": "",
            "commit_id": SHA,
            "user": {"login": "autop-reviewer[bot]"},
        },
        {
            "id": 303,
            "state": "APPROVED",
            "body": "@autop status",
            "commit_id": SHA,
            "user": {"login": "bob"},
        },
    ]
    world = World(
        api,
        {
            "agents": {"flows": {"pr_review": {"runtime": "claude"}}},
            "automerge": {"target": [{"base": "main"}]},
        },
    )
    api.fake.add_board("acme", 2, "PVT_2")
    response = world.who.post(
        world.who.ws("/projects"),
        json={
            "name": "Q",
            "slug": "q",
            "org_id": ACME["id"],
            "board_number": 2,
            "control_repo_id": CONTROL["id"],
            "repo_ids": [APP["id"]],
        },
    )
    assert response.status_code == 201, response.text
    event, payload = _payload("review_body", 303)
    payload["review"]["state"] = "approved"

    assert _send(api, event, payload, "approved-unified") == "applied"

    assert _requests(api) == []
    ambiguity = [action for action in _actions(api) if action["kind"] == "comment_once"]
    assert len(ambiguity) == 1
    assert (
        "could not safely select one eligible project"
        in ambiguity[0]["payload"]["body"]
    )
    unified_intake(api.app.state.services)
    merge = next(write for write in api.fake.writes if write["what"] == "merge")
    assert merge["body"] == {"merge_method": "squash", "sha": SHA}


def test_activation_stays_disabled_outside_the_acceptance_fixture(monkeypatch):
    monkeypatch.setattr(comment_activation, "_ENABLED", False)
    assert comment_intake.scan("@autop status") == ("status", False)
    assert not comment_activation.enabled()
