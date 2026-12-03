"""A person message becomes one `authoring_turn` (control spec 042 US3, S3.1
to S3.8): the job and its packet, the runner pin, the settle of each result
kind and of each failure, the live-turn view and the reap's branches. The
fake runner claims at the plane's protocol (`16-20`, R042-4)."""

from __future__ import annotations

import json
import threading
import time

import pytest

from atc import routing
from atc.db import Conflict, NotFound, Rejected
from atc.flows import authoring, followups, reap, reconcile
from atc.github.client import GitHubError
from atc.protocol import AUTHORING
from atc.store.authoring import AuthoringStore
from atc.store.leases import expire_leases
from atc.store.workspace import WorkspaceStore
from tests.conftest import requires_db
from tests.harness import RunnerClient
from tests.test_authoring_filing import PATH, SHA, SPEC_TEXT, _proposal
from tests.world import ACME, APP, CONTROL, REVIEW_ON, World

pytestmark = requires_db

APPEND = "Prefer small stories."
READY = [APP["full_name"], CONTROL["full_name"]]


@pytest.fixture
def chat(api):
    """(world, services, store, project, session) with an `open` session."""
    w = World(api, {**REVIEW_ON, "prompt_appends": {"issue_authoring": APPEND}})
    project = WorkspaceStore(api.db, w.workspace_id).project(w.project)
    store = AuthoringStore(api.db, w.workspace_id)
    session = store.create(project.id, None)
    return w, api.app.state.services, store, project, session


def _say(chat, text="Plan a login page"):
    _, svc, store, project, session = chat
    msg, job = authoring.send_message(svc, store, store.get(session.id), project, text)
    return job, msg


def _claim(w, runner=None):
    claimed = (runner or w.runner).claim(kinds=["authoring_turn"]).json()["job"]
    assert claimed and claimed["kind"] == "authoring_turn", claimed
    return claimed


def _session(chat):
    _, _, store, _, session = chat
    return store.get(session.id)


def _job(w, job_id):
    with w.api.db.transaction() as conn:
        return dict(
            conn.execute("SELECT * FROM jobs WHERE id = %s", (job_id,)).fetchone()
        )


def _audits(w, session_id):
    with w.api.db.transaction() as conn:
        rows = conn.execute(
            "SELECT action FROM audit_log WHERE detail->>'session_id' = %s ORDER BY id",
            (session_id,),
        ).fetchall()
    return [r["action"] for r in rows]


def _ask(**over):
    return {"turn": {"kind": "ask", "reply": "Which repository?", **over}}


# ── S3.1: one job per message, a second refused ─────────────────────────────


def test_a_person_message_queues_one_turn_and_a_second_is_refused(chat):
    w, svc, store, project, session = chat
    job, msg = _say(chat)
    row = _job(w, job.id)
    assert row["kind"] == "authoring_turn" and row["state"] == "queued"
    assert row["idempotency_key"] == f"authoring:{session.id}:{msg.seq}"
    assert row["priority"] == "P0" and row["mutating"] is True
    assert row["repo_id"] == CONTROL["id"] and row["max_attempts"] == 2
    assert row["runtime"] == row["packet"]["route"]["full"]["provider"]
    assert row["packet"]["min_protocol"] == AUTHORING
    current = _session(chat)
    assert current.state == "turn_queued" and current.turn_job_id == job.id
    assert "authoring.turn_queued" in _audits(w, session.id)

    with pytest.raises(Conflict, match=job.id):
        authoring.send_message(svc, store, _session(chat), project, "and a logout")
    _claim(w)
    with pytest.raises(Conflict, match=job.id):  # running, too
        authoring.send_message(svc, store, _session(chat), project, "and a logout")
    # A refused message is not kept: the transcript is the one queued (FR-013).
    assert [m.seq for m in _session(chat).messages] == [msg.seq]


def test_a_route_reason_reaches_the_caller(chat, monkeypatch):
    def refuse(cfg, flow):
        raise Rejected("issue_authoring needs a strong model")

    monkeypatch.setattr(routing, "flow_route", refuse)
    with pytest.raises(Rejected, match="needs a strong model"):
        _say(chat)
    current = _session(chat)
    assert current.state == "open"
    assert current.messages == () and not current.title  # nothing kept


# ── S3.2: the packet ─────────────────────────────────────────────────────────


def test_the_packet_carries_the_conversation_and_the_projects_facts(chat):
    w, _, _, _, session = chat
    job, _ = _say(chat)
    packet = _job(w, job.id)["packet"]
    assert packet["session_id"] == session.id
    assert packet["transcript"] == [
        {"seq": 1, "role": "person", "content": "Plan a login page"}
    ]
    assert packet["transcript_truncated"] is False
    assert packet["route"]["flow"] == "issue_authoring"
    assert packet["org"] == "acme" and packet["board"] == 1
    assert packet["control"] == {
        "full_name": "acme/control",
        "default_branch": packet["control"]["default_branch"],
        "private": True,
    }
    assert [r["full_name"] for r in packet["repositories"]] == ["acme/app"]
    assert all({"default_branch", "private"} <= set(r) for r in packet["repositories"])
    assert packet["prompt_append"] == APPEND
    assert packet["authoring_branch"] == f"authoring/{session.id}"
    assert "provider_session" not in packet  # none recorded yet
    text = json.dumps(packet).lower()
    assert '"token"' not in text and "ghs_" not in text and "://" not in text


