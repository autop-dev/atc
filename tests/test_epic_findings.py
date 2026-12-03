"""Structured epic-finalize findings (control spec 060 US1)."""

from __future__ import annotations

import copy
import re

import pytest
from psycopg.types.json import Jsonb

from atc import actions as executor
from atc.flows import epic_findings, findings_gate
from atc.flows.epic_findings import MAX_FINDING_ROUNDS
from atc.store import counters
from tests.conftest import requires_db
from tests.world import APP, SHA, World, run

WEB = {
    "id": 8803,
    "full_name": "acme/web",
    "private": True,
    "node_id": "R_web",
}
OTHER = {
    "id": 8804,
    "full_name": "acme/other",
    "private": True,
    "node_id": "R_other",
}
EPIC = "acme/app#40"
BRANCH = "epic/x"
FINGERPRINT_EXAMPLE = "9baa6e7ca286e2fa"
SECRET = "ghp_" + "s" * 24


def finding(repo: str = "acme/app", key: str = "broken-route", **over):
    value = {
        "repo": repo,
        "key": key,
        "title": "A route is broken",
        "problem": "The route returns the wrong response.",
        "evidence": "The integration test reproduces the wrong response.",
        "repairs": "the route implementation",
    }
    value.update(over)
    value.setdefault("fingerprint", epic_findings.fingerprint(EPIC, repo, key))
    return value


def document(*items):
    return {"version": 1, "findings": list(items)}


def config_with_limits(**limits):
    return {"limits": limits}


def _oversized_document():
    items = []
    for number in range(10):
        key = f"broken-route-{number}"
        items.append(
            finding(
                key=key,
                problem="p" * 2_000,
                evidence="e" * 2_000,
                fingerprint=epic_findings.fingerprint(EPIC, "acme/app", key),
            )
        )
    return document(*items)


BAD_CASES = [
    ([], "not a findings document"),
    ({"version": 2, "findings": [finding()]}, "unsupported version"),
    (document(*[finding() for _ in range(11)]), "findings must be a list of 1 to 10"),
    (
        document({k: v for k, v in finding().items() if k != "title"}),
        "finding 1 does not have exactly " + str(sorted(epic_findings.FIELDS)),
    ),
    (
        document(finding(problem="")),
        "finding 1 has an empty or non-text field",
    ),
    (
        document(finding(repo="acme/elsewhere")),
        "finding 1 targets a repository outside the release set",
    ),
    (document(finding(key="Not-Kebab")), "finding 1 has an invalid key"),
    (
        document(finding(title="x" * 121)),
        "finding 1 exceeds a field cap",
    ),
    (
        document(finding(fingerprint="0000000000000000")),
        "finding 1 has a foreign fingerprint",
    ),
    (
        document(finding(), finding(title="Different title")),
        "finding 2 repeats a fingerprint with different content",
    ),
    (_oversized_document(), "the findings exceed 32768 bytes"),
]


@pytest.mark.parametrize(("value", "reason"), BAD_CASES)
def test_validation_table(value, reason):
    with pytest.raises(epic_findings.Invalid, match=f"^{re.escape(reason)}$"):
        epic_findings.validate(value, EPIC, {"acme/app": (APP["id"], "acme/app")})


def test_size_limit_applies_before_duplicate_collapse():
    duplicate = finding(problem="p" * 2_000, evidence="e" * 2_000)
    value = document(*[duplicate.copy() for _ in range(10)])

    with pytest.raises(
        epic_findings.Invalid, match=r"^the findings exceed 32768 bytes$"
    ):
        epic_findings.validate(value, EPIC, {"acme/app": (APP["id"], "acme/app")})


def test_fingerprint_example_literal():
    assert (
        epic_findings.fingerprint(
            "example-shop/shop-api#422",
            "example-shop/shop-web",
            "booking-fallback-operation-id",
        )
        == FINGERPRINT_EXAMPLE
    )


def _prepare(world: World, api, release_repos=("acme/app", "acme/web")):
    api.fake.issues[("acme/app", 40)] = {
        "number": 40,
        "body": f"Integration branch: `{BRANCH}`",
        "state": "open",
        "labels": [{"name": "epic"}, {"name": "P1"}],
    }
    api.fake.branches.add(("acme/app", BRANCH))
    created = world.create("epic_finalize", issue=40)
    api.db.execute(
        "UPDATE jobs SET packet = packet || %s WHERE id = %s",
        (Jsonb({"release_repos": list(release_repos)}), created["id"]),
    )
    job = world.runner.claim().json()["job"]
    assert job and job["job_id"] == created["id"]
    return job


