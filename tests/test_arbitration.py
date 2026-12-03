"""The plane half of review arbitration (control spec 045 US1): a coder's
decline of a BLOCKING finding plans one `review_arbitration` enqueue, the
builder re-reads the PR and the decline, and the gate bounds it per head."""

from __future__ import annotations

import json

import pytest

from atc import actions
from atc.api import runner_v1
from atc.db import Rejected
from atc.flows import arbitration, followups, outcomes_pr
from atc.flows.arbitration import DECLINE_MAX_BYTES
from atc.flows.outcomes import consumed_key
from atc.protocol import REVIEW_ARBITRATION
from atc.store import WorkspaceStore, counters
from tests.conftest import requires_db
from tests.test_pre_review_retry import (
    DECLINE_BODY,
    DECLINED,
    _coder_decline,
    _counter,
    _job_row,
)
from tests.test_verdicts import APP as PRE_APP
from tests.test_verdicts import MOVED, PRE_CONFIG, SHA, pre_block
from tests.test_verdicts import World as PreWorld
from tests.world import APP, World, run

pytestmark = requires_db


@pytest.fixture(autouse=True)
def fast_poll(monkeypatch):
    monkeypatch.setattr(runner_v1, "CLAIM_POLL_SECONDS", 0.05)


@pytest.fixture
def pre(api):
    """`tests/test_verdicts.py`'s draft-PR pre-review world."""
    api.fake.add_pull("acme/app", 12, sha=SHA, draft=True, labels=())
    return PreWorld(api, PRE_CONFIG)


TWO = "- [BLOCKING] app.py:3: the guard is missing\n- [BLOCKING] SC-004 — no green run"
SECRET = "ghp_" + "Z" * 30
KEY = "arbitration:acme/app#12"


def _declined(body=TWO):
    return pre_block(
        "verdict",
        verdict="REQUEST_CHANGES",
        body=body,
        blockers=True,
        fix=dict(DECLINED),
    )


def _actions(api, job_id, kind):
    with api.db.transaction() as conn:
        rows = conn.execute(
            "SELECT kind, dedup_key, payload FROM plane_actions "
            "WHERE job_id = %s AND kind = %s ORDER BY id",
            (job_id, kind),
        ).fetchall()
    return [dict(r) for r in rows]


def _arbitrations(api):
    with api.db.transaction() as conn:
        rows = conn.execute(
            "SELECT id, state, note, packet, mutating, runtime, idempotency_key "
            "FROM jobs WHERE kind = %s ORDER BY created_at",
            (arbitration.KIND,),
        ).fetchall()
    return [dict(r) for r in rows]


def _project(api, world):
    return WorkspaceStore(api.db, world.who.workspace_id).project(world.project)


def _build(api, world, **over):
    spec = {
        "kind": arbitration.KIND,
        "repo_id": PRE_APP["id"],
        "number": 12,
        "head_sha": SHA,
        "stage": "pre_review",
        "findings": TWO,
    } | over
    return followups.build(api.app.state.services, _project(api, world), spec)


def _enqueue(api, world, **over):
    spec = {
        "kind": arbitration.KIND,
        "repo_id": PRE_APP["id"],
        "number": 12,
        "head_sha": SHA,
        "stage": "pre_review",
        "findings": TWO,
    } | over
    svc = api.app.state.services
    return followups.enqueue(svc, world.who.workspace_id, world.project, spec)


def _row(api, job_id):
    with api.db.transaction() as conn:
        return dict(
            conn.execute(
                "SELECT state, note FROM jobs WHERE id = %s", (job_id,)
            ).fetchone()
        )


@pytest.fixture
def statuses(api):
    api.db.execute(
        "UPDATE app_installations SET permissions = "
        "'{\"statuses\": \"write\"}'::jsonb WHERE app = 'atc'"
    )


# ── S1.1 / S1.3 (pre_review stage) ───────────────────────────────────────────


