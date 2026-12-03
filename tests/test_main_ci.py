"""An outage report is resolved by evidence, never by an unrelated green run."""

import pytest

from atc import actions
from atc.store import actions as outbox
from tests.conftest import requires_db
from tests.test_intake import send
from tests.world import APP, SHA, World

pytestmark = requires_db


@pytest.fixture
def incident(api):
    World(api)
    run = {
        "id": 123,
        "workflow_id": 456,
        "name": "CI",
        "status": "completed",
        "conclusion": "failure",
        "head_branch": "main",
        "head_sha": SHA,
        "event": "push",
        "run_attempt": 1,
        "html_url": "https://github.test/acme/app/actions/runs/123",
        "pull_requests": [],
    }
    send(api, "workflow_run", {"action": "completed", "workflow_run": run})
    (item,) = api.fake.issues.values()
    return run, item


def green(api, run, **changes):
    run = {**run, "conclusion": "success", "run_attempt": 2, **changes}
    api.fake.workflow_runs[("acme/app", run["id"])] = run
    send(api, "workflow_run", {"action": "completed", "workflow_run": run})


def test_report_requires_outage_check_before_verdict(incident):
    _, item = incident
    body = item["body"]
    assert body.index("Check for CI outages first") < body.index("Give an")
    assert "unknown, not proof of no outage" in body
    assert "not planned / not needed" in body
    assert "Do not create a repair PR for an outage" in body


def test_same_run_recovery_closes_not_planned_once(api, incident):
    run, item = incident
    green(api, run)
    green(api, run)
    assert item["state"] == "closed"
    assert item["state_reason"] == "not_planned"
    comments = api.fake.comments[("acme/app", item["number"])]
    assert len(comments) == 1
    assert SHA in comments[0]["body"]
    assert run["html_url"] in comments[0]["body"]


@pytest.mark.parametrize(
    "changes",
    [
        {"id": 124},
        {"run_attempt": 1},
        {"event": "pull_request"},
        {"head_branch": "feature"},
        {"name": "Other workflow"},
        {"conclusion": "cancelled"},
        {"conclusion": "failure"},
        {"conclusion": "neutral"},
        {"head_sha": "invalid"},
    ],
)
def test_unrelated_or_unproven_recovery_leaves_report_open(api, incident, changes):
    run, item = incident
    green(api, run, **changes)
    assert item["state"] == "open"


@pytest.mark.parametrize("change", ["human", "body", "label", "pr"])
def test_edited_or_human_issue_is_not_closed(api, incident, change):
    run, item = incident
    if change == "human":
        item["user"] = {"login": "bob"}
    elif change == "body":
        item["body"] = "Please repair a regression."
    elif change == "label":
        item["labels"] = []
    else:
        item["pull_request"] = {}
    green(api, run)
    assert item["state"] == "open"


def _pending(api, run, item):
    recovery = {
        "run_id": run["id"],
        "sha": SHA,
        "branch": "main",
        "workflow": "CI",
        "run_url": run["html_url"],
    }
    with api.db.transaction() as conn:
        project = conn.execute("SELECT workspace_id, id FROM projects").fetchone()
        outbox.plan(
            conn,
            str(project["workspace_id"]),
            str(project["id"]),
            "recovery",
            [
                outbox.Planned(
                    kind="close_issue",
                    dedup="recovery",
                    repo_id=APP["id"],
                    number=item["number"],
                    payload={
                        "main_ci_recovery": recovery,
                        "reason": "not_planned",
                        "comment": "CI recovered without code changes.",
                    },
                )
            ],
        )


@pytest.mark.parametrize(
    "changes",
    [
        {"conclusion": "failure"},
        {"status": "in_progress"},
        {"head_sha": "b" * 40},
        {"head_branch": "other"},
        {"run_attempt": 1},
        {"name": "Other"},
        {"event": "pull_request"},
    ],
)
def test_stale_green_is_revalidated_before_close(api, incident, changes):
    run, item = incident
    _pending(api, run, item)
    api.fake.workflow_runs[("acme/app", run["id"])] = {
        **run,
        "conclusion": "success",
        "run_attempt": 2,
        **changes,
    }
    actions.run_due(api.app.state.services)
    assert item["state"] == "open"
    assert api.fake.comments.get(("acme/app", item["number"]), []) == []


def test_ambiguous_comment_reconciles_and_close_retries(api, incident):
    run, item = incident
    _pending(api, run, item)
    api.fake.workflow_runs[("acme/app", run["id"])] = {
        **run,
        "conclusion": "success",
        "run_attempt": 2,
    }
    (action,) = outbox.claim_due(api.db, 1)
    api.fake.fail_writes = 1
    assert actions.execute(api.app.state.services, action) == "pending"
    assert item["state"] == "open"
    api.db.execute("UPDATE plane_actions SET not_before = CURRENT_TIMESTAMP")
    (retry,) = outbox.claim_due(api.db, 1)
    assert retry.reconcile
    assert actions.execute(api.app.state.services, retry) == "done"
    assert item["state_reason"] == "not_planned"
    assert len(api.fake.comments[("acme/app", item["number"])]) == 1


def test_recovery_read_outage_retries_without_closing(api, incident):
    run, item = incident
    _pending(api, run, item)
    (action,) = outbox.claim_due(api.db, 1)
    api.fake.down = True
    assert actions.execute(api.app.state.services, action) == "pending"
    assert item["state"] == "open"


def test_issue_edit_after_planning_prevents_close(api, incident):
    run, item = incident
    _pending(api, run, item)
    item["body"] = "A regression still needs investigation."
    actions.run_due(api.app.state.services)
    assert item["state"] == "open"


def test_ownership_loss_prevents_close(api, incident):
    run, item = incident
    _pending(api, run, item)
    api.db.execute("UPDATE workspace_orgs SET role = 'member'")
    actions.run_due(api.app.state.services)
    assert item["state"] == "open"


def test_legacy_report_prefix_remains_recoverable(api, incident):
    run, item = incident
    item["body"] = item["body"].split("### What to do")[0] + "Original triage steps."
    green(api, run)
    assert item["state_reason"] == "not_planned"


@pytest.mark.parametrize("conclusion", ["failure", None, "cancelled"])
def test_old_run_recovery_does_not_hide_newer_workflow_failure(
    api, incident, conclusion
):
    run, item = incident
    api.fake.workflow_runs[("acme/app", 124)] = {
        **run,
        "id": 124,
        "head_sha": "b" * 40,
        "conclusion": conclusion,
        "status": "completed" if conclusion else "in_progress",
    }
    green(api, run)
    assert item["state"] == "open"
    assert api.fake.comments.get(("acme/app", item["number"]), []) == []