def _record(world: World, ref: str = EPIC):
    with world.api.db.transaction() as conn:
        return counters.evidence(
            conn,
            world.workspace_id,
            world.project,
            epic_findings.record_key(ref),
        )


@requires_db
def test_a_findings_report_refunds_and_plans_filings(api):
    world = World(api, extra_repos=(WEB,))
    job = _prepare(world, api)
    first = finding(problem=f"The route exposed {SECRET} in its response.")
    second = finding(
        "acme/web",
        "missing-header",
        title="The web response omits a header",
        repairs="the response adapter",
    )

    response = world.report(
        job,
        {"run": run(True, subtype="epic_findings"), "findings": [first, second]},
    )
    assert response.json()["job_state"] == "succeeded"
    assert world.state(job["job_id"])["note"].startswith("blocked by 2 finding(s)")
    assert world.counter("epicfinal:acme/app#40") == 0
    assert world.counter("epicfindings-rounds:acme/app#40") == 1

    # The report's background outbox run executes US2's filing at once, which
    # writes the issue number; what this settle owns is the rest of the entry.
    entries = _record(world)["findings"]
    assert {
        fp: {k: v for k, v in e.items() if k != "issue"} for fp, e in entries.items()
    } == {
        first["fingerprint"]: {"repo": "acme/app", "title": first["title"], "round": 1},
        second["fingerprint"]: {
            "repo": "acme/web",
            "title": second["title"],
            "round": 1,
        },
    }
    assert all(
        e["issue"] is None or isinstance(e["issue"], int) for e in entries.values()
    )
    actions = world.actions(job["job_id"])
    filings = [a for a in actions if a["kind"] == epic_findings.ACTION]
    assert len(filings) == 2
    assert {a["group_key"] for a in filings} == {
        f"epic-finding:{world.project}:{first['fingerprint']}",
        f"epic-finding:{world.project}:{second['fingerprint']}",
    }
    for action in filings:
        assert action["dedup_key"] == action["group_key"]
        assert action["payload"]["epic"] == EPIC
        assert action["payload"]["epic_repo_id"] == APP["id"]
        assert action["payload"]["epic_number"] == 40
        assert action["payload"]["integration_branch"] == BRANCH
        assert action["payload"]["finalize_repo"] == "acme/app"
        assert action["payload"]["round"] == 1
        assert action["payload"]["job"] == job["job_id"]
        assert SECRET not in str(action["payload"])
    assert any("[redacted]" in action["payload"]["problem"] for action in filings)
    (comment,) = [a for a in actions if a["kind"] == "comment"]
    assert comment["repo_id"] == APP["id"] and comment["number"] == 40
    assert "findings round 1 of 10" in comment["payload"]["body"]
    assert "`acme/app` — A route is broken" in comment["payload"]["body"]
    assert "`acme/web` — The web response omits a header" in comment["payload"]["body"]


@pytest.mark.parametrize("target", ["acme/other", "acme/unknown"])
@requires_db
def test_a_finding_outside_the_release_set_rejects_the_report(api, target):
    world = World(api, extra_repos=(WEB, OTHER))
    job = _prepare(world, api)
    response = world.report(
        job,
        {
            "run": run(True, subtype="epic_findings"),
            "findings": [finding(target)],
        },
    )
    assert response.json()["job_state"] == "failed"
    state = world.state(job["job_id"])
    assert state["note"] == (
        "findings report rejected: finding 1 targets a repository outside the "
        "release set"
    )
    assert world.counter("epicfinal:acme/app#40") == 1
    assert world.counter("epicfindings-rounds:acme/app#40") == 0
    assert _record(world) == {}
    assert world.actions(job["job_id"]) == []
    with api.db.transaction() as conn:
        evidence = counters.evidence(
            conn, world.workspace_id, world.project, "epicfinal:acme/app#40"
        )
    assert evidence["last_failure"] == state["note"]


@requires_db
def test_a_malformed_report_is_rejected_with_its_first_violation(api):
    world = World(api, extra_repos=(WEB,))
    job = _prepare(world, api)
    malformed = finding(key="Not-Kebab", fingerprint="wrong")
    world.report(
        job,
        {"run": run(True, subtype="epic_findings"), "findings": [malformed]},
    )
    assert world.state(job["job_id"])["note"] == (
        "findings report rejected: finding 1 has an invalid key"
    )
    assert world.counter("epicfinal:acme/app#40") == 1
    assert world.counter("epicfindings-rounds:acme/app#40") == 0