def test_s1_1_a_declined_pre_review_plans_one_arbitration(pre, api, statuses):
    job = pre.job("pre_review")
    r = pre.complete(job, _declined())
    assert r.json()["job_state"] == "succeeded"
    assert _job_row(api, job["job_id"]) == {
        "state": "succeeded",
        "note": outcomes_pr.PRE_REVIEW_DECLINED_NOTE,
    }
    # C34: the decline is still recorded for the head.
    assert _counter(api, pre.project) == (1, {"head": SHA, "declined": SHA})
    (action,) = _actions(api, job["job_id"], "enqueue")
    assert action["dedup_key"] == f"job:{job['job_id']}:settle:arbitration"
    assert action["payload"] == {
        "kind": "review_arbitration",
        "repo_id": PRE_APP["id"],
        "number": 12,
        "head_sha": SHA,
        "stage": "pre_review",
        "findings": TWO,
        "issue": None,
        "review_id": None,
        "reply_id": None,
        "reply_kind": None,
    }


def test_s1_3_the_pre_review_stage_builds_on_its_route_and_decline(pre, api, statuses):
    _coder_decline(api)
    pre.complete(pre.job("pre_review"), _declined())
    actions.run_due(api.app.state.services)
    (arb,) = _arbitrations(api)
    packet = arb["packet"]
    assert arb["state"] == "queued" and arb["mutating"] is False
    assert packet["stage"] == "pre_review"
    assert packet["route"]["full"]["model"] == "sonnet"
    assert packet["decline"] == {
        "reason": "Spec SC-004 needs the run after US8, which this child PR "
        "cannot hold.",
        "author": "autop-coder[bot]",
        "source": "pre_review_decline",
    }
    assert [f["id"] for f in packet["findings"]] == ["F1", "F2"]
    assert packet["focus_files"] == ["app.py"]
    assert packet["min_protocol"] == REVIEW_ARBITRATION == 22


NONBLOCKING = "- [SHOULD] app.py:3: name the guard\n- [NIT] app.py:4: a typo"
WIDE = "é" * DECLINE_MAX_BYTES  # 4 000 characters, 8 000 UTF-8 bytes


def test_s1_1_a_declined_nonblocking_pre_review_plans_none(pre, api, statuses):
    job = pre.job("pre_review")
    r = pre.complete(job, _declined(NONBLOCKING))
    assert r.json()["job_state"] == "succeeded"
    assert _actions(api, job["job_id"], "enqueue") == []
    _coder_decline(api)
    with pytest.raises(Rejected, match="no BLOCKING finding"):
        _build(api, pre, findings=NONBLOCKING)


def test_s1_3_a_pre_review_decline_reason_is_bounded_in_bytes(pre, api):
    _coder_decline(api, DECLINE_BODY.split("reason:")[0] + "reason: " + WIDE)
    reason = _build(api, pre).packet["decline"]["reason"]
    assert reason.startswith("éé")
    assert len(reason.encode("utf-8")) <= DECLINE_MAX_BYTES


# ── S1.2 / S1.3 (pr_review stage) ────────────────────────────────────────────

BOT_FINDING = "- [BLOCKING] app.py:7: the retry loop never ends"
REPO = {"id": APP["id"], "full_name": "acme/app", "default_branch": "main"}


@pytest.fixture
def ready(api):
    api.fake.add_pull("acme/app", 12, sha=SHA, ref="feat/issue-7")
    api.fake.reviews[("acme/app", 12)] = [
        {
            "id": 77,
            "body": BOT_FINDING,
            "state": "CHANGES_REQUESTED",
            "user": {"login": "autop-reviewer[bot]"},
        }
    ]
    api.fake.comments[("acme/app", 12)] = [
        {
            "id": 9001,
            "node_id": "IC_kw9001",
            "user": {"login": "autop-coder[bot]"},
            "body": "<!-- autop -->\nNO_CHANGE:\nreason: The spec pins the loop; "
            f"see FR-2 (token {SECRET}).",
        }
    ]
    return World(api)


def _send(api, event, payload):
    body = {"repository": REPO, "sender": {"login": "bob", "type": "User"}, **payload}
    r = api.webhook("atc", event, body)
    assert r.status_code == 200, r.text


def _bot_round(world, api):
    _send(
        api,
        "pull_request_review",
        {
            "action": "submitted",
            "review": {
                "id": 77,
                "state": "changes_requested",
                "body": BOT_FINDING,
                "user": {"login": "autop-reviewer[bot]", "type": "Bot"},
            },
            "pull_request": {
                "number": 12,
                "state": "open",
                "draft": False,
                "labels": [{"name": "autop"}],
                "head": {
                    "sha": SHA,
                    "ref": "feat/issue-7",
                    "repo": {"full_name": "acme/app"},
                },
                "base": {"ref": "main"},
            },
        },
    )
    job = world.runner.claim().json()["job"]
    assert job["kind"] == "address_review" and job["packet"]["source"] == "bot"
    return job


