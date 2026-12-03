"""ATC's bounded, effect-free unified-comment interpreter seam (spec 074 US4)."""

from __future__ import annotations

import datetime as dt
import uuid

from atc.flows import comment_interpret, followups
from atc.protocol import COMMENT_INTERPRET, PROTOCOL_MIN
from atc.store import WorkspaceStore
from atc.store.comment_requests import CommentRequestStore
from tests.conftest import requires_db
from tests.world import APP, CONTROL, World

pytestmark = requires_db


def _request(world: World, *, source_id: int = 901, state: str = "interpreting"):
    store = CommentRequestStore(world.api.db, world.workspace_id)
    with world.api.db.transaction() as conn:
        request = store.create(
            conn,
            world.project,
            APP["id"],
            {
                "source_surface": "issue_comment",
                "source_id": source_id,
                "source_author": "bob",
                "source_digest": "a" * 64,
                "source_updated_at": dt.datetime(2026, 11, 14, tzinfo=dt.UTC),
                "source_permalink": f"https://github.test/acme/app/issues/7#issuecomment-{source_id}",
                "number": 7,
                "target_kind": "issue",
                "state": state,
            },
            steps=(),
        )
    return request


def _job(world: World, request, *, context="earlier thread", facts=()):
    project = WorkspaceStore(world.api.db, world.workspace_id).project(world.project)
    job = comment_interpret.build_job(
        world.api.app.state.services,
        project,
        APP["id"],
        request=request,
        instruction="please explain the current state",
        context=context,
        facts=facts,
    )
    return followups.create(world.api.app.state.services, project, job)


def _report(request, **over):
    return {
        "request_id": str(request["id"]),
        "revision": int(request["revision"]),
        "source_digest": request["source_digest"],
        "kind": "plan",
        "template": "code_review",
        "question": None,
        "reason_code": None,
        "fact_ids": [],
    } | over


def test_comment_interpret_packet(api):
    """S4.1/FR-002/FR-009: packet is bounded, isolated and non-mutating."""
    world = World(api)
    request = _request(world)
    secret = "ghp_" + "s" * 30
    fact = {"id": "state", "text": f"open {secret}", "source": "issue#7"}
    job = _job(world, request, context=f"untrusted {secret}", facts=(fact,))
    packet = job.packet

    assert (PROTOCOL_MIN, packet["min_protocol"]) == (16, COMMENT_INTERPRET)
    assert job.kind == "comment_interpret" and not job.mutating and job.repo_id is None
    assert packet["route"]["flow"] == "retro"
    assert packet["route"]["fallbacks"] == []
    assert packet["request"] == {
        "id": str(request["id"]),
        "revision": 1,
        "source_digest": "a" * 64,
        "surface": "issue_comment",
        "number": 7,
        "target_kind": "issue",
        "head_sha": None,
    }
    assert secret not in repr(packet)
    assert "BEGIN UNTRUSTED" in packet["context"]
    assert set(packet) == {
        "request",
        "instruction",
        "context",
        "facts",
        "route",
        "min_protocol",
    }

    claimed = world.runner.claim().json()["job"]
    assert claimed["job_id"] == job.id
    result = world.report(
        claimed,
        {"interpretation": _report(request)},
    )
    assert result.status_code == 200 and result.json()["job_state"] == "succeeded"
    stored = CommentRequestStore(api.db, world.workspace_id).get(str(request["id"]))
    assert (stored["state"], stored["template"]) == ("ready", "code_review")
    assert stored["steps"] == []  # interpretation selects; later coordination acts
    assert api.fake.writes == []


def test_comment_interpret_reject(api):
    """S4.2/FR-004/FR-008: forged and stale reports persist no sequence/raw text."""
    world = World(api)
    forged_identities = (
        (901, {"request_id": str(uuid.uuid4())}),
        (902, {"source_digest": "b" * 64}),
    )
    for source_id, identity in forged_identities:
        forged = _request(world, source_id=source_id)
        job = _job(world, forged)
        claimed = world.runner.claim().json()["job"]
        raw = f"raw-model-canary-{source_id}"
        response = world.report(
            claimed,
            {"interpretation": _report(forged, **identity), "raw": raw},
        )
        assert response.json()["job_state"] == "failed"
        stored = CommentRequestStore(api.db, world.workspace_id).get(str(forged["id"]))
        assert stored["state"] == "failed" and stored["steps"] == []
        with api.db.transaction() as conn:
            outcome = conn.execute(
                "SELECT outcome FROM attempts WHERE job_id = %s", (job.id,)
            ).fetchone()["outcome"]
        assert raw not in repr(outcome)

    stale = _request(world, source_id=903)
    _job(world, stale)
    stale_claim = world.runner.claim().json()["job"]
    with api.db.transaction() as conn:
        conn.execute(
            "UPDATE comment_requests SET revision = 2, state = 'superseded' WHERE id = %s",
            (stale["id"],),
        )
    stale_response = world.report(
        stale_claim, {"interpretation": _report(stale), "raw": "stale-raw-canary"}
    )
    assert stale_response.json()["job_state"] == "failed"
    unchanged = CommentRequestStore(api.db, world.workspace_id).get(str(stale["id"]))
    assert (unchanged["revision"], unchanged["state"], unchanged["steps"]) == (
        2,
        "superseded",
        [],
    )
    assert api.fake.writes == []


def test_comment_interpret_unavailable(api):
    """S4.3/FR-010/FR-013: old capacity waits; final failure invents no action."""
    world = World(api)
    assert (
        world.runner.register(
            protocol_max=COMMENT_INTERPRET - 1,
            repos_ready=[APP["full_name"], CONTROL["full_name"]],
        ).status_code
        == 200
    )
    request = _request(world, state="waiting")
    job = _job(world, request)

    assert world.runner.claim(protocol_max=COMMENT_INTERPRET - 1).json()["job"] is None
    waiting = CommentRequestStore(api.db, world.workspace_id).get(str(request["id"]))
    assert waiting["state"] == "waiting" and waiting["steps"] == []

    assert (
        world.runner.register(
            protocol_max=COMMENT_INTERPRET,
            repos_ready=[APP["full_name"], CONTROL["full_name"]],
        ).status_code
        == 200
    )
    claimed = world.runner.claim().json()["job"]
    assert claimed["job_id"] == job.id
    denied = world.runner.lease(claimed, "token")
    assert denied.status_code == 422 and "token" not in denied.json()
    failed = world.report(claimed, {"error": "provider stopped"}, action="fail")
    assert failed.json()["job_state"] == "failed"
    terminal = CommentRequestStore(api.db, world.workspace_id).get(str(request["id"]))
    assert terminal["state"] == "failed" and terminal["steps"] == []
    assert api.fake.writes == []