@requires_db
def test_the_round_past_the_cap_escalates_and_files_nothing(api):
    world = World(api, extra_repos=(WEB,))
    with api.db.transaction() as conn:
        for _ in range(MAX_FINDING_ROUNDS):
            counters.bump(
                conn,
                world.workspace_id,
                world.project,
                "epicfindings-rounds:acme/app#40",
            )
    job = _prepare(world, api)
    report = [finding(), finding("acme/web", "second-defect")]
    response = world.report(
        job,
        {"run": run(True, subtype="epic_findings"), "findings": report},
    )
    assert response.json()["job_state"] == "needs_human"
    assert world.counter("epicfinal:acme/app#40") == 0
    assert world.counter("epicfindings-rounds:acme/app#40") == MAX_FINDING_ROUNDS + 1
    assert _record(world) == {}
    (action,) = world.actions(job["job_id"])
    assert action["kind"] == "escalate"
    assert action["repo_id"] == APP["id"] and action["number"] == 40
    assert action["payload"]["policy_id"] == "epic-findings-round-cap"
    reason = action["payload"]["reason"]
    assert f"{MAX_FINDING_ROUNDS + 1}th time" in reason and "not filed" in reason
    assert "`acme/app` — A route is broken" in reason
    assert "`acme/web` — A route is broken" in reason


@requires_db
def test_a_configured_round_cap_governs_findings(api):
    world = World(
        api,
        config_with_limits(epic_finding_rounds=2),
        extra_repos=(WEB,),
    )
    with api.db.transaction() as conn:
        counters.bump(
            conn,
            world.workspace_id,
            world.project,
            "epicfindings-rounds:acme/app#40",
        )

    second_round = _prepare(world, api)
    response = world.report(
        second_round,
        {"run": run(True, subtype="epic_findings"), "findings": [finding()]},
    )
    assert response.json()["job_state"] == "succeeded"
    comment = next(
        action
        for action in world.actions(second_round["job_id"])
        if action["kind"] == "comment"
    )
    assert "findings round 2 of 2" in comment["payload"]["body"]
    for entry in _record(world)["findings"].values():
        api.fake.issues[(entry["repo"], entry["issue"])]["state"] = "closed"

    third_round = _prepare(world, api)
    response = world.report(
        third_round,
        {
            "run": run(True, subtype="epic_findings"),
            "findings": [finding("acme/web", "third-round-defect")],
        },
    )
    assert response.json()["job_state"] == "needs_human"
    (escalation,) = world.actions(third_round["job_id"])
    assert escalation["kind"] == "escalate"
    assert "3rd time after 2 accepted rounds" in escalation["payload"]["reason"]


def test_the_comment_says_filing_not_filed():
    body = epic_findings.comment_body("acme/app", [finding()], 1, 10)
    assert "Autop is filing" in body and "once they are filed and closed" in body
    assert "Autop files each" not in body


def test_the_cap_text_lists_filed_and_unfiled_findings():
    record = {
        "findings": {
            "filed": {"repo": "acme/app", "title": "Filed", "issue": 91},
            "unfiled": {
                "repo": "acme/web",
                "title": "Waiting to file",
                "issue": None,
            },
        }
    }
    reason = epic_findings.cap_reason(record, [finding(key="new-defect")], 11, 10)
    assert "`acme/app#91` (filed)" in reason
    assert "`acme/web` — Waiting to file (not filed)" in reason
    assert "A route is broken (not filed; cap reached)" in reason
    assert "rounds of findings were already filed" not in reason


@requires_db
def test_clear_unfiled_keeps_filed_entries(api):
    world = World(api)
    ref = "acme/app#40"
    with api.db.transaction() as conn:
        counters.set_evidence(
            conn,
            world.workspace_id,
            world.project,
            epic_findings.record_key(ref),
            {
                "findings": {
                    "filed": {"repo": "acme/app", "issue": 91},
                    "unfiled": {"repo": "acme/app", "issue": None},
                }
            },
        )
        epic_findings.clear_unfiled(conn, world.workspace_id, world.project, ref)
    assert _record(world, ref) == {
        "findings": {"filed": {"repo": "acme/app", "issue": 91}}
    }