def test_the_oldest_messages_are_dropped_past_256_kib(chat):
    w, _, store, _, session = chat
    for i in range(5):  # 5 x 60 KiB
        store.add_message(session.id, "person", f"{i}" + "x" * 60_000)
    job, msg = _say(chat, "now")
    packet = _job(w, job.id)["packet"]
    assert packet["transcript_truncated"] is True
    seqs = [m["seq"] for m in packet["transcript"]]
    assert seqs[-1] == msg.seq and seqs[0] > 1 and seqs == sorted(seqs)
    assert len(json.dumps(packet["transcript"]).encode()) <= authoring.TRANSCRIPT_MAX


# ── S3.3: the runner pin ─────────────────────────────────────────────────────


def _runner_id(w, name="mini"):
    with w.api.db.transaction() as conn:
        return str(
            conn.execute("SELECT id FROM runners WHERE name = %s", (name,)).fetchone()[
                "id"
            ]
        )


def _pin(chat, runner_id):
    _, _, store, _, session = chat
    store.record_result(session.id, runner_id=runner_id, provider_session="ps-1")


@pytest.mark.parametrize(
    "fault",
    [
        None,
        "UPDATE runners SET drain_requested = TRUE",
        "UPDATE runners SET last_seen_at = CURRENT_TIMESTAMP - INTERVAL '1 hour'",
        "UPDATE runner_capabilities SET inventory = inventory - 'repo_ids'",
        "UPDATE runner_capabilities SET inventory = inventory - 'runtimes'",
    ],
)
def test_a_turn_is_pinned_only_to_a_runner_that_serves_it(chat, fault):
    w = chat[0]
    _pin(chat, _runner_id(w))
    if fault:
        w.api.db.execute(fault)
    job, _ = _say(chat)
    packet = _job(w, job.id)["packet"]
    if fault is None:
        assert packet["runner_id"] == _runner_id(w)
        assert packet["provider_session"] == "ps-1"
    else:
        assert "runner_id" not in packet and "provider_session" not in packet


def test_the_pin_follows_the_runner_that_settles_the_turn(chat):
    w = chat[0]
    _pin(chat, _runner_id(w))
    w.api.db.execute("UPDATE runners SET drain_requested = TRUE WHERE name = 'mini'")
    info = w.who.post(w.who.ws("/runners"), json={"name": "other"}).json()
    other = RunnerClient(w.api, info["enrollment_token"])
    other.register(repos_ready=READY, runtimes_ready=["claude", "codex"])
    job, _ = _say(chat)
    claimed = _claim(w, other)
    assert claimed["job_id"] == job.id
    r = other.lease(claimed, "complete", outcome=_ask())
    assert r.status_code == 200, r.text
    current = _session(chat)
    assert current.runner_id == info["id"] and current.provider_session is None


def test_a_failed_turn_on_another_runner_clears_the_stale_pin(chat):
    w = chat[0]
    _pin(chat, _runner_id(w))
    w.api.db.execute("UPDATE runners SET drain_requested = TRUE WHERE name = 'mini'")
    info = w.who.post(w.who.ws("/runners"), json={"name": "other"}).json()
    other = RunnerClient(w.api, info["enrollment_token"])
    other.register(repos_ready=READY, runtimes_ready=["claude", "codex"])
    job, _ = _say(chat)
    claimed = _claim(w, other)
    assert claimed["job_id"] == job.id
    r = other.lease(claimed, "fail", outcome={"note": "the agent crashed"})
    assert r.status_code == 200, r.text
    current = _session(chat)
    assert current.state == "open" and current.runner_id == info["id"]
    assert current.provider_session is None


# ── S3.4, S3.5: a succeeded turn ─────────────────────────────────────────────


def test_an_ask_becomes_an_assistant_message_and_opens_the_session(chat):
    w, _, _, _, session = chat
    job, _ = _say(chat)
    claimed = _claim(w)
    assert _session(chat).state == "turn_running"
    turn = _ask(choices=["app", "control"], provider_session="ps-9")
    r = w.report(claimed, turn)
    assert r.status_code == 200 and r.json()["job_state"] == "succeeded", r.text
    current = _session(chat)
    assert current.state == "open"
    last = current.messages[-1]
    assert (last.role, last.content) == ("assistant", "Which repository?")
    assert last.choices == ("app", "control") and last.job_id == job.id
    assert current.runner_id == _runner_id(w) and current.provider_session == "ps-9"
    assert _audits(w, session.id)[-3:] == [
        "authoring.turn_queued",
        "authoring.turn_running",
        "authoring.open",
    ]


