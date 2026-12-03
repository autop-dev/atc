"""US2: guard-refused mutating work is parked before its ordinary settler."""

from __future__ import annotations

import concurrent.futures
import dataclasses
import threading
import time
import uuid
from types import SimpleNamespace

import pytest

from atc import actions, autop_blocker_task
from atc.db import Rejected
from atc.flows import autop_blocker, followups, outcomes, sweep
from atc.store import JobStore, WorkspaceStore, counters
from tests import factories as f
from tests.conftest import requires_db
from tests.world import APP, CONTROL, World, run

pytestmark = requires_db

BLOCKER = {
    "guard": "codex-git",
    "operation": "push origin main",
    "message": "autop: refusing push to protected branch",
    "count": 2,
    "gate": ".venv/bin/pytest -v",
}
SECOND_BLOCKER = {
    **BLOCKER,
    "guard": "codex-gh",
    "operation": "pr create",
    "message": "autop: refusing GitHub mutation",
}
KINDS = (
    "implement",
    "ci_fix",
    "conflict_fix",
    "address_review",
    "address_issue_comment",
    "apply_suggestion",
    "epic_finalize",
)
COUNTERS = {
    "ci_fix": "cifix:acme/app#12",
    "conflict_fix": "conflictfix:acme/app#12",
    "address_review": "review-human:acme/app#12",
    "address_issue_comment": "issuecomment:acme/app#12",
    "epic_finalize": "epicfinal:acme/app#12",
}
BLOCKER_ISSUE = 90


@pytest.fixture(autouse=True)
def outbox_held(monkeypatch):
    """Keep the report's and the delivery's outbox drain from running.

    The filing action is covered in `test_autop_blocker_task`. Left to run
    here it would file a blocker in the fake GitHub and bind the park to that
    number before a test binds it to `BLOCKER_ISSUE` through the same `bind`.
    """
    monkeypatch.setattr(actions, "run_due", lambda *_a, **_k: 0)


def _record(world: World, kind: str, *, target: str = "acme/app#12"):
    number = int(target.rpartition("#")[2])
    packet = {"repo": "acme/app", "route": {"full": {"max_turns": 10}}}
    if kind == "implement":
        packet["issue"] = {"number": number, "body": "work"}
        world.api.fake.issues.setdefault(
            ("acme/app", number),
            {"number": number, "state": "open", "body": "work", "labels": []},
        )
    elif kind in {"address_issue_comment", "epic_finalize"}:
        packet["issue"] = number
    else:
        packet["pr"] = {"number": number, "head_sha": "a" * 40}
        packet["head_sha"] = "a" * 40
    record = dataclasses.replace(
        f.job(world.project, repo_id=APP["id"]),
        kind=kind,
        target=target,
        packet=packet,
        runtime="claude",
    )
    return JobStore(world.api.db, world.workspace_id).create_job(record)


def _claim(world: World, kind: str, *, target: str = "acme/app#12"):
    record = _record(world, kind, target=target)
    claimed = world.runner.claim().json()["job"]
    assert claimed and claimed["job_id"] == record.id
    return record, claimed


def _bind(
    world: World,
    fingerprint: str,
    issue: int = BLOCKER_ISSUE,
    *,
    job_id: str | None = None,
):
    with world.api.db.transaction() as conn:
        reverse = counters.evidence(
            conn,
            world.workspace_id,
            world.project,
            autop_blocker.reverse_key("acme/app", fingerprint),
        )
        job_ids = [
            counters.evidence(conn, world.workspace_id, world.project, target_key).get(
                "job_id"
            )
            for target_key in reverse.get("targets", [])
        ]
        for parked_job_id in job_ids:
            if parked_job_id and (job_id is None or parked_job_id == job_id):
                autop_blocker.bind(
                    conn,
                    world.workspace_id,
                    world.project,
                    "acme/app",
                    fingerprint,
                    parked_job_id,
                    issue,
                )


def _fetch(api, statement: str, params=None):
    with api.db.transaction() as conn:
        return conn.execute(statement, params).fetchall()


def _close(
    api,
    fingerprint: str,
    *,
    issue: int = BLOCKER_ISSUE,
    delivery: str = "blocker-close",
    body: str | None = None,
):
    body = autop_blocker_task.marker(fingerprint) if body is None else body
    response = api.webhook(
        "atc",
        "issues",
        {
            "action": "closed",
            "repository": {"id": APP["id"], "full_name": "acme/app"},
            "sender": {"login": "alice", "type": "User"},
            "issue": {
                "number": issue,
                "state": "closed",
                "body": body,
                "labels": [{"name": "autop-blocker"}],
            },
        },
        delivery=delivery,
    )
    assert response.status_code == 200, response.text
    return response.json()["outcome"]