@requires_db
def test_a_repeat_of_unfiled_findings_is_not_counted_or_commented(api, monkeypatch):
    world = World(api, extra_repos=(WEB,))
    item = finding("acme/web", "repeat-unfiled")
    dedup = f"epic-finding:{world.project}:{item['fingerprint']}"

    def filing():
        (row,) = [a for a in world.actions() if a["dedup_key"] == dedup]
        return row

    first_job = _prepare(world, api)
    with monkeypatch.context() as paused:
        paused.setattr(executor, "run_due", lambda *_: 0)
        world.report(
            first_job,
            {"run": run(True, subtype="epic_findings"), "findings": [item]},
        )
    assert world.counter(epic_findings.rounds_key(EPIC)) == 1
    assert _record(world)["findings"][item["fingerprint"]]["issue"] is None
    first_action = filing()
    api.db.execute(
        "UPDATE projects SET status = 'paused', paused_reason = 'operator' "
        "WHERE workspace_id = %s AND id = %s",
        (world.workspace_id, world.project),
    )
    world.run_actions()
    assert filing()["state"] == "failed"
    api.db.execute(
        "UPDATE projects SET status = 'active', paused_reason = NULL "
        "WHERE workspace_id = %s AND id = %s",
        (world.workspace_id, world.project),
    )
    with api.db.transaction() as conn:
        conn.execute(
            "UPDATE jobs SET idempotency_key = idempotency_key || ':repeat' "
            "WHERE id = %s",
            (first_job["job_id"],),
        )
    second_job = _prepare(world, api)
    with monkeypatch.context() as paused:
        paused.setattr(executor, "run_due", lambda *_: 0)
        response = world.report(
            second_job,
            {"run": run(True, subtype="epic_findings"), "findings": [item]},
        )
    assert response.json()["job_state"] == "succeeded"
    assert world.counter(epic_findings.rounds_key(EPIC)) == 1
    assert "already reported" in world.state(second_job["job_id"])["note"]
    assert not any(a["kind"] == "comment" for a in world.actions(second_job["job_id"]))
    assert filing()["id"] == first_action["id"]
    assert filing()["state"] == "pending"


@pytest.mark.parametrize(
    ("number", "expected"),
    [
        (1, "1st"),
        (2, "2nd"),
        (3, "3rd"),
        (4, "4th"),
        (11, "11th"),
        (12, "12th"),
        (13, "13th"),
        (21, "21st"),
    ],
)
def test_ordinal(number, expected):
    assert epic_findings._ordinal(number) == expected


@requires_db
def test_removing_needs_human_resets_the_rounds_and_keeps_the_record(api):
    world = World(api)
    with api.db.transaction() as conn:
        counters.bump(conn, world.workspace_id, world.project, "epicfinal:acme/app#40")
        counters.bump(
            conn,
            world.workspace_id,
            world.project,
            "epicfindings-rounds:acme/app#40",
        )
        counters.set_evidence(
            conn,
            world.workspace_id,
            world.project,
            "epicfindings:acme/app#40",
            {"findings": {"fp": {"repo": "acme/app", "issue": 91}}},
        )
    api.fake.permissions[("acme/app", "bob")] = "write"
    response = api.webhook(
        "atc",
        "issues",
        {
            "repository": {**APP, "default_branch": "main"},
            "sender": {"login": "bob", "type": "User"},
            "action": "unlabeled",
            "label": {"name": "needs-human"},
            "issue": {
                "number": 40,
                "state": "open",
                "labels": [{"name": "epic"}, {"name": "P1"}],
                "body": "x",
            },
        },
    )
    assert response.status_code == 200
    assert world.counter("epicfinal:acme/app#40") == 0
    assert world.counter("epicfindings-rounds:acme/app#40") == 0
    assert _record(world) == {"findings": {"fp": {"repo": "acme/app", "issue": 91}}}


@pytest.mark.parametrize("case", ["other-subtype", "with-pr", "cancelled"])
@requires_db
def test_reports_without_the_subtype_or_with_a_pr_settle_as_today(api, case):
    world = World(api, extra_repos=(WEB,))
    job = _prepare(world, api)
    detail = {"findings": [finding()]}
    if case == "other-subtype":
        detail["run"] = run(True)
        expected = "succeeded"
    elif case == "with-pr":
        api.fake.add_pull("acme/app", 41, sha=SHA, ref=BRANCH, draft=True, labels=())
        detail.update(run=run(True, subtype="epic_findings"), pr=41, issue=40)
        expected = "succeeded"
    else:
        detail["run"] = run(False, subtype="cancelled")
        expected = "cancelled"
    response = world.report(job, detail)
    assert response.json()["job_state"] == expected
    assert not any(
        action["kind"] == epic_findings.ACTION
        for action in world.actions(job["job_id"])
    )
    assert _record(world) == {}
    expected_counter = 1 if case == "cancelled" else 0
    assert world.counter("epicfinal:acme/app#40") == expected_counter
    assert world.counter("epicfindings-rounds:acme/app#40") == 0