def _propose(proposal=None):
    items = (proposal or _proposal())["items"]
    return {
        "turn": {
            "kind": "propose",
            "reply": "Here is the plan.",
            "spec": {"sha": SHA, "path": PATH},
            "proposal": items,
        }
    }


def test_a_valid_proposal_is_stored_and_the_session_is_proposed(chat):
    w = chat[0]
    w.api.fake.files[("acme/control", SHA, PATH)] = SPEC_TEXT
    _say(chat)
    r = w.report(_claim(w), _propose())
    assert r.json()["job_state"] == "succeeded", r.text
    current = _session(chat)
    assert current.state == "proposed"
    assert current.spec == {"repo": "acme/control", "sha": SHA, "path": PATH}
    assert current.proposal == {"items": _proposal()["items"]}
    assert current.messages[-1].role == "assistant"
    assert not w.actions()  # nothing is filed before a confirm


def test_an_invalid_proposal_is_a_plane_message_and_the_session_stays_open(chat):
    w = chat[0]
    w.api.fake.files[("acme/control", SHA, PATH)] = SPEC_TEXT
    bad = _proposal()
    bad["items"][1]["size_upper_bound"] = 400
    _say(chat)
    w.report(_claim(w), _propose(bad))
    current = _session(chat)
    assert current.state == "open" and current.proposal is None
    roles = [m.role for m in current.messages]
    assert roles[-2:] == ["assistant", "plane"]
    assert "items[1]:" in current.messages[-1].content
    assert not w.actions()


def test_a_proposal_redaction_would_alter_is_refused_not_rewritten(chat):
    w = chat[0]
    w.api.fake.files[("acme/control", SHA, PATH)] = SPEC_TEXT
    leaky = _proposal()
    leaky["items"][2]["body"] += "\nkey ghp_" + "A" * 36 + "\n"
    _say(chat)
    w.report(_claim(w), _propose(leaky))
    current = _session(chat)
    assert current.state == "open" and current.proposal is None
    assert "items[2]: redaction_would_alter" in current.messages[-1].content


def test_a_no_spec_proposal_redaction_would_alter_is_refused(chat):
    w = chat[0]
    item = {**_proposal()["items"][3], "index": 0, "blocked_by": []}
    item["spec_anchor"] = None
    item["body"] += "\nkey ghp_" + "A" * 36 + "\n"
    _say(chat)
    turn = {"kind": "propose", "reply": "One task.", "proposal": [item]}
    w.report(_claim(w), {"turn": turn})
    current = _session(chat)
    assert current.state == "open" and current.proposal is None
    assert "items[0]: redaction_would_alter" in current.messages[-1].content


def test_a_spec_pin_keeps_only_its_sha_and_path(chat):
    w = chat[0]
    w.api.fake.files[("acme/control", SHA, PATH)] = SPEC_TEXT
    _say(chat)
    report = _propose()
    report["turn"]["spec"]["note"] = "ghp_" + "B" * 36
    w.report(_claim(w), report)
    current = _session(chat)
    assert current.state == "proposed"
    assert current.spec == {"repo": "acme/control", "sha": SHA, "path": PATH}


def test_an_unreadable_spec_fails_validation(chat):
    w = chat[0]  # the fake serves no spec at that sha
    _say(chat)
    w.report(_claim(w), _propose())
    current = _session(chat)
    assert current.state == "open" and "spec_missing" in current.messages[-1].content


def test_a_malformed_inputs_manifest_fails_validation(chat):
    # web#1464: an authored inputs.json listing bare names passed the proposal
    # and was refused only by every implement job of the filed stories.
    w = chat[0]
    w.api.fake.files[("acme/control", SHA, PATH)] = SPEC_TEXT
    manifest = PATH.rsplit("/", 1)[0] + "/inputs.json"
    w.api.fake.files[("acme/control", SHA, manifest)] = b'{"files": ["research.md"]}'
    _say(chat)
    w.report(_claim(w), _propose())
    current = _session(chat)
    assert current.state == "open" and current.proposal is None
    assert (
        "spec_inputs: inputs.json must be an object of version and files"
        in current.messages[-1].content
    )


def test_a_declared_input_missing_its_hash_match_fails_validation(chat):
    w = chat[0]
    w.api.fake.files[("acme/control", SHA, PATH)] = SPEC_TEXT
    feature = PATH.rsplit("/", 1)[0]
    w.api.fake.files[("acme/control", SHA, f"{feature}/inputs.json")] = json.dumps(
        {"version": 1, "files": [{"path": "contracts/a.md", "sha256": "0" * 64}]}
    ).encode()
    w.api.fake.files[("acme/control", SHA, f"{feature}/contracts/a.md")] = b"text\n"
    _say(chat)
    w.report(_claim(w), _propose())
    current = _session(chat)
    assert current.state == "open"
    assert "does not match its sha256: contracts/a.md" in current.messages[-1].content