def _rebuilt(project, spec):
    kind = str(spec["kind"])
    number = int(spec["number"])
    return dataclasses.replace(
        f.job(project.id, repo_id=APP["id"]),
        id=str(uuid.uuid4()),
        idempotency_key=f"resumed:{kind}:{number}",
        kind=kind,
        target=f"acme/app#{number}",
        priority=str(spec["priority"]),
        packet={**dict(spec), "repo": "acme/app"},
        runtime="claude",
    )


@pytest.mark.parametrize("kind", KINDS)
def test_each_mutating_kind_parks_without_spending_an_attempt(api, kind):
    world = World(api)
    record, claimed = _claim(world, kind)
    counter_key = COUNTERS.get(kind)
    if counter_key:
        assert world.counter(counter_key) == 1

    response = world.report(
        claimed, {"run": run(False, autop_blockers=[BLOCKER])}, "fail"
    )

    assert response.status_code == 200
    assert response.json()["job_state"] == "failed"
    assert world.state(record.id) == {"state": "failed", "note": autop_blocker.NOTE}
    if counter_key:
        assert world.counter(counter_key) == 0
        with api.db.transaction() as conn:
            assert (
                counters.evidence(conn, world.workspace_id, world.project, counter_key)
                == {}
            )
    park_key = autop_blocker.key("acme/app", 12, kind)
    with api.db.transaction() as conn:
        parked = counters.evidence(conn, world.workspace_id, world.project, park_key)
    assert parked["fingerprints"] == [autop_blocker.fingerprint(BLOCKER)]
    actions = [
        item
        for item in world.actions(record.id)
        if item["kind"] == "file_autop_blocker"
    ]
    assert len(actions) == 1 and actions[0]["payload"]["blockers"] == [BLOCKER]
    assert not [item for item in world.actions(record.id) if item["kind"] == "escalate"]


@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize(
    "detail",
    [
        {"run": run(True, autop_blockers=[BLOCKER])},
        {"pr": 99, "run": run(False, autop_blockers=[BLOCKER])},
    ],
    ids=("ok", "published"),
)
def test_ok_and_published_runs_ignore_blocker_evidence(kind, detail):
    assert not autop_blocker.classify(SimpleNamespace(kind=kind), detail)


@pytest.mark.parametrize(
    ("kind", "detail", "expected_note"),
    [
        (
            "ci_fix",
            {
                "run": run(True, autop_blockers=[BLOCKER]),
                # The settler's "no published fix" needs the unmoved head.
                "remote_head_before": "a" * 40,
                "remote_head_after": "a" * 40,
            },
            "no published fix",
        ),
        (
            "implement",
            {"pr": 99, "run": run(False, autop_blockers=[BLOCKER])},
            "it broke",
        ),
    ],
)
def test_ignored_blockers_reach_the_existing_settler(api, kind, detail, expected_note):
    world = World(api)
    record, claimed = _claim(world, kind)
    response = world.report(claimed, detail, "fail")
    assert response.json()["job_state"] == "failed"
    assert world.state(record.id)["note"] == expected_note
    with api.db.transaction() as conn:
        assert not autop_blocker.parked(
            conn, world.workspace_id, world.project, "acme/app", 12, kind
        )


def test_failure_without_blockers_keeps_counter_and_last_failure(api):
    world = World(api)
    record, claimed = _claim(world, "ci_fix")
    response = world.report(claimed, {"run": run(False, result="code failed")}, "fail")
    assert response.json()["job_state"] == "failed"
    assert world.counter(COUNTERS["ci_fix"]) == 1
    with api.db.transaction() as conn:
        evidence = counters.evidence(
            conn, world.workspace_id, world.project, COUNTERS["ci_fix"]
        )
        assert evidence["last_failure"] == "code failed"
        assert not autop_blocker.parked(
            conn, world.workspace_id, world.project, "acme/app", 12, "ci_fix"
        )
    assert world.state(record.id)["note"] == "code failed"


@pytest.mark.parametrize("origin", [None, ("request-id", 1)], ids=("sweep", "webhook"))
def test_followups_create_nothing_for_a_parked_target(api, origin):
    world = World(api)
    _recorded, claimed = _claim(world, "implement")
    world.report(claimed, {"run": run(False, autop_blockers=[BLOCKER])}, "fail")
    candidate = dataclasses.replace(
        f.job(world.project, repo_id=APP["id"]),
        target="acme/app#12",
        packet={"repo": "acme/app", "issue": 12},
    )
    project = WorkspaceStore(api.db, world.workspace_id).project(world.project)
    before = _fetch(api, "SELECT count(*) AS n FROM jobs")[0]["n"]
    with pytest.raises(Rejected, match="parked on an Autop blocker"):
        followups.create(
            api.app.state.services,
            project,
            candidate,
            **({"origin": origin} if origin else {}),
        )
    after = _fetch(api, "SELECT count(*) AS n FROM jobs")[0]["n"]
    assert after == before


