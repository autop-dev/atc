from queue import Queue
from threading import Event
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient

from atc import actions, scheduler
from atc import app as app_module
from atc.github import issues, pulls
from atc.solo import events
from atc.store import actions as outbox
from tests.test_solo_profile import _solo
from tests.test_solo_pulls import REPO, _create
from tests.world import APP, World

pytest_plugins = ("tests.test_solo_pulls",)


@pytest.fixture
def timer_steps(monkeypatch):
    steps = (
        ("reconciled", scheduler.reconcile, "resolve"),
        ("comment_requests", scheduler.comment_recovery, "recover_due"),
        ("sweep", scheduler, "sweep_due"),
        ("retros", scheduler, "retros_due"),
        ("retention", scheduler.retention, "prune"),
        ("control", scheduler.runner_control, "expire_all"),
        ("runner_release", scheduler.Timers, "_release_poll"),
        ("memory", scheduler.Timers, "_memory"),
    )
    for name, target, method in steps:
        monkeypatch.setattr(target, method, lambda *args, name=name, **kwargs: name)
    return {name: name for name, _, _ in steps}


def test_solo_tick_runs_only_local_timers(clean_env, db, monkeypatch, timer_steps):
    lease_expiry = Event()
    plane_actions = Event()
    forge_events = Event()
    ticks = Queue()
    tick = scheduler.Timers.tick
    recovery = AsyncMock()

    def record_tick(self, services):
        result = tick(self, services)
        ticks.put(result)
        return result

    def unexpected_coverage(*args):
        pytest.fail("Solo attempted to refresh GitHub coverage")

    monkeypatch.setattr(scheduler.Timers, "tick", record_tick)
    monkeypatch.setattr(scheduler.coverage_sync, "refresh_account", unexpected_coverage)
    monkeypatch.setattr(app_module, "_run_webhook_recovery", recovery)
    monkeypatch.setattr(app_module, "CONTACT_WAIT_SECONDS", 0)
    monkeypatch.setattr(app_module, "SWEEP_INTERVAL_SECONDS", 0.01)
    monkeypatch.setattr(app_module, "ACTIONS_INTERVAL_SECONDS", 0.01)
    monkeypatch.setattr(app_module, "SOLO_EVENTS_INTERVAL_SECONDS", 0.01)
    monkeypatch.setattr(scheduler, "TICK_SECONDS", 0.01)
    monkeypatch.setattr(
        app_module, "expire_leases", lambda *a, **kw: lease_expiry.set()
    )
    monkeypatch.setattr(actions, "run_due", lambda _: plane_actions.set())
    monkeypatch.setattr(events, "drain", lambda _: forge_events.set())

    with TestClient(app_module.create_app(_solo(clean_env), db=db)):
        result = ticks.get(timeout=5)
        assert result == {
            name: timer_steps[name]
            for name in (
                "reconciled",
                "comment_requests",
                "retention",
                "control",
                "memory",
            )
        }
        assert lease_expiry.wait(5)
        assert plane_actions.wait(5)
        assert forge_events.wait(5)

    recovery.assert_not_called()


def test_webhook_and_sign_in_routes_are_404(clean_env):
    with TestClient(app_module.create_app(_solo(clean_env))) as client:
        assert client.post("/webhooks/github/atc").status_code == 404
        assert (
            client.get("/auth/github/start", follow_redirects=False).status_code == 404
        )
        assert (
            client.get("/auth/github/callback", follow_redirects=False).status_code
            == 404
        )


def _run_group(services, workspace_id, project_id, planned):
    db = services.database()
    group = "runtime-test"
    with db.transaction() as conn:
        assert outbox.plan(conn, workspace_id, project_id, group, planned) == len(
            planned
        )
    actions.run_due(services)
    with db.transaction() as conn:
        return conn.execute(
            "SELECT kind, state, result FROM plane_actions WHERE workspace_id = %s "
            "AND project_id = %s AND group_key = %s ORDER BY seq",
            (workspace_id, project_id, group),
        ).fetchall()