def test_a_valid_inputs_manifest_is_proposed(chat):
    import hashlib

    w = chat[0]
    w.api.fake.files[("acme/control", SHA, PATH)] = SPEC_TEXT
    feature = PATH.rsplit("/", 1)[0]
    body = b"# contract\n"
    w.api.fake.files[("acme/control", SHA, f"{feature}/inputs.json")] = json.dumps(
        {
            "version": 1,
            "files": [
                {"path": "contracts/a.md", "sha256": hashlib.sha256(body).hexdigest()}
            ],
        }
    ).encode()
    w.api.fake.files[("acme/control", SHA, f"{feature}/contracts/a.md")] = body
    _say(chat)
    r = w.report(_claim(w), _propose())
    assert r.json()["job_state"] == "succeeded", r.text
    assert _session(chat).state == "proposed"


# ── S3.6: failure, abandon, cancel, exhaustion ───────────────────────────────


def test_a_failed_attempt_with_attempts_left_reopens_the_session(chat):
    w = chat[0]
    _say(chat)
    w.report(_claim(w), {"note": "the agent crashed"}, "fail")
    current = _session(chat)
    assert current.state == "open"
    last = current.messages[-1]
    assert last.role == "plane" and "the agent crashed" in last.content
    assert "\n" not in last.content and len(last.content) <= authoring.NOTE_MAX


def _retry_last(chat):
    """The person retries the last message: a new turn of the same sequence."""
    _, svc, store, project, session = chat
    current = store.get(session.id)
    seq = max(m.seq for m in current.messages if m.role == "person")
    return authoring.queue_turn(svc, store, current, project, seq)


def _plane_lines(chat):
    return [m.content for m in _session(chat).messages if m.role == "plane"]


def test_a_retryable_failure_opens_the_session_and_exhaustion_fails_it(chat):
    w = chat[0]
    job, _ = _say(chat)
    retry = {"retryable": True, "effect_free": True}
    r = w.report(_claim(w), {"note": "provider busy"}, "fail", **retry)
    assert r.json()["job_state"] == "failed"  # never the lease's requeue
    current = _session(chat)
    assert current.state == "open"
    assert _plane_lines(chat) == ["The turn failed: provider busy"]
    assert _job(w, job.id)["state"] == "failed"
    # The person may send the next message; here they retry the last one.
    again = _retry_last(chat)
    assert again.id != job.id and _session(chat).turn_job_id == again.id
    r = w.report(_claim(w), {"note": "provider busy"}, "fail", **retry)
    assert r.json()["job_state"] == "exhausted"
    current = _session(chat)
    assert current.state == "failed" and len(_plane_lines(chat)) == 2
    assert _retry_last(chat).id != again.id  # `failed` may still retry


def test_an_abandon_opens_the_session_and_exhaustion_fails_it(chat):
    w = chat[0]
    _say(chat)
    r = w.report(_claim(w), {"reason": "no clone"}, "abandon")
    assert r.json()["job_state"] == "failed", r.text  # never requeued
    current = _session(chat)
    assert current.state == "open"
    assert _plane_lines(chat) == ["The turn was abandoned: no clone"]
    _retry_last(chat)
    r = w.report(_claim(w), {"reason": "no clone"}, "abandon")
    assert r.json()["job_state"] == "exhausted"
    current = _session(chat)
    assert current.state == "failed"
    assert "abandoned: no clone" in current.messages[-1].content


def _live_turns(w, session_id):
    with w.api.db.transaction() as conn:
        return conn.execute(
            "SELECT id FROM jobs WHERE target = %s AND state NOT IN ('succeeded', "
            "'failed', 'exhausted', 'cancelled', 'needs_human', 'skipped')",
            (f"authoring:{session_id}",),
        ).fetchall()


def test_a_provider_login_fault_fails_the_turn_into_the_session(chat):
    w, _, _, _, session = chat
    _say(chat)
    fault = {
        "runner_name": "mini",
        "run": {
            "subtype": "provider_auth_fault",
            "provider": "claude",
            "terminal_reason": "login expired",
        },
    }
    r = w.report(_claim(w), fault, "fail", retryable=True, effect_free=True)
    assert r.json()["job_state"] == "failed", r.text
    current = _session(chat)
    assert current.state == "open"  # no copy waits in its place
    assert not _live_turns(w, session.id)
    assert current.messages[-1].role == "plane"
    assert current.messages[-1].content.startswith("The turn failed: ")
    assert "mini" in current.messages[-1].content
    _retry_last(chat)
    r = w.report(_claim(w), fault, "fail", retryable=True, effect_free=True)
    assert r.json()["job_state"] == "exhausted", r.text
    assert _session(chat).state == "failed"