@pytest.mark.parametrize("commit", [True, False], ids=("commit", "rollback"))
def test_followup_waits_for_overlapping_park_transaction(api, monkeypatch, commit):
    world = World(api)
    job = outcomes.Job(
        id="00000000-0000-0000-0000-000000000421",
        workspace_id=world.workspace_id,
        project_id=world.project,
        kind="implement",
        repo_id=APP["id"],
        repo="acme/app",
        packet={"issue": 12},
        config={},
    )
    plan = outcomes.Plan(job, "test")
    detail = {"run": run(False, autop_blockers=[BLOCKER])}
    candidate = dataclasses.replace(
        f.job(world.project, repo_id=APP["id"]),
        target="acme/app#12",
        packet={"repo": "acme/app", "issue": 12},
    )
    project = WorkspaceStore(api.db, world.workspace_id).project(world.project)
    attempted = threading.Event()
    real_parked = autop_blocker.parked

    def noticed_parked(*args, **kwargs):
        attempted.set()
        return real_parked(*args, **kwargs)

    monkeypatch.setattr(autop_blocker, "parked", noticed_parked)

    class Rollback(Exception):
        pass

    with concurrent.futures.ThreadPoolExecutor(1) as pool:
        try:
            with api.db.transaction() as conn:
                autop_blocker.park(conn, plan, job, detail, charged=None)
                pending = pool.submit(
                    followups.create, api.app.state.services, project, candidate
                )
                assert attempted.wait(timeout=5)
                time.sleep(0.2)
                assert not pending.done()
                if not commit:
                    raise Rollback
        except Rollback:
            pass

        if commit:
            with pytest.raises(Rejected, match="parked on an Autop blocker"):
                pending.result(timeout=10)
        else:
            assert pending.result(timeout=10).id == candidate.id


def test_park_and_reverse_keys_are_workspace_scoped(api):
    world = World(api)
    other_ws, other_project, _jobs = f.workspace_with_project(api.db, "bob", 990)
    job = outcomes.Job(
        id="00000000-0000-0000-0000-000000000421",
        workspace_id=world.workspace_id,
        project_id=world.project,
        kind="epic_finalize",
        repo_id=APP["id"],
        repo="acme/app",
        packet={"issue": 7},
        config={},
    )
    plan = outcomes.Plan(job, "test")
    detail = {"run": run(False, autop_blockers=[BLOCKER])}
    value = autop_blocker.fingerprint(BLOCKER)
    with api.db.transaction() as conn:
        autop_blocker.park(conn, plan, job, detail, charged=None)
        assert autop_blocker.parked(
            conn, world.workspace_id, world.project, "acme/app", 7, job.kind
        )
        assert not autop_blocker.parked(
            conn, other_ws, other_project.id, "acme/app", 7, job.kind
        )
        reverse = counters.evidence(
            conn,
            world.workspace_id,
            world.project,
            autop_blocker.reverse_key("acme/app", value),
        )
    assert reverse == {"targets": [autop_blocker.key("acme/app", 7, "epic_finalize")]}


def test_closed_blocker_resumes_each_parked_kind_once(api, monkeypatch):
    world = World(api)
    api.fake.issues[("acme/app", 12)] = {
        "number": 12,
        "state": "open",
        "body": "work",
        "labels": [],
    }
    for kind in KINDS:
        _recorded, claimed = _claim(world, kind)
        world.report(claimed, {"run": run(False, autop_blockers=[BLOCKER])}, "fail")
    value = autop_blocker.fingerprint(BLOCKER)
    _bind(world, value)
    specs = []

    def rebuild(_svc, project, spec):
        specs.append(dict(spec))
        return _rebuilt(project, spec)

    monkeypatch.setattr(followups, "build", rebuild)
    assert _close(api, value) == "applied"
    assert {item["kind"] for item in specs} == set(KINDS)
    with api.db.transaction() as conn:
        rows = conn.execute(
            "SELECT kind, state FROM jobs ORDER BY created_at"
        ).fetchall()
        assert (
            conn.execute(
                "SELECT 1 FROM retry_state WHERE state_key LIKE 'autopblocker-%%'"
            ).fetchone()
            is None
        )
    assert sorted((row["kind"], row["state"]) for row in rows) == sorted(
        [(kind, state) for kind in KINDS for state in ("failed", "queued")]
    )
    assert _close(api, value, delivery="blocker-close-again") == "applied"
    assert _fetch(api, "SELECT count(*) AS n FROM jobs")[0]["n"] == len(KINDS) * 2