def _reply(effect="reply"):
    return {
        "run": run(True),
        "sha": SHA,
        "consumed": True,
        "remote_head_before": SHA,
        "remote_head_after": SHA,
        "completion": {"effect": effect, "reply_id": "IC_kw9001"},
    }


def test_s1_2_a_bot_no_change_reply_plans_one_arbitration(ready, api):
    job = _bot_round(ready, api)
    r = ready.report(job, _reply())
    assert r.json()["job_state"] == "succeeded"
    key = consumed_key("acme/app", 12, 77)
    with api.db.transaction() as conn:
        assert counters.evidence(conn, ready.workspace_id, ready.project, key) == {
            "consumed": True
        }
    (action,) = _actions(api, job["job_id"], "enqueue")
    payload = action["payload"]
    assert payload["stage"] == "pr_review" and payload["head_sha"] == SHA
    assert payload["review_id"] == 77 and payload["reply_id"] == "IC_kw9001"
    assert payload["reply_kind"] == "issue"
    assert payload["findings"] == job["packet"]["feedback"]


def test_s1_2_a_pushed_round_plans_none(ready, api):
    job = _bot_round(ready, api)
    ready.report(job, _reply("pushed"))
    assert _actions(api, job["job_id"], "enqueue") == []


def test_s1_2_a_human_round_plans_none(ready, api):
    api.fake.issue_comment_by_id[("acme/app", 70)] = {
        "id": 70,
        "body": "please rename x",
        "user": {"login": "bob"},
        "issue_url": "https://api.github.test/repos/acme/app/issues/12",
    }
    _send(
        api,
        "issue_comment",
        {
            "action": "created",
            "issue": {
                "number": 12,
                "pull_request": {},
                "labels": [{"name": "autop"}],
                "state": "open",
            },
            "comment": {
                "id": 70,
                "body": "please rename x",
                "user": {"login": "bob"},
                "author_association": "MEMBER",
            },
        },
    )
    job = ready.runner.claim().json()["job"]
    assert job["kind"] == "address_review" and job["packet"]["source"] != "bot"
    ready.report(job, _reply())
    assert _actions(api, job["job_id"], "enqueue") == []


def test_s1_3_the_enqueue_creates_the_arbitration_job(ready, api):
    job = _bot_round(ready, api)
    ready.report(job, _reply())
    ready.run_actions()
    (arb,) = _arbitrations(api)
    packet = arb["packet"]
    fp = arbitration.fingerprint(BOT_FINDING)
    assert arb["state"] == "queued" and arb["mutating"] is False
    assert arb["runtime"] == packet["route"]["full"].get("provider")
    assert arb["idempotency_key"] == f"review_arbitration:{APP['id']}#12@{SHA}:{fp}"
    assert packet["pr"] == {
        "number": 12,
        "head_sha": SHA,
        "branch": "feat/issue-7",
        "base": "main",
    }
    assert packet["stage"] == "pr_review" and packet["review_id"] == 77
    assert packet["findings"] == [{"id": "F1", "text": BOT_FINDING}]
    assert packet["decline"]["source"] == "no_change_reply"
    assert packet["decline"]["reason"].startswith("The spec pins the loop")
    assert SECRET not in packet["decline"]["reason"]
    assert "[redacted]" in packet["decline"]["reason"]
    assert packet["files"] == ["app.py"] and packet["focus_files"] == ["app.py"]
    assert packet["limits"] and "anchors" in packet and "prompt_append" in packet
    assert packet["min_protocol"] == 22


def test_s1_2_a_nonblocking_bot_round_plans_none(ready, api):
    # An unparsed NIT line forwards the whole body, which still blocks nothing.
    body = "- [SHOULD] app.py:7: name the loop\n- ***[NIT]** app.py:8: a typo"
    api.fake.reviews[("acme/app", 12)][0]["body"] = body
    job = _bot_round(ready, api)
    assert job["packet"]["feedback"] == body
    r = ready.report(job, _reply())
    assert r.json()["job_state"] == "succeeded"
    assert _actions(api, job["job_id"], "enqueue") == []