def test_an_invalid_credential_fails_the_turn_and_records_the_incident(chat):
    w = chat[0]
    _say(chat)
    report = {"credential": {"state": "credential_invalid", "detail": "revoked"}}
    r = w.report(_claim(w), report, "fail")
    assert r.json()["job_state"] == "failed", r.text
    current = _session(chat)
    assert current.state == "open"
    assert current.messages[-1].content == (
        "The turn failed: credential_invalid — revoked"
    )
    with w.api.db.transaction() as conn:
        row = conn.execute(
            "SELECT status FROM escalations WHERE reason = 'credential-invalid'"
        ).fetchone()
    assert row is not None and row["status"] == "open"


def test_a_long_secret_failure_note_is_redacted_to_one_line(chat):
    w = chat[0]
    _say(chat)
    secret = "ghp_" + "A" * 36
    w.report(_claim(w), {"note": f"boom {secret}\n" + "y" * 900}, "fail")
    last = _session(chat).messages[-1]
    assert secret not in last.content and len(last.content) <= 500


@pytest.mark.parametrize("claimed", [False, True])
def test_a_cancelled_turn_reopens_the_session(chat, claimed):
    w = chat[0]
    job, _ = _say(chat)
    lease = _claim(w) if claimed else None
    r = w.who.post(w.who.ws(f"/jobs/{job.id}/cancel"))
    assert r.status_code == 200, r.text
    if lease is not None:
        w.report(lease, {"note": "stopped"}, "fail")
    current = _session(chat)
    assert current.state == "open"
    assert current.messages[-1].content == "The turn was cancelled."
    assert _job(w, job.id)["state"] == "cancelled"


# ── S3.7: the live-turn view ─────────────────────────────────────────────────


def test_the_live_turn_view_waits_for_a_runner(chat):
    w = chat[0]
    w.api.db.execute(
        "UPDATE runners SET last_seen_at = CURRENT_TIMESTAMP - INTERVAL '1 hour'"
    )
    job, _ = _say(chat)
    with w.api.db.transaction() as conn:
        view = authoring.live_turn(conn, _session(chat))
    assert view == {
        "job_id": job.id,
        "state": "queued",
        "runner_id": None,
        "runner_name": None,
        "runner_available": False,
    }
    w.runner.register(repos_ready=READY, runtimes_ready=["claude"])  # back
    _claim(w)  # the job claims when a runner appears
    with w.api.db.transaction() as conn:
        view = authoring.live_turn(conn, _session(chat))
    assert view["state"] == "running" and view["runner_name"] == "mini"
    assert view["runner_available"] is True


def test_a_turn_that_ended_without_a_settle_does_not_block_the_next(chat):
    w = chat[0]
    job, _ = _say(chat)
    _claim(w)
    # A job ended without a settle hook (none of the plane's own paths).
    w.api.db.execute("UPDATE jobs SET state = 'exhausted' WHERE id = %s", (job.id,))
    assert _session(chat).state == "turn_running"
    nxt, _ = _say(chat, "try again")
    current = _session(chat)
    assert current.state == "turn_queued" and current.turn_job_id == nxt.id
    assert "ended without a result" in current.messages[-2].content
    # The note the recovery added precedes the message in the new transcript.
    roles = [m["role"] for m in _job(w, nxt.id)["packet"]["transcript"]]
    assert roles[-3:] == ["person", "plane", "person"]


def _lose_lease(w, job_id):
    """The turn's runner goes away: its lease expires and the reconcile runs."""
    w.api.db.execute(
        "UPDATE leases SET expires_at = CURRENT_TIMESTAMP - INTERVAL '1 second' "
        "WHERE job_id = %s",
        (job_id,),
    )
    assert expire_leases(w.api.db) == 1
    assert _job(w, job_id)["state"] == "reconciling"
    assert reconcile.resolve(w.api.app.state.services) == 1


def test_a_lost_turn_is_reconciled_into_its_session(chat):
    w = chat[0]
    job, _ = _say(chat)
    _claim(w)
    _lose_lease(w, job.id)
    assert _job(w, job.id)["state"] == "queued"  # an attempt is left
    # FR-004/FR-005: the re-queued turn's session is queued again, audited.
    requeued = _session(chat)
    assert requeued.state == "turn_queued" and requeued.turn_job_id == job.id
    assert _audits(w, chat[4].id)[-3:] == [
        "authoring.turn_queued",
        "authoring.turn_running",
        "authoring.turn_queued",
    ]
    _claim(w)
    assert _session(chat).state == "turn_running"
    _lose_lease(w, job.id)
    assert _job(w, job.id)["state"] == "exhausted"
    current = _session(chat)
    assert current.state == "failed"
    assert _plane_lines(chat) == ["The turn was lost with its runner."]