@pytest.mark.parametrize("kind", ["implement", "address_review"])
@pytest.mark.parametrize("trigger", ["webhook", "sweep"])
@pytest.mark.parametrize("close_second_first", [False, True])
def test_distinct_closed_blockers_resume_one_target_once(
    api, monkeypatch, kind, trigger, close_second_first
):
    world = World(api)
    api.fake.issues[("acme/app", 12)] = {
        "number": 12,
        "state": "open",
        "body": "work",
        "labels": [],
    }
    recorded, claimed = _claim(world, kind)
    world.report(
        claimed,
        {"run": run(False, autop_blockers=[BLOCKER, SECOND_BLOCKER])},
        "fail",
    )
    first = autop_blocker.fingerprint(BLOCKER)
    second = autop_blocker.fingerprint(SECOND_BLOCKER)
    _bind(world, first)
    _bind(world, second, issue=BLOCKER_ISSUE + 1)
    monkeypatch.setattr(
        followups, "build", lambda _svc, project, spec: _rebuilt(project, spec)
    )
    blockers = [(first, BLOCKER_ISSUE), (second, BLOCKER_ISSUE + 1)]
    for value, issue in blockers:
        api.fake.issues[("acme/app", issue)] = {
            "number": issue,
            "state": "open",
            "body": autop_blocker_task.marker(value),
            "labels": [{"name": "autop-blocker"}],
        }
    if close_second_first:
        blockers.reverse()
    (closed_value, closed_issue), (remaining_value, remaining_issue) = blockers
    project = WorkspaceStore(api.db, world.workspace_id).project(world.project)

    def close(value, issue, delivery, expected_resumed):
        api.fake.issues[("acme/app", issue)]["state"] = "closed"
        if trigger == "webhook":
            assert _close(api, value, issue=issue, delivery=delivery) == "applied"
        else:
            svc = api.app.state.services
            token = svc.apps["atc"].installation_token(8810).token
            assert autop_blocker.resume_closed(svc, project, token) == expected_resumed

    park_key = autop_blocker.key("acme/app", 12, kind)
    for delivery in ("first-blocker-close", "first-blocker-close-again"):
        close(closed_value, closed_issue, delivery, 0)
        assert (
            _fetch(api, "SELECT count(*) AS n FROM jobs WHERE state = 'queued'")[0]["n"]
            == 0
        )
        with api.db.transaction() as conn:
            assert autop_blocker.parked(
                conn, world.workspace_id, world.project, "acme/app", 12, kind
            )
            assert counters.evidence(
                conn, world.workspace_id, world.project, park_key
            ) == {
                "fingerprints": [remaining_value],
                "blocker_repo": "acme/app",
                "job_id": recorded.id,
            }
            assert not counters.evidence(
                conn,
                world.workspace_id,
                world.project,
                autop_blocker.reverse_key("acme/app", closed_value),
            )
            assert counters.evidence(
                conn,
                world.workspace_id,
                world.project,
                autop_blocker.reverse_key("acme/app", remaining_value),
            ) == {
                "targets": [park_key],
                "issues": {park_key: remaining_issue},
            }

    close(remaining_value, remaining_issue, "second-blocker-close", 1)
    close(remaining_value, remaining_issue, "second-blocker-close-again", 0)

    assert (
        _fetch(api, "SELECT count(*) AS n FROM jobs WHERE state = 'queued'")[0]["n"]
        == 1
    )
    with api.db.transaction() as conn:
        assert (
            conn.execute(
                "SELECT 1 FROM retry_state WHERE state_key LIKE 'autopblocker-%%'"
            ).fetchone()
            is None
        )


def test_closed_bound_blocker_resumes_after_its_body_marker_is_edited(api, monkeypatch):
    world = World(api)
    api.fake.issues[("acme/app", 12)] = {
        "number": 12,
        "state": "open",
        "body": "work",
        "labels": [],
    }
    _recorded, claimed = _claim(world, "implement")
    world.report(claimed, {"run": run(False, autop_blockers=[BLOCKER])}, "fail")
    value = autop_blocker.fingerprint(BLOCKER)
    _bind(world, value)
    monkeypatch.setattr(
        followups, "build", lambda _svc, project, spec: _rebuilt(project, spec)
    )

    assert _close(api, value, body="A person replaced the generated issue body.") == (
        "applied"
    )
    assert _fetch(api, "SELECT count(*) AS n FROM jobs")[0]["n"] == 2