@requires_db
@pytest.mark.parametrize("previous_state", ["done", "failed", "skipped"])
def test_a_repeated_fingerprint_rearms_the_same_filing(
    api, monkeypatch, previous_state
):
    world = World(api, extra_repos=(WEB,))
    first_job = _prepare(world, api)
    item = finding("acme/web", "repeatable-defect")
    world.report(
        first_job,
        {"run": run(True, subtype="epic_findings"), "findings": [item]},
    )
    dedup = f"epic-finding:{world.project}:{item['fingerprint']}"

    def filing():
        (row,) = [a for a in world.actions() if a["dedup_key"] == dedup]
        return row

    def check_gate(refs, unfiled=0):
        states = {
            f"{repo}#{number}": issue["state"].upper()
            for (repo, number), issue in api.fake.issues.items()
        }
        assert findings_gate.refs_for(_record(world), "acme/web", states) == (
            refs,
            unfiled,
        )
        with api.db.transaction() as conn:
            planned = findings_gate.reconcile(
                conn,
                world.workspace_id,
                world.project,
                repo_id=WEB["id"],
                repo="acme/web",
                pr=57,
                epic=40,
                refs=refs,
                unfiled=unfiled,
                head=SHA,
            )
            assert findings_gate.pending(
                conn, world.workspace_id, world.project, "acme/web", 57
            ) is bool(refs or unfiled)
        assert planned[0].payload["state"] == (
            "pending" if refs or unfiled else "success"
        )

    first_action = filing()
    assert first_action["state"] == "done"
    first_number = _record(world)["findings"][item["fingerprint"]]["issue"]
    first_bug = api.fake.issues[("acme/web", first_number)]
    check_gate([f"acme/web#{first_number}"])
    first_bug["state"] = "closed"
    # Serve the same hydrated sub-issue listing GitHub returns.
    api.fake.subs[("acme/app", 40)] = [
        {**first_bug, "repository_url": "https://api.github.test/repos/acme/web"}
    ]
    check_gate([])
    with api.db.transaction() as conn:
        if previous_state != "done":
            conn.execute(
                "UPDATE plane_actions SET state = %s, attempts = 6 "
                "WHERE dedup_key = %s",
                (previous_state, dedup),
            )
        conn.execute(
            "UPDATE jobs SET idempotency_key = idempotency_key || ':round1' "
            "WHERE id = %s",
            (first_job["job_id"],),
        )

    second_job = _prepare(world, api)
    # Pause only execution: settlement must rearm a naturally completed row
    # and hold the recurrence before any successor can be filed.
    with monkeypatch.context() as paused:
        paused.setattr(executor, "run_due", lambda *_: 0)
        response = world.report(
            second_job,
            {"run": run(True, subtype="epic_findings"), "findings": [copy.copy(item)]},
        )
    assert response.json()["job_state"] == "succeeded"
    assert filing()["id"] == first_action["id"]
    assert filing()["state"] == "pending"
    assert filing()["attempts"] == (1 if previous_state == "failed" else 0)
    assert _record(world)["findings"][item["fingerprint"]] == {
        "repo": "acme/web",
        "title": item["title"],
        "round": 2,
        "issue": None,
    }
    check_gate([], unfiled=1)

    world.run_actions()
    assert filing()["state"] == "done"
    successor_number = _record(world)["findings"][item["fingerprint"]]["issue"]
    assert successor_number != first_number
    successor = api.fake.issues[("acme/web", successor_number)]
    assert f"Predecessor: acme/web#{first_number}" in successor["body"]
    assert first_bug["state"] == "closed" and successor["state"] == "open"
    assert {"id": successor["id"]} in api.fake.subs[("acme/app", 40)]
    assert {"id": successor["id"]} in api.fake.dependencies[("acme/app", 40)]
    check_gate([f"acme/web#{successor_number}"])
    world.run_actions()
    assert len(world.writes("create_issue")) == 2
    successor["state"] = "closed"
    check_gate([])