def test_s1_3_a_no_change_reason_is_bounded_in_bytes(ready, api):
    api.fake.comments[("acme/app", 12)][0]["body"] = (
        f"<!-- autop -->\nNO_CHANGE:\nreason: {WIDE}"
    )
    job = _bot_round(ready, api)
    ready.report(job, _reply())
    ready.run_actions()
    (arb,) = _arbitrations(api)
    reason = arb["packet"]["decline"]["reason"]
    assert reason.startswith("éé")
    assert len(reason.encode("utf-8")) <= DECLINE_MAX_BYTES


def test_s1_3_an_untrusted_reply_is_no_rationale(ready, api):
    api.fake.comments[("acme/app", 12)][0]["user"] = {"login": "mallory"}
    with pytest.raises(Rejected, match="no trusted decline rationale"):
        _build(
            api,
            ready,
            repo_id=APP["id"],
            stage="pr_review",
            reply_id="9001",
            reply_kind="issue",
        )


def test_s1_3_a_reply_on_another_pr_is_no_rationale(ready, api):
    api.fake.comments[("acme/app", 13)] = api.fake.comments.pop(("acme/app", 12))
    with pytest.raises(Rejected, match="no trusted decline rationale"):
        _build(
            api,
            ready,
            repo_id=APP["id"],
            stage="pr_review",
            reply_id="9001",
            reply_kind="issue",
        )


# ── S1.4 / S1.5 (builder refusals) ───────────────────────────────────────────


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        ({"head": MOVED}, "PR head moved past the disputed head"),
        ({"state": "closed"}, "PR #12 is not open — no verdict"),
        ({"labels": ["needs-human"]}, r"automation hold \(needs-human\)"),
        ({"fork": True}, "the PR head lives in a fork"),
    ],
)
def test_s1_4_the_builder_refuses(pre, api, change, reason):
    _coder_decline(api)
    pull = api.fake.pulls[("acme/app", 12)]
    if "head" in change:
        pull["head"]["sha"] = change["head"]
    if "state" in change:
        pull["state"] = change["state"]
    if "labels" in change:
        pull["labels"] = [{"name": n} for n in change["labels"]]
    if "fork" in change:
        pull["head"]["repo"] = {"full_name": "mallory/app"}
    with pytest.raises(Rejected, match=reason):
        _build(api, pre)
    assert _enqueue(api, pre) is None and _arbitrations(api) == []


def test_s1_5_ruled_findings_are_excluded(pre, api):
    _coder_decline(api)
    first = TWO.splitlines()[0]
    api.db.execute(
        "INSERT INTO retry_state (workspace_id, scope, state_key, attempts, evidence) "
        "VALUES (%s, %s, %s, 1, %s)",
        (
            pre.who.workspace_id,
            pre.project,
            KEY,
            f'{{"head": "{SHA}", "rulings": {{"{arbitration.fingerprint(first)}": '
            '{"ruling": "UPHOLD"}}}',
        ),
    )
    built = _build(api, pre)
    assert [f["text"] for f in built.packet["findings"]] == [TWO.splitlines()[1]]
    with pytest.raises(Rejected, match="every disputed finding already ruled"):
        _build(api, pre, findings=first)


def _rule(api, world, *texts):
    rulings = {arbitration.fingerprint(t): {"ruling": "UPHOLD"} for t in texts}
    api.db.execute(
        "INSERT INTO retry_state (workspace_id, scope, state_key, attempts, evidence) "
        "VALUES (%s, %s, %s, 1, %s::jsonb) ON CONFLICT DO NOTHING",
        (
            world.who.workspace_id,
            world.project,
            KEY,
            json.dumps({"head": SHA, "rulings": rulings}),
        ),
    )


def test_s1_3_long_feedback_keeps_every_finding(pre, api, statuses):
    long = "\n".join(
        f"- [BLOCKING] f{n}.py:{n}: " + chr(ord("a") + n) * 1_800 for n in range(4)
    )
    job = pre.job("pre_review")
    pre.complete(job, _declined(long))
    (action,) = _actions(api, job["job_id"], "enqueue")
    assert action["payload"]["findings"] == long
    _coder_decline(api)
    built = _build(api, pre, findings=action["payload"]["findings"])
    assert [f["id"] for f in built.packet["findings"]] == ["F1", "F2", "F3", "F4"]
    for line, f in zip(long.splitlines(), built.packet["findings"], strict=True):
        assert f["text"] == line