def test_unreadable_target_state_keeps_park_for_a_later_resume(api):
    world = World(api)
    api.fake.issues[("acme/app", 12)] = {
        "number": 12,
        "body": "work",
        "labels": [],
    }
    _recorded, claimed = _claim(world, "implement")
    world.report(claimed, {"run": run(False, autop_blockers=[BLOCKER])}, "fail")
    value = autop_blocker.fingerprint(BLOCKER)
    _bind(world, value)
    park_key = autop_blocker.key("acme/app", 12, "implement")
    reverse_key = autop_blocker.reverse_key("acme/app", value)

    assert _close(api, value, delivery="unreadable-target") == "applied"
    with api.db.transaction() as conn:
        assert counters.evidence(conn, world.workspace_id, world.project, park_key)[
            "job_id"
        ]
        assert counters.evidence(conn, world.workspace_id, world.project, reverse_key)[
            "targets"
        ] == [park_key]
    assert _fetch(api, "SELECT count(*) AS n FROM jobs")[0]["n"] == 1

    api.fake.issues[("acme/app", 12)]["state"] = "open"
    assert _close(api, value, delivery="readable-target") == "applied"
    assert _fetch(api, "SELECT count(*) AS n FROM jobs")[0]["n"] == 2


def test_finalize_resume_builds_normally_while_parked_and_queues_once(api, monkeypatch):
    world = World(api)
    api.fake.issues[("acme/app", 12)] = {
        "number": 12,
        "state": "open",
        "body": "Integration branch: `epic/x`",
        "labels": [{"name": "epic"}],
    }
    api.fake.branches.add(("acme/app", "epic/x"))
    _recorded, claimed = _claim(world, "epic_finalize")
    world.report(claimed, {"run": run(False, autop_blockers=[BLOCKER])}, "fail")
    value = autop_blocker.fingerprint(BLOCKER)
    _bind(world, value)
    park_key = autop_blocker.key("acme/app", 12, "epic_finalize")
    svc = api.app.state.services
    request = svc.github.request
    target_reads = []

    def observe_park(method, path, **kwargs):
        if method == "GET" and path == "/repos/acme/app/issues/12":
            with api.db.transaction() as conn:
                target_reads.append(
                    bool(
                        counters.evidence(
                            conn, world.workspace_id, world.project, park_key
                        )
                    )
                )
        return request(method, path, **kwargs)

    monkeypatch.setattr(svc.github, "request", observe_park)
    assert _close(api, value) == "applied"

    assert target_reads == [True, True]
    rows = _fetch(
        api, "SELECT state FROM jobs WHERE kind = 'epic_finalize' ORDER BY created_at"
    )
    assert [row["state"] for row in rows] == ["failed", "queued"]


def test_cross_repo_finalize_resume_checks_the_epic_repository(api):
    world = World(api)
    api.fake.issues[("acme/app", 12)] = {
        "number": 12,
        "state": "closed",
        "body": "unrelated issue",
        "labels": [],
    }
    api.fake.issues[("acme/control", 12)] = {
        "number": 12,
        "state": "open",
        "body": "Integration branch: `epic/x`",
        "labels": [{"name": "epic"}],
    }
    api.fake.branches.add(("acme/app", "epic/x"))
    packet = {
        "repo": "acme/app",
        "issue": 12,
        "branch": "epic/x",
        "epic_repo": "acme/control",
        "epic_repo_id": CONTROL["id"],
        "releases": 1,
        "release_repos": ["acme/app"],
        "release_order": [],
        "route": {"full": {"max_turns": 10}},
    }
    record = JobStore(api.db, world.workspace_id).create_job(
        dataclasses.replace(
            f.job(world.project, repo_id=APP["id"]),
            kind="epic_finalize",
            target="acme/app#12",
            packet=packet,
            runtime="claude",
        )
    )
    claimed = world.runner.claim().json()["job"]
    assert claimed and claimed["job_id"] == record.id
    world.report(claimed, {"run": run(False, autop_blockers=[BLOCKER])}, "fail")
    value = autop_blocker.fingerprint(BLOCKER)
    _bind(world, value)
    before = len(api.fake.requests)

    assert _close(api, value) == "applied"

    target_reads = [
        path
        for method, path in api.fake.requests[before:]
        if method == "GET" and path.endswith("/issues/12")
    ]
    assert target_reads == [
        "/repos/acme/control/issues/12",
        "/repos/acme/control/issues/12",
    ]
    rows = _fetch(
        api,
        "SELECT state, target FROM jobs WHERE kind = 'epic_finalize' "
        "ORDER BY created_at",
    )
    assert [(row["state"], row["target"]) for row in rows] == [
        ("failed", "acme/app#12"),
        ("queued", "acme/control#12"),
    ]


