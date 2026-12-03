"""Setup uses authoring's terminal, cancellation and lost-lease semantics."""

from __future__ import annotations

import pytest

from atc.flows import authoring
from tests.conftest import requires_db
from tests.test_authoring_turn import _lose_lease
from tests.test_setup_plan import _queue
from tests.test_setup_plan import setup_chat as setup_chat

pytestmark = requires_db


@pytest.mark.parametrize("ending", ["fail", "abandon"])
def test_setup_retry_ends_each_job_and_exhausts_the_person_message(setup_chat, ending):
    w, svc, store, project, _ = setup_chat
    session, claimed = _queue(setup_chat)
    for expected in ("failed", "exhausted"):
        response = w.report(
            claimed,
            {"note": "not ready", "reason": "not ready"},
            ending,
            retryable=True,
            effect_free=True,
        )
        assert response.status_code == 200, response.text
        assert response.json()["job_state"] == expected
        current = store.get(session.id)
        assert current.state == ("open" if expected == "failed" else "failed")
        assert current.messages[-1].role == "plane"
        if expected == "failed":
            authoring.queue_turn(svc, store, current, project, 1)
            claimed = w.runner.claim(kinds=["setup_turn"]).json()["job"]


@pytest.mark.parametrize("claimed", [False, True])
def test_cancel_setup_reopens_queued_and_running_sessions(setup_chat, claimed):
    w, svc, store, project, account = setup_chat
    session = store.create(project.id, account, kind="setup")
    _, job = authoring.send_message(svc, store, session, project, "Set us up")
    lease = w.runner.claim(kinds=["setup_turn"]).json()["job"] if claimed else None
    response = w.who.post(w.who.ws(f"/jobs/{job.id}/cancel"))
    assert response.status_code == 200, response.text
    if lease:
        response = w.report(lease, {"note": "stopped"}, "fail")
        assert response.status_code == 200, response.text
    current = store.get(session.id)
    assert current.state == "open"
    assert current.messages[-1].content == "The turn was cancelled."
    assert w.state(job.id)["state"] == "cancelled"


def test_lost_setup_turn_requeues_then_exhausts_its_session(setup_chat):
    w, _, store, _, _ = setup_chat
    session, claimed = _queue(setup_chat)
    _lose_lease(w, claimed["job_id"])
    assert store.get(session.id).state == "turn_queued"
    claimed = w.runner.claim(kinds=["setup_turn"]).json()["job"]
    _lose_lease(w, claimed["job_id"])
    current = store.get(session.id)
    assert current.state == "failed"
    assert current.messages[-1].content == "The turn was lost with its runner."


def test_oversized_setup_result_is_not_retried(setup_chat):
    w, _, store, _, _ = setup_chat
    session, claimed = _queue(setup_chat)
    response = w.report(
        claimed,
        {"turn": {"kind": "ask", "reply": "x" * (513 * 1024)}},
        "fail",
        retryable=True,
        effect_free=True,
    )
    assert response.status_code == 200, response.text
    assert response.json()["job_state"] == "failed"
    assert store.get(session.id).state == "open"
    assert "exceeds 512 KiB" in store.get(session.id).messages[-1].content