def test_a_needs_human_turn_holds_the_session_until_a_person_clears_it(
    chat, monkeypatch
):
    w, svc, store, _, session = chat
    job, _ = _say(chat)
    _claim(w)

    def unreadable(*_a, **_k):
        raise GitHubError(403, "GET the branch")

    monkeypatch.setattr(reconcile, "decide", unreadable)
    _lose_lease(w, job.id)
    assert _job(w, job.id)["state"] == "needs_human"
    current = _session(chat)
    assert current.state == "turn_running" and current.turn_job_id == job.id
    assert current.messages[-1].role == "plane"
    assert current.messages[-1].content.startswith("The turn needs a human: ")
    with w.api.db.transaction() as conn:  # the turn has no issue or PR
        assert not conn.execute(
            "SELECT 1 FROM plane_actions WHERE job_id = %s", (job.id,)
        ).fetchall()
    # The hold refuses the next message and a retry alike.
    with pytest.raises(Conflict, match=f"turn {job.id} needs a human"):
        _say(chat, "try again")
    with pytest.raises(Conflict, match="needs a human"):
        _retry_last(chat)
    assert _session(chat).state == "turn_running"
    assert len(_live_turns(w, session.id)) == 0
    # A person clears it explicitly: one plane line, the session open.
    cleared = authoring.clear_hold(svc, store, session.id, None)
    assert cleared.state == "open"
    assert cleared.messages[-1].content == (
        f"A person cleared the hold on turn {job.id}."
    )
    with pytest.raises(Conflict, match="holds no turn"):
        authoring.clear_hold(svc, store, session.id, None)
    nxt, _ = _say(chat, "try again")
    assert _session(chat).turn_job_id == nxt.id


GLOBEX = {"id": 990, "login": "globex", "type": "Organization"}
GLOBEX_APP = {"id": 9901, "full_name": "globex/app", "private": True}
GLOBEX_CONTROL = {"id": 9902, "full_name": "globex/control", "private": True}


def _project(w, **body):
    r = w.who.post(w.who.ws("/projects"), json={"name": "Q", **body})
    assert r.status_code == 201, r.text
    return WorkspaceStore(w.api.db, w.workspace_id).project(r.json()["id"])


def test_a_session_never_builds_a_turn_for_another_project(chat):
    """FR-012: a turn is the session's project's; a session from project A is
    refused for project B, in A's organisation or another, on every path, and
    no job carries its transcript."""
    w, svc, store, _, session = chat
    store.add_message(session.id, "person", "Plan a login page")
    w.api.fake.set_role("globex", "alice", "admin")
    w.api.fake.add_board("globex", 1, "PVT_globex_1")
    w.api.install_all(
        9910, GLOBEX, [GLOBEX_APP, GLOBEX_CONTROL], sender={"id": 42, "login": "alice"}
    )
    w.api.sign_in("alice")  # refresh candidates and choose the newly installed org
    same_org = _project(
        w,
        slug="q",
        org_id=ACME["id"],
        board_number=1,
        control_repo_id=CONTROL["id"],
        repo_ids=[APP["id"]],
    )
    other_org = _project(
        w,
        slug="g",
        org_id=GLOBEX["id"],
        board_number=1,
        control_repo_id=GLOBEX_CONTROL["id"],
        repo_ids=[GLOBEX_APP["id"]],
    )
    spec = {"kind": authoring.KIND, "session_id": session.id, "seq": 1}
    for other in (same_org, other_org):
        assert followups.enqueue(svc, w.workspace_id, other.id, spec) is None
        with pytest.raises(Rejected, match="queued from its session"):
            followups.build(svc, other, spec)
        with pytest.raises(Rejected, match="another project"):
            authoring.build_turn_job(svc, store.get(session.id), other, person_seq=1)
        with pytest.raises(Conflict, match="another project"):
            authoring.queue_turn(svc, store, store.get(session.id), other, 1)
        with pytest.raises(Conflict, match="another project"):
            authoring.send_message(svc, store, store.get(session.id), other, "x")
    with w.api.db.transaction() as conn:
        rows = conn.execute(
            "SELECT id FROM jobs WHERE kind = %s", (authoring.KIND,)
        ).fetchall()
    assert rows == []
    assert _session(chat).state == "open"


def test_the_generic_enqueue_never_queues_a_turn_off_the_session(chat):
    """FR-012: a turn is queued only with its session (lock, turn sequence,
    job link). An `enqueue` action naming the session's own project is
    refused and the next person message still queues and settles its turn."""
    w, svc, store, project, session = chat
    store.add_message(session.id, "person", "Plan a login page")
    spec = {"kind": authoring.KIND, "session_id": session.id, "seq": 1}
    assert followups.enqueue(svc, w.workspace_id, project.id, spec) is None
    with pytest.raises(Rejected, match="queued from its session"):
        followups.build(svc, project, spec)
    with w.api.db.transaction() as conn:
        rows = conn.execute(
            "SELECT id FROM jobs WHERE kind = %s", (authoring.KIND,)
        ).fetchall()
    assert rows == []
    current = _session(chat)
    assert current.state == "open" and current.turn_job_id is None
    job, _ = _say(chat, "the app")
    assert _session(chat).turn_job_id == job.id
    w.report(_claim(w), _ask())
    assert _session(chat).state == "open"