def test_no_effect_kinds_complete_and_group_continues(solo, monkeypatch):
    services, project, repo_id, token, _, _ = solo
    forge = services.github
    number = issues.create_issue(forge, token, REPO, title="Task", body="", labels=[])[
        "number"
    ]
    no_effect = ("board_add", "board_item", "card", "reviewers", "reaction", "unreact")

    def unexpected_handler(ctx, action):
        pytest.fail(f"Solo executed {action.kind}")

    for kind in no_effect:
        monkeypatch.setitem(actions.HANDLERS, kind, unexpected_handler)

    rows = _run_group(
        services,
        project.workspace_id,
        project.id,
        [
            outbox.Planned(kind, kind, repo_id, number, {"gate_group": True})
            for kind in no_effect
        ]
        + [outbox.Planned("label", "label", repo_id, number, {"labels": ["autop"]})],
    )

    assert rows == [
        {"kind": kind, "state": "done", "result": {"note": "no local effect"}}
        for kind in no_effect
    ] + [{"kind": "label", "state": "done", "result": {}}]
    assert issues.label_names(issues.issue(forge, token, REPO, number)) == {"autop"}
    assert not forge.refused


def test_label_link_ready_comment_status_escalate_run_locally(solo):
    services, project, repo_id, token, _, head = solo
    forge = services.github
    task = issues.create_issue(forge, token, REPO, title="Task", body="", labels=[])
    issue = task["number"]
    pr = _create(solo)["number"]
    reason = "Needs a maintainer decision"
    steps = [
        ("label", pr, {"labels": ["autop"]}),
        ("link_issue_pr", pr, {"issue": issue}),
        ("ready", pr, {"issue": issue, "approved_head": head}),
        ("comment", pr, {"body": "Ready for review"}),
        ("status", pr, {"kind": "implement", "state": "success", "sha": head}),
        ("escalate", issue, {"entity": "issue", "policy_id": "test", "reason": reason}),
    ]

    rows = _run_group(
        services,
        project.workspace_id,
        project.id,
        [
            outbox.Planned(kind, kind, repo_id, number, payload)
            for kind, number, payload in steps
        ],
    )

    assert [(row["kind"], row["state"]) for row in rows] == [
        (kind, "done") for kind, _, _ in steps
    ]
    change = pulls.pull(forge, token, REPO, pr)
    assert issues.label_names(change) == {"autop"}
    assert change["draft"] is False
    assert pulls.native_links(forge, token, REPO, issue) == (
        task["node_id"],
        [{"repo": REPO, "number": pr, "state": "OPEN", "draft": False}],
        True,
    )
    assert (
        issues.status_state(forge, token, REPO, head, context="Autop / implement")
        == "success"
    )
    assert issues.label_names(issues.issue(forge, token, REPO, issue)) == {
        "needs-human"
    }
    bot = f"{services.apps['atc'].slug}[bot]"
    assert issues.find_comment(forge, token, REPO, pr, "Ready for review", bot)
    assert issues.find_comment(forge, token, REPO, issue, reason, bot)
    with services.database().transaction() as conn:
        escalation = conn.execute(
            "SELECT status FROM escalations WHERE workspace_id = %s AND project_id = %s "
            "AND scope = %s AND reason = 'test'",
            (project.workspace_id, project.id, f"issue:{REPO}#{issue}"),
        ).fetchone()
    assert escalation == {"status": "open"}
    assert not forge.refused


def test_cloud_tick_and_outbox_unchanged(api, timer_steps):
    world = World(api)
    services = api.app.state.services
    assert list(scheduler.Timers().tick(services).items()) == list(timer_steps.items())

    rows = _run_group(
        services,
        world.workspace_id,
        world.project,
        [
            outbox.Planned(
                "reaction",
                "reaction",
                APP["id"],
                1,
                {"comment_id": 7, "content": "eyes"},
            )
        ],
    )
    assert rows == [{"kind": "reaction", "state": "done", "result": {}}]
    (reaction,) = api.fake.reactions
    assert reaction["repo"] == APP["full_name"]
    assert reaction["content"] == "eyes"