def test_resume_normal_build_gate_prevents_dispatch_for_existing_hold(api):
    world = World(api)
    api.fake.issues[("acme/app", 12)] = {
        "number": 12,
        "state": "open",
        "body": "work",
        "labels": [{"name": "blocked-on-question"}],
    }
    _recorded, claimed = _claim(world, "implement")
    world.report(claimed, {"run": run(False, autop_blockers=[BLOCKER])}, "fail")
    value = autop_blocker.fingerprint(BLOCKER)
    _bind(world, value)
    before = len(api.fake.requests)

    assert _close(api, value) == "applied"

    target_reads = [
        path
        for method, path in api.fake.requests[before:]
        if method == "GET" and path == "/repos/acme/app/issues/12"
    ]
    assert target_reads == [
        "/repos/acme/app/issues/12",
        "/repos/acme/app/issues/12",
    ]
    assert _fetch(api, "SELECT count(*) AS n FROM jobs")[0]["n"] == 1
    with api.db.transaction() as conn:
        assert not autop_blocker.parked(
            conn, world.workspace_id, world.project, "acme/app", 12, "implement"
        )


@pytest.mark.parametrize(
    ("kind", "target"),
    [
        ("implement", "closed"),
        ("ci_fix", "merged"),
        ("implement", "held"),
    ],
)
def test_closed_merged_or_held_target_is_released_without_a_job(api, kind, target):
    world = World(api)
    _recorded, claimed = _claim(world, kind)
    world.report(claimed, {"run": run(False, autop_blockers=[BLOCKER])}, "fail")
    value = autop_blocker.fingerprint(BLOCKER)
    _bind(world, value)
    if target == "merged":
        api.fake.add_pull("acme/app", 12, sha="a" * 40, state="closed")
    else:
        api.fake.issues[("acme/app", 12)] = {
            "number": 12,
            "state": "closed" if target == "closed" else "open",
            "body": "work",
            "labels": [{"name": "needs-human"}] if target == "held" else [],
        }
    _close(api, value, delivery=f"close-{target}")
    assert _fetch(api, "SELECT count(*) AS n FROM jobs")[0]["n"] == 1
    with api.db.transaction() as conn:
        assert not autop_blocker.parked(
            conn, world.workspace_id, world.project, "acme/app", 12, kind
        )


def test_sweep_resumes_a_blocker_whose_close_delivery_was_missed(api, monkeypatch):
    world = World(api)
    api.fake.issues[("acme/app", 12)] = {
        "number": 12,
        "state": "open",
        "body": "work",
        "labels": [],
    }
    _recorded, claimed = _claim(world, "implement")
    world.report(claimed, {"run": run(False, autop_blockers=[BLOCKER])}, "fail")
    value = autop_blocker.fingerprint(BLOCKER)
    _bind(world, value)
    api.fake.issues[("acme/app", BLOCKER_ISSUE)] = {
        "number": BLOCKER_ISSUE,
        "state": "closed",
        "body": autop_blocker_task.marker(value),
        "labels": [{"name": "autop-blocker"}],
    }
    monkeypatch.setattr(
        followups, "build", lambda _svc, project, spec: _rebuilt(project, spec)
    )
    project = WorkspaceStore(api.db, world.workspace_id).project(world.project)
    report = sweep.run(api.app.state.services, project)
    assert report["state"] == "succeeded"
    assert "resumed 1 Autop-blocker target(s)" in report["notes"]
    assert (
        _fetch(api, "SELECT count(*) AS n FROM jobs WHERE kind = 'implement'")[0]["n"]
        == 2
    )


def test_sweep_keeps_overlapping_blocker_generations_separate(api, monkeypatch):
    world = World(api)
    for number in (12, 13):
        api.fake.issues[("acme/app", number)] = {
            "number": number,
            "state": "open",
            "body": "work",
            "labels": [],
        }
    first, claimed = _claim(world, "implement")
    world.report(claimed, {"run": run(False, autop_blockers=[BLOCKER])}, "fail")
    value = autop_blocker.fingerprint(BLOCKER)
    _bind(world, value, job_id=first.id)
    api.fake.issues[("acme/app", BLOCKER_ISSUE)] = {
        "number": BLOCKER_ISSUE,
        "state": "closed",
        "body": autop_blocker_task.marker(value),
        "labels": [{"name": "autop-blocker"}],
    }

    second, claimed = _claim(world, "implement", target="acme/app#13")
    world.report(claimed, {"run": run(False, autop_blockers=[BLOCKER])}, "fail")
    replacement = BLOCKER_ISSUE + 1
    _bind(world, value, issue=replacement, job_id=second.id)
    api.fake.issues[("acme/app", replacement)] = {
        "number": replacement,
        "state": "open",
        "body": autop_blocker_task.marker(value),
        "labels": [{"name": "autop-blocker"}],
    }
    monkeypatch.setattr(
        followups, "build", lambda _svc, project, spec: _rebuilt(project, spec)
    )
    project = WorkspaceStore(api.db, world.workspace_id).project(world.project)

    report = sweep.run(api.app.state.services, project)

    assert "resumed 1 Autop-blocker target(s)" in report["notes"]
    queued = _fetch(
        api,
        "SELECT target FROM jobs WHERE state = 'queued' AND kind = 'implement' ORDER BY target",
    )
    assert [row["target"] for row in queued] == ["acme/app#12"]
    newer_key = autop_blocker.key("acme/app", 13, "implement")
    with api.db.transaction() as conn:
        assert not autop_blocker.parked(
            conn, world.workspace_id, world.project, "acme/app", 12, "implement"
        )
        assert autop_blocker.parked(
            conn, world.workspace_id, world.project, "acme/app", 13, "implement"
        )
        reverse = counters.evidence(
            conn,
            world.workspace_id,
            world.project,
            autop_blocker.reverse_key("acme/app", value),
        )
    assert reverse == {
        "targets": [newer_key],
        "issues": {newer_key: replacement},
    }