def test_a_turn_is_built_from_the_locked_session_not_the_callers_copy(chat):
    """A settle that commits after the caller read the session (FR-014,
    FR-016): its reply and pin reach the next turn's packet."""
    w, svc, store, project, session = chat
    _say(chat)
    claimed = _claim(w)
    stale = store.get(session.id)  # the caller's read, before the settle
    w.report(claimed, _ask(provider_session="ps-7"))
    _, job = authoring.send_message(svc, store, stale, project, "the app")
    packet = _job(w, job.id)["packet"]
    assert [m["role"] for m in packet["transcript"]] == [
        "person",
        "assistant",
        "person",
    ]
    assert packet["runner_id"] == _runner_id(w)
    assert packet["provider_session"] == "ps-7"


def test_a_concurrent_settle_waits_for_the_session_lock(chat):
    """The settle holds the session row while `queue_turn` builds: the build
    waits for it and reads what it committed."""
    w, svc, store, project, session = chat
    _say(chat)
    claimed = _claim(w)
    stale = store.get(session.id)
    built: dict = {}
    with w.api.db.transaction() as conn:
        conn.execute(
            "SELECT 1 FROM authoring_sessions WHERE id = %s FOR UPDATE",
            (session.id,),
        )

        def queue():
            try:
                _, built["job"] = authoring.send_message(
                    svc, store, stale, project, "the app"
                )
            except Exception as exc:  # noqa: BLE001 - asserted below
                built["error"] = exc

        t = threading.Thread(target=queue)
        t.start()
        t.join(0.5)
        assert t.is_alive()  # waiting on the row lock
        # The settle commits in this transaction while the queue waits.
        stored = AuthoringStore(None, w.workspace_id)  # type: ignore[arg-type]
        stored.add_message(
            session.id,
            "assistant",
            "Which repository?",
            job_id=claimed["job_id"],
            conn=conn,
        )
        stored.transition(conn, session.id, ("turn_running",), "open")
        conn.execute(
            "UPDATE jobs SET state = 'succeeded' WHERE id = %s", (claimed["job_id"],)
        )
    t.join(10)
    assert "error" not in built, built.get("error")
    roles = [m["role"] for m in _job(w, built["job"].id)["packet"]["transcript"]]
    assert roles == ["person", "assistant", "person"]  # the settle's reply too


def test_delete_authoring_serializes_with_work(chat):
    w, svc, store, project, session = chat
    stale = store.get(session.id)
    result: dict = {}

    def start_turn() -> None:
        try:
            result["turn"] = authoring.send_message(
                svc, store, stale, project, "start after deletion"
            )
        except Exception as exc:  # noqa: BLE001 - the race loser is asserted
            result["error"] = exc

    with w.api.db.transaction() as deleting:
        store.delete(project.id, session.id, None, conn=deleting)
        thread = threading.Thread(target=start_turn)
        thread.start()
        time.sleep(0.5)
        assert thread.is_alive()
    thread.join(10)
    assert isinstance(result.get("error"), NotFound)
    assert "turn" not in result
    with w.api.db.transaction() as conn:
        assert (
            conn.execute(
                "SELECT 1 FROM jobs WHERE target = %s", (f"authoring:{session.id}",)
            ).fetchone()
            is None
        )

    winner = store.create(project.id, None)
    authoring.send_message(svc, store, winner, project, "work wins")
    with pytest.raises(Conflict, match="finish or stop"):
        store.delete(project.id, winner.id, None)
    assert store.get(winner.id).state == "turn_queued"


def test_a_turn_pinned_to_an_offline_runner_waits_for_it(chat):
    w = chat[0]
    _pin(chat, _runner_id(w))
    _say(chat)  # pinned to mini, which then goes away
    w.api.db.execute(
        "UPDATE runners SET last_seen_at = CURRENT_TIMESTAMP - INTERVAL '1 hour'"
    )
    info = w.who.post(w.who.ws("/runners"), json={"name": "other"}).json()
    other = RunnerClient(w.api, info["enrollment_token"])
    other.register(repos_ready=READY, runtimes_ready=["claude", "codex"])
    with w.api.db.transaction() as conn:
        view = authoring.live_turn(conn, _session(chat))
    assert view["state"] == "queued" and view["runner_available"] is False


def test_no_live_turn_reads_none(chat):
    w = chat[0]
    with w.api.db.transaction() as conn:
        assert authoring.live_turn(conn, _session(chat)) is None


# ── S3.8: a result outside the contract ──────────────────────────────────────