def test_s1_5_redacted_and_clipped_findings_keep_their_identity(pre, api):
    _coder_decline(api)
    leak = f"- [BLOCKING] app.py:3: leaks {SECRET}"
    huge = "- [BLOCKING] b.py:1: " + "y" * 5_000 + f" {SECRET}"
    built = _build(api, pre, findings=f"{leak}\n{huge}")
    texts = [f["text"] for f in built.packet["findings"]]
    assert SECRET not in texts[0] and "[redacted]" in texts[0]
    assert len(texts[1].encode()) <= arbitration.FINDING_MAX_BYTES
    assert "truncated by the receiver" in texts[1]
    # The packet text is the finding's identity: evidence keyed by it
    # excludes the raw declined line from a later dispute at the head.
    for raw, text in zip((leak, huge), texts, strict=True):
        assert arbitration.fingerprint(text) == arbitration.fingerprint(raw)
        assert arbitration.bounded(text) == text
    _rule(api, pre, *texts)
    with pytest.raises(Rejected, match="every disputed finding already ruled"):
        _build(api, pre, findings=f"{leak}\n{huge}")


def test_s1_5_a_ruling_after_the_build_is_excluded_at_creation(pre, api):
    """FR-004: a build that read no rulings, delayed past another
    arbitration's ruling, re-reads them under the creating lock."""
    _coder_decline(api)
    one, two = TWO.splitlines()
    first = _enqueue(api, pre, findings=one)
    stale_one, stale_both = _build(api, pre, findings=one), _build(api, pre)
    assert stale_both.packet["focus_files"] == ["app.py"]
    # The first arbitration records F1's ruling and ends.
    api.db.execute(
        "UPDATE retry_state SET evidence = %s::jsonb WHERE state_key = %s",
        (
            json.dumps(
                {"head": SHA, "rulings": {arbitration.fingerprint(one): {"r": "U"}}}
            ),
            KEY,
        ),
    )
    api.db.execute("UPDATE jobs SET state = 'succeeded' WHERE id = %s", (first,))
    svc, project = api.app.state.services, _project(api, pre)
    with pytest.raises(Rejected, match="every disputed finding already ruled"):
        followups.create(svc, project, stale_one)
    created = followups.create(svc, project, stale_both)
    assert created.state == "queued"
    assert [f["text"] for f in created.packet["findings"]] == [two]
    assert created.packet["focus_files"] == []
    fresh = _build(api, pre)
    assert created.idempotency_key == fresh.idempotency_key
    assert created.packet["findings"] == fresh.packet["findings"]
    assert _arb_counter(api, pre.project)[0] == 2


# ── S1.6 / S1.7 (gate) ───────────────────────────────────────────────────────


def _escalations(api, policy):
    with api.db.transaction() as conn:
        return conn.execute(
            "SELECT payload FROM plane_actions WHERE kind = 'escalate' "
            "AND payload->>'policy_id' = %s",
            (policy,),
        ).fetchall()


def _arb_counter(api, project):
    with api.db.transaction() as conn:
        row = conn.execute(
            "SELECT attempts, evidence FROM retry_state WHERE scope = %s "
            "AND state_key = %s",
            (project, KEY),
        ).fetchone()
    return (int(row["attempts"]), dict(row["evidence"])) if row else (0, {})


def test_s1_6_the_third_arbitration_on_a_head_needs_a_human(pre, api):
    _coder_decline(api)
    for findings in ("- [BLOCKING] one", "- [BLOCKING] two"):
        job_id = _enqueue(api, pre, findings=findings)
        api.db.execute("UPDATE jobs SET state = 'succeeded' WHERE id = %s", (job_id,))
    assert _arb_counter(api, pre.project)[0] == 2
    third = _enqueue(api, pre, findings="- [BLOCKING] three")
    assert _row(api, third) == {"state": "needs_human", "note": arbitration.CAP_NOTE}
    (esc,) = _escalations(api, arbitration.CAP_POLICY)
    assert esc["payload"]["designated_reviewer"] is True
    # A new head resets the counter and the evidence before counting.
    api.fake.pulls[("acme/app", 12)]["head"]["sha"] = MOVED
    moved = _enqueue(api, pre, head_sha=MOVED, findings="- [BLOCKING] three")
    assert _row(api, moved)["state"] == "queued"
    assert _arb_counter(api, pre.project) == (1, {"head": MOVED, "rulings": {}})