def test_reconcile_and_resume_lock_overlapping_targets_in_global_order(
    api, monkeypatch
):
    world = World(api)
    for number in (12, 13):
        api.fake.issues[("acme/app", number)] = {
            "number": number,
            "state": "open",
            "body": "work",
            "labels": [],
        }
    _recorded, claimed = _claim(world, "implement", target="acme/app#13")
    world.report(
        claimed,
        {"run": run(False, autop_blockers=[BLOCKER, SECOND_BLOCKER])},
        "fail",
    )
    _recorded, claimed = _claim(world, "implement", target="acme/app#12")
    world.report(claimed, {"run": run(False, autop_blockers=[SECOND_BLOCKER])}, "fail")
    first = autop_blocker.fingerprint(BLOCKER)
    second = autop_blocker.fingerprint(SECOND_BLOCKER)
    _bind(world, first, issue=BLOCKER_ISSUE)
    _bind(world, second, issue=BLOCKER_ISSUE + 1)
    monkeypatch.setattr(
        followups, "build", lambda _svc, project, spec: _rebuilt(project, spec)
    )
    project = WorkspaceStore(api.db, world.workspace_id).project(world.project)
    ops = []
    assert (
        autop_blocker.resume(
            api.app.state.services,
            project,
            api.app.state.services.apps["atc"].installation_token(8810).token,
            "acme/app",
            BLOCKER_ISSUE + 1,
            "",
            ops=ops,
        )
        == 2
    )

    real_waiters = autop_blocker._waiters
    order = {first: 0, second: 1}

    def ordered_waiters(*args, **kwargs):
        return sorted(real_waiters(*args, **kwargs), key=lambda item: order[item[1]])

    monkeypatch.setattr(autop_blocker, "_waiters", ordered_waiters)
    real_lock = autop_blocker._lock
    target_a = autop_blocker.key("acme/app", 12, "implement")
    target_b = autop_blocker.key("acme/app", 13, "implement")
    local = threading.local()
    reconcile_first = threading.Event()
    apply_attempted = threading.Event()
    apply_acquired = threading.Event()

    def observed_lock(conn, ws, pid, state_key):
        role = getattr(local, "role", None)
        if role == "apply" and state_key == target_a:
            apply_attempted.set()
        real_lock(conn, ws, pid, state_key)
        if role == "apply" and state_key == target_a:
            apply_acquired.set()
        if role == "reconcile" and not reconcile_first.is_set():
            reconcile_first.set()
            assert apply_attempted.wait(timeout=5)
            if state_key == target_b:
                assert apply_acquired.wait(timeout=5)

    monkeypatch.setattr(autop_blocker, "_lock", observed_lock)

    def reconcile():
        local.role = "reconcile"
        with api.db.transaction() as conn:
            return autop_blocker._reconcile_legacy(
                conn, world.workspace_id, world.project
            )

    def apply_resume():
        local.role = "apply"
        with api.db.transaction() as conn:
            return ops[0](conn)

    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        reconciling = pool.submit(reconcile)
        assert reconcile_first.wait(timeout=5)
        resuming = pool.submit(apply_resume)
        assert len(reconciling.result(timeout=10)) == 2
        assert resuming.result(timeout=10) == 1

    with api.db.transaction() as conn:
        assert not counters.evidence(conn, world.workspace_id, world.project, target_a)
        assert counters.evidence(conn, world.workspace_id, world.project, target_b)[
            "fingerprints"
        ] == [first]
        assert counters.evidence(
            conn,
            world.workspace_id,
            world.project,
            autop_blocker.reverse_key("acme/app", first),
        ) == {"targets": [target_b], "issues": {target_b: BLOCKER_ISSUE}}