@pytest.mark.parametrize(
    "outcome, reason",
    [
        ({"result": "no turn"}, "no result"),
        ({"turn": {"kind": "file", "reply": "x"}}, "unknown kind"),
        ({"turn": {"kind": "ask", "reply": 3}}, "no reply"),
        ({"turn": {"kind": "ask", "reply": "x" * (513 * 1024)}}, "exceeds 512 KiB"),
        ({"turn": {"kind": "ask", "reply": "x" * 70_000}}, "exceeds 65536 bytes"),
        ({"turn": {"kind": "ask", "reply": "x", "choices": False}}, "choices"),
        ({"turn": {"kind": "ask", "reply": "x", "choices": 0}}, "choices"),
        ({"turn": {"kind": "ask", "reply": "x", "choices": {}}}, "choices"),
        ({"turn": {"kind": "ask", "reply": "x", "choices": ""}}, "choices"),
        ({"turn": {"kind": "ask", "reply": "x", "choices": [1]}}, "choices"),
    ],
)
def test_a_result_outside_the_contract_is_a_failed_turn(chat, outcome, reason):
    w = chat[0]
    job, _ = _say(chat)
    r = w.report(_claim(w), outcome)
    assert r.status_code == 200, r.text
    assert _job(w, job.id)["state"] == "failed"
    current = _session(chat)
    assert current.state == "open"
    assert current.messages[-1].role == "plane"
    assert reason in current.messages[-1].content


# ── research.md §5: the reap keeps the authoring branches ────────────────────


def test_the_reap_keeps_live_authoring_branches(chat):
    w, _, store, project, session = chat
    closed = store.create(project.id, None)
    with w.api.db.transaction() as conn:
        store.transition(conn, closed.id, ("open",), "closed")
        busy = reap.busy_branches(
            conn,
            w.workspace_id,
            "00000000-0000-0000-0000-000000000000",
            CONTROL["id"],
            "acme/control",
            {},
        )
    assert f"authoring/{session.id}" in busy
    assert f"authoring/{closed.id}" not in busy


def test_the_reap_keeps_every_authoring_branch_past_the_bound(chat, monkeypatch):
    w, _, store, project, session = chat
    monkeypatch.setattr(reap, "MAX_BUSY_BRANCHES", 2)
    sessions = [session.id] + [store.create(project.id, None).id for _ in range(3)]
    with w.api.db.transaction() as conn:
        for i in range(3):  # live jobs of the control repo fill the bound
            conn.execute(
                "INSERT INTO jobs (id, workspace_id, project_id, idempotency_key, "
                "kind, target, priority, state, packet, repo_id, mutating) VALUES "
                "(gen_random_uuid(), %s, %s, %s, 'noop', %s, 'P2', 'queued', "
                "%s::jsonb, %s, TRUE)",
                (
                    w.workspace_id,
                    project.id,
                    f"busy-{i}",
                    f"busy-{i}",
                    json.dumps({"branch": f"feat/busy-{i}"}),
                    CONTROL["id"],
                ),
            )
        busy = reap.busy_branches(
            conn,
            w.workspace_id,
            "00000000-0000-0000-0000-000000000000",
            CONTROL["id"],
            "acme/control",
            {},
        )
    assert {f"authoring/{sid}" for sid in sessions} <= set(busy)
    assert busy[:2] == ["feat/busy-0", "feat/busy-1"]


def test_an_oversized_result_is_never_retried(chat):
    w = chat[0]
    job, _ = _say(chat)
    big = {"turn": {"kind": "ask", "reply": "x" * (513 * 1024)}}
    r = w.report(_claim(w), big, "fail", retryable=True, effect_free=True)
    assert r.json()["job_state"] == "failed", r.text
    assert _session(chat).state == "open"
    assert _job(w, job.id)["state"] == "failed"


@pytest.mark.parametrize(
    "line",
    [
        "Spec: https://github.com/acme/control/blob/main/spec.md#user-story-1",
        "Integration branch: epic/999-wrong",
        "Autop-authoring: another/0",
        "Blocked-by: proposal item 1 / US1 — undeclared dependency",
    ],
)
def test_unfileable_body_is_rejected_before_proposal_ready(chat, line):
    w = chat[0]
    w.api.fake.files[("acme/control", SHA, PATH)] = SPEC_TEXT
    proposal = _proposal()
    proposal["items"][0]["body"] += f"\n{line}\n"
    _say(chat)
    w.report(_claim(w), _propose(proposal))
    current = _session(chat)
    assert current.state == "open" and current.proposal is None
    assert "items[0]:" in current.messages[-1].content


def test_verified_proposal_blocker_can_be_presented_ready(chat):
    w = chat[0]
    w.api.fake.files[("acme/control", SHA, PATH)] = SPEC_TEXT
    proposal = _proposal()
    title = proposal["items"][2]["title"]
    proposal["items"][1]["body"] += (
        f"\nBlocked-by: proposal item 2 / US2 — {title}; "
        "resolve to its native issue reference when filing.\n"
    )
    _say(chat)
    w.report(_claim(w), _propose(proposal))
    current = _session(chat)
    assert current.state == "proposed"
    assert current.proposal == proposal