def test_a_finding_set_already_built_on_the_head_is_not_charged_again(pre, api):
    _coder_decline(api)
    first = _enqueue(api, pre)
    api.db.execute("UPDATE jobs SET state = 'failed' WHERE id = %s", (first,))
    assert _enqueue(api, pre) == first
    assert _arb_counter(api, pre.project)[0] == 1


def test_s1_7_one_live_arbitration_per_head(pre, api):
    _coder_decline(api)
    live = _enqueue(api, pre)
    assert _row(api, live)["state"] == "queued"
    second = _enqueue(api, pre, findings="- [BLOCKING] another")
    assert _row(api, second) == {"state": "skipped", "note": arbitration.PENDING_NOTE}
    r = pre.who.post(
        pre.who.ws(f"/projects/{pre.project}/jobs"),
        json={"kind": "pre_review", "repo_id": PRE_APP["id"], "pr": 12},
    )
    assert (r.json()["state"], r.json()["note"]) == (
        "skipped",
        arbitration.PRE_REVIEW_PENDING_NOTE,
    )
    api.fake.pulls[("acme/app", 12)]["head"]["sha"] = MOVED
    r = pre.who.post(
        pre.who.ws(f"/projects/{pre.project}/jobs"),
        json={"kind": "pre_review", "repo_id": PRE_APP["id"], "pr": 12},
    )
    assert r.json()["state"] == "queued"


def test_a_set_skipped_behind_a_live_arbitration_is_built_once_it_ends(pre, api):
    _coder_decline(api)
    first = _enqueue(api, pre)
    skipped = _enqueue(api, pre, findings="- [BLOCKING] another")
    assert _row(api, skipped) == {"state": "skipped", "note": arbitration.PENDING_NOTE}
    # Still skipped (and not charged) while the first one is live.
    assert _enqueue(api, pre, findings="- [BLOCKING] another") == skipped
    assert _arb_counter(api, pre.project)[0] == 1
    api.db.execute("UPDATE jobs SET state = 'succeeded' WHERE id = %s", (first,))
    resubmitted = _enqueue(api, pre, findings="- [BLOCKING] another")
    assert resubmitted != skipped
    assert _row(api, resubmitted)["state"] == "queued"
    assert _row(api, skipped) == {"state": "skipped", "note": arbitration.PENDING_NOTE}
    assert _arb_counter(api, pre.project)[0] == 2
    # F045-3 still holds for the set that ran.
    api.db.execute("UPDATE jobs SET state = 'failed' WHERE id = %s", (resubmitted,))
    assert _enqueue(api, pre, findings="- [BLOCKING] another") == resubmitted
    assert _arb_counter(api, pre.project)[0] == 2


# ── S1.8 (too many findings)─────────────────────────────────────────────────

ELEVEN = "\n".join(f"- [BLOCKING] finding number {n}" for n in range(11))


def test_s1_8_a_pre_review_dispute_over_ten_findings_needs_a_human(pre, api, statuses):
    job = pre.job("pre_review")
    r = pre.complete(job, _declined(ELEVEN))
    assert r.json()["job_state"] == "needs_human"
    assert _job_row(api, job["job_id"])["note"] == arbitration.TOO_MANY_NOTE
    assert _actions(api, job["job_id"], "enqueue") == []
    (esc,) = _actions(api, job["job_id"], "escalate")
    assert esc["payload"]["policy_id"] == arbitration.TOO_MANY_POLICY
    assert esc["payload"]["designated_reviewer"] is True


# Constitution IV: parsed and unparsed BLOCKING lines are each a finding.
MIXED_ELEVEN = "\n".join(
    f"- [BLOCKING] parsed {n}" if n % 2 else f"- ***[BLOCKING]** unparsed {n}"
    for n in range(11)
)