@pytest.mark.parametrize("trigger", ["sweep", "webhook"])
def test_upgrades_and_resumes_a_persisted_pre_resume_park(api, monkeypatch, trigger):
    world = World(api)
    api.fake.issues[("acme/app", 12)] = {
        "number": 12,
        "state": "open",
        "body": "work",
        "labels": [],
    }
    _recorded, claimed = _claim(world, "implement")
    world.report(claimed, {"run": run(False, autop_blockers=[BLOCKER])}, "fail")
    value = autop_blocker.fingerprint(BLOCKER)
    park_key = autop_blocker.key("acme/app", 12, "implement")
    reverse_key = autop_blocker.reverse_key("acme/app", value)
    with api.db.transaction() as conn:
        parked = counters.evidence(conn, world.workspace_id, world.project, park_key)
        parked.pop("job_id")
        counters.set_evidence(conn, world.workspace_id, world.project, park_key, parked)
        assert counters.evidence(
            conn, world.workspace_id, world.project, reverse_key
        ) == {"targets": [park_key]}
        conn.execute(
            "UPDATE plane_actions SET state = 'done', "
            "result = jsonb_build_object('issue', %s) "
            "WHERE workspace_id = %s AND project_id = %s "
            "AND kind = 'file_autop_blocker'",
            (BLOCKER_ISSUE, world.workspace_id, world.project),
        )
    api.fake.issues[("acme/app", BLOCKER_ISSUE)] = {
        "number": BLOCKER_ISSUE,
        "state": "closed",
        "body": autop_blocker_task.marker(value),
        "labels": [{"name": "autop-blocker"}],
    }
    monkeypatch.setattr(
        followups, "build", lambda _svc, project, spec: _rebuilt(project, spec)
    )

    project = WorkspaceStore(api.db, world.workspace_id).project(world.project)
    if trigger == "sweep":
        report = sweep.run(api.app.state.services, project)
        assert report["state"] == "succeeded"
        assert "resumed 1 Autop-blocker target(s)" in report["notes"]
    else:
        assert _close(api, value) == "applied"
    assert (
        _fetch(api, "SELECT count(*) AS n FROM jobs WHERE kind = 'implement'")[0]["n"]
        == 2
    )
    with api.db.transaction() as conn:
        assert (
            counters.evidence(conn, world.workspace_id, world.project, park_key) == {}
        )
        assert (
            counters.evidence(conn, world.workspace_id, world.project, reverse_key)
            == {}
        )


def test_resumed_work_can_park_again_as_a_new_waiter(api, monkeypatch):
    world = World(api)
    api.fake.issues[("acme/app", 12)] = {
        "number": 12,
        "state": "open",
        "body": "work",
        "labels": [],
    }
    recorded, claimed = _claim(world, "implement")
    world.report(claimed, {"run": run(False, autop_blockers=[BLOCKER])}, "fail")
    value = autop_blocker.fingerprint(BLOCKER)
    api.db.execute(
        "UPDATE plane_actions SET state = 'done', "
        "result = jsonb_build_object('issue', %s) "
        "WHERE workspace_id = %s AND job_id = %s "
        "AND kind = 'file_autop_blocker'",
        (BLOCKER_ISSUE, world.workspace_id, recorded.id),
    )
    _bind(world, value)
    monkeypatch.setattr(
        followups, "build", lambda _svc, project, spec: _rebuilt(project, spec)
    )
    _close(api, value)
    resumed = world.runner.claim().json()["job"]
    assert resumed and resumed["kind"] == "implement"
    world.report(resumed, {"run": run(False, autop_blockers=[BLOCKER])}, "fail")
    replacement_issue = BLOCKER_ISSUE + 1
    api.db.execute(
        "UPDATE plane_actions SET state = 'done', "
        "result = jsonb_build_object('issue', %s) "
        "WHERE workspace_id = %s AND job_id = %s "
        "AND kind = 'file_autop_blocker'",
        (replacement_issue, world.workspace_id, resumed["job_id"]),
    )
    _bind(world, value, issue=replacement_issue)
    with api.db.transaction() as conn:
        parked = counters.evidence(
            conn,
            world.workspace_id,
            world.project,
            autop_blocker.key("acme/app", 12, "implement"),
        )
        reverse = counters.evidence(
            conn,
            world.workspace_id,
            world.project,
            autop_blocker.reverse_key("acme/app", value),
        )
    assert parked["job_id"] == resumed["job_id"]
    park_key = autop_blocker.key("acme/app", 12, "implement")
    assert reverse == {
        "targets": [park_key],
        "issues": {park_key: replacement_issue},
    }
    _close(api, value, delivery="old-close-redelivery")
    assert (
        _fetch(api, "SELECT count(*) AS n FROM jobs WHERE state = 'queued'")[0]["n"]
        == 0
    )
    with api.db.transaction() as conn:
        assert (
            counters.evidence(
                conn,
                world.workspace_id,
                world.project,
                autop_blocker.reverse_key("acme/app", value),
            )["issues"][park_key]
            == replacement_issue
        )