def test_s1_8_a_mixed_format_pre_review_dispute_counts_every_line(pre, api, statuses):
    job = pre.job("pre_review")
    r = pre.complete(job, _declined(MIXED_ELEVEN))
    assert r.json()["job_state"] == "needs_human"
    assert _job_row(api, job["job_id"])["note"] == arbitration.TOO_MANY_NOTE
    assert _actions(api, job["job_id"], "enqueue") == []
    (esc,) = _actions(api, job["job_id"], "escalate")
    assert esc["payload"]["policy_id"] == arbitration.TOO_MANY_POLICY


def test_s1_1_a_mixed_format_pre_review_trigger_keeps_unparsed_lines(
    pre, api, statuses
):
    body = TWO + "\n- ***[BLOCKING]** b.py:4: unparsed\n- [NIT] a typo"
    _coder_decline(api)
    job = pre.job("pre_review")
    pre.complete(job, _declined(body))
    (action,) = _actions(api, job["job_id"], "enqueue")
    findings = action["payload"]["findings"]
    assert findings == TWO + "\n- ***[BLOCKING]** b.py:4: unparsed"
    actions.run_due(api.app.state.services)
    (arb,) = _arbitrations(api)
    texts = [f["text"] for f in arb["packet"]["findings"]]
    assert texts == [*TWO.splitlines(), "- ***[BLOCKING]** b.py:4: unparsed"]


def test_s1_8_a_mixed_format_address_review_dispute_counts_every_line(ready, api):
    api.fake.reviews[("acme/app", 12)][0]["body"] = MIXED_ELEVEN
    job = _bot_round(ready, api)
    r = ready.report(job, _reply())
    assert r.json()["job_state"] == "needs_human"
    assert _actions(api, job["job_id"], "enqueue") == []
    (esc,) = _actions(api, job["job_id"], "escalate")
    assert esc["payload"]["policy_id"] == arbitration.TOO_MANY_POLICY


def test_mixed_and_multiple_unparsed_lines_are_each_a_finding():
    mixed = "- [BLOCKING] a.py:1: parsed\n- ***[BLOCKING]** b.py:2: unparsed"
    assert [f["text"] for f in arbitration.findings_of(mixed)] == [
        "- [BLOCKING] a.py:1: parsed",
        "- ***[BLOCKING]** b.py:2: unparsed",
    ]
    unparsed = "\n".join(f"{n + 1}. **[BLOCKING]** issue {n}" for n in range(11))
    assert len(arbitration.findings_of(unparsed)) == 11
    assert arbitration.too_many(unparsed) and arbitration.too_many(MIXED_ELEVEN)
    bare = "[BLOCKING] first\n[BLOCKING] second\n[SHOULD] third"
    assert [f["text"] for f in arbitration.findings_of(bare)] == [
        "[BLOCKING] first",
        "[BLOCKING] second",
    ]
    assert arbitration.findings_of("[SHOULD] a\n**[NIT]** b") == []
    for md in (mixed, unparsed, bare, TWO, "free-form request"):
        again = arbitration.findings_of(arbitration.blocking_text(md))
        assert again == arbitration.findings_of(md)


def test_s1_8_long_findings_alike_up_to_the_bound_still_count(ready, api):
    prefix = "- [BLOCKING] app.py:1: " + "x" * (2 * arbitration.FINDING_MAX_BYTES)
    body = "\n".join(f"{prefix} {n}" for n in range(11))
    api.fake.reviews[("acme/app", 12)][0]["body"] = body
    job = _bot_round(ready, api)
    r = ready.report(job, _reply())
    assert r.json()["job_state"] == "needs_human"
    assert _actions(api, job["job_id"], "enqueue") == []
    (esc,) = _actions(api, job["job_id"], "escalate")
    assert esc["payload"]["policy_id"] == arbitration.TOO_MANY_POLICY


def test_s1_8_an_address_review_dispute_over_ten_findings_needs_a_human(ready, api):
    api.fake.reviews[("acme/app", 12)][0]["body"] = ELEVEN
    job = _bot_round(ready, api)
    r = ready.report(job, _reply())
    assert r.json()["job_state"] == "needs_human"
    assert ready.state(job["job_id"])["note"] == arbitration.TOO_MANY_NOTE
    assert _actions(api, job["job_id"], "enqueue") == []
    (esc,) = _actions(api, job["job_id"], "escalate")
    assert esc["payload"]["policy_id"] == arbitration.TOO_MANY_POLICY


def test_too_many_counts_distinct_fingerprints():
    assert not arbitration.too_many(ELEVEN.split("\n", 1)[1])
    assert arbitration.too_many(ELEVEN)
    assert not arbitration.too_many("\n".join([ELEVEN.splitlines()[0]] * 11))


def test_long_findings_differing_past_the_limit_stay_distinct():
    # FR-007: eleven findings sharing a prefix longer than the bound are
    # eleven findings, not one.
    prefix = "- [BLOCKING] app.py:1: " + "x" * (2 * arbitration.FINDING_MAX_BYTES)
    md = "\n".join(f"{prefix} variant {n}" for n in range(11))
    findings = arbitration.findings_of(md)
    assert len({f["fp"] for f in findings}) == 11
    assert arbitration.too_many(md)
    for f in findings:
        assert len(f["text"].encode()) <= arbitration.FINDING_MAX_BYTES
        assert arbitration.bounded(f["text"]) == f["text"]
        assert arbitration.fingerprint(f["text"]) == f["fp"]


# ── S1.9 (protocol) ──────────────────────────────────────────────────────────


def test_s1_9_only_a_protocol_22_runner_is_offered_the_job(pre, api):
    _coder_decline(api)
    job_id = _enqueue(api, pre)
    assert pre.runner.claim(protocol_max=21).json()["job"] is None
    claimed = pre.runner.claim(protocol_max=22).json()["job"]
    assert claimed["job_id"] == job_id and claimed["kind"] == arbitration.KIND


# ── parsers ──────────────────────────────────────────────────────────────────


def test_findings_and_reason_parsers():
    from atc.flows import rubric

    assert rubric.address_review_no_change_reason("NO_CHANGE:\nreason: r") == "r"
    assert rubric.address_review_no_change_reason("NO_CHANGE:\nreason:  ") is None
    assert rubric.address_review_no_change_reason("NO_CHANGE:\nwhy") is None
    assert (
        rubric.address_review_no_change_reason("```\nNO_CHANGE:\nreason: r\n```")
        is None
    )
    assert arbitration.findings_of(NONBLOCKING) == []
    assert arbitration.findings_of("- [SHOULD] a\n- ***[NIT]** b") == []
    (unparsed,) = arbitration.findings_of("- ***[BLOCKING]** a\n- [NIT] b")
    assert unparsed["text"].startswith("- ***[BLOCKING]** a")
    (only,) = arbitration.findings_of("free-form request to rename x")
    assert only["id"] == "F1" and only["text"] == "free-form request to rename x"
    assert arbitration.fingerprint("- [BLOCKING]  Fix  X") == arbitration.fingerprint(
        "fix x"
    )
    findings = arbitration.findings_of(TWO + "\n- [BLOCKING] app.py:9: again")
    assert arbitration.focus_paths(findings, ["app.py", "b.py"]) == ["app.py"]
    (url,) = arbitration.findings_of("- [BLOCKING] calls http://h:80; see b.py:4")
    assert arbitration.focus_paths([url], ["b.py"]) == ["b.py"]
    (both,) = arbitration.findings_of("- [BLOCKING] api.py:4 and db.py:7 disagree")
    assert arbitration.focus_paths([both], ["db.py", "api.py"]) == ["api.py", "db.py"]
    (spaced,) = arbitration.findings_of(
        '- [BLOCKING] `src/my file.py:7` vs "a b.py":2, `c d.py`:3, "e f.py:4"'
    )
    assert arbitration.focus_paths(
        [spaced], ["e f.py", "c d.py", "a b.py", "src/my file.py", "file.py"]
    ) == ["src/my file.py", "a b.py", "c d.py", "e f.py"]
    (span,) = arbitration.findings_of("- [BLOCKING] run `pytest app.py:4` again")
    assert arbitration.focus_paths([span], ["app.py"]) == ["app.py"]
    assert len(arbitration.findings_of("- [BLOCKING] x\n- [BLOCKING]  X")) == 1
    (leak,) = arbitration.findings_of(f"- [BLOCKING] leaks {SECRET}")
    assert SECRET not in leak["text"] and "[redacted]" in leak["text"]
