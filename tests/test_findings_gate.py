"""The release-PR gate for epic-finalize findings (spec 060 US3)."""

from __future__ import annotations

import pytest

from atc.api import runner_v1
from atc.flows import epic_findings
from atc.flows import findings_gate as gate
from atc.flows import sweep as sweeps
from atc.store import WorkspaceStore, counters
from tests.conftest import requires_db
from tests.world import APP, SHA, World

MOVED = "e" * 40
CONTEXT = "Autop / epic-findings"
WEB = {"id": 8803, "full_name": "acme/web", "private": True, "node_id": "R_web"}
SHOP = {
    "id": 8804,
    "full_name": "acme/shop",
    "private": True,
    "node_id": "R_shop",
}
SCHEDULED = {
    "agents": {"flows": {"pr_review": {"runtime": "claude"}}},
    "scheduler": {"poll_minutes": 15, "max_agents": 1},
}
AUTOMERGE = {
    "agents": {"flows": {"pr_review": {"runtime": "claude"}}},
    "automerge": {"target": [{"base": "main"}]},
}


@pytest.fixture(autouse=True)
def fast_poll(monkeypatch):
    monkeypatch.setattr(runner_v1, "CLAIM_POLL_SECONDS", 0.05)


def issue(number, *labels, state="open", body="x"):
    return {
        "number": number,
        "state": state,
        "body": body,
        "labels": [{"name": name} for name in labels],
        "node_id": f"I_{number}",
    }


def _epic(fake, *, status="Ready for Review"):
    fake.issues[("acme/app", 50)] = issue(
        50, "epic", body="Integration branch: `epic/x`"
    )
    fake.issues[("acme/app", 51)] = issue(51, "P1", state="closed")
    fake.subs[("acme/app", 50)] = [{"number": 51, "state": "closed"}]
    fake.add_card("acme", 1, "acme/app", 50, status=status)


def _finding_record(world, *, repo="acme/web", finding_issue=60):
    with world.api.db.transaction() as conn:
        counters.set_evidence(
            conn,
            world.workspace_id,
            world.project,
            epic_findings.record_key("acme/app#50"),
            {
                "findings": {
                    "f1": {
                        "repo": repo,
                        "title": "A finding",
                        "round": 1,
                        "issue": finding_issue,
                    }
                }
            },
        )


def _gate_record(world, repo="acme/web", pr=57):
    with world.api.db.transaction() as conn:
        return counters.evidence(
            conn, world.workspace_id, world.project, gate.key(repo, pr)
        )


def _sweep(world):
    svc = world.api.app.state.services
    project = WorkspaceStore(world.api.db, world.workspace_id).project(world.project)
    report = sweeps.run(svc, project)
    world.run_actions()
    return report


def _statuses(fake, repo="acme/web", sha=SHA):
    return [
        status
        for status in fake.statuses.get((repo, sha), [])
        if status["context"] == CONTEXT
    ]


def _comments(fake, repo="acme/web", pr=57):
    return [
        comment
        for comment in fake.comments.get((repo, pr), [])
        if gate.MARKER in comment["body"]
    ]


def _release(world, api, *, repo="acme/web", number=57, finding_issue=60):
    _epic(api.fake)
    api.fake.add_pull(repo, number, sha=SHA, ref="epic/x")
    if finding_issue is not None:
        api.fake.issues[("acme/web", finding_issue)] = issue(finding_issue, "bug")
    _finding_record(world, finding_issue=finding_issue)


@requires_db
def test_an_open_release_pr_in_a_repo_with_open_findings_is_pending(api):
    world = World(api, SCHEDULED, extra_repos=(WEB,))
    _release(world, api)
    _sweep(world)

    (status,) = _statuses(api.fake)
    assert (status["state"], status["description"]) == (
        "pending",
        "Waiting on 1 open finding(s): acme/web#60",
    )
    (comment,) = _comments(api.fake)
    assert "- [ ] acme/web#60" in comment["body"]
    assert _gate_record(world) == {
        "epic": 50,
        "refs": ["acme/web#60"],
        "unfiled": 0,
        "state": "pending",
        "sha": SHA,
        "version": 1,
    }


def _approve(api, number=12):
    api.fake.reviews.setdefault(("acme/app", number), []).append(
        {
            "id": 99,
            "state": "APPROVED",
            "body": "",
            "commit_id": SHA,
            "user": {"login": "autop-reviewer[bot]"},
        }
    )
    response = api.webhook(
        "atc",
        "pull_request_review",
        {
            "action": "submitted",
            "review": {
                "id": 99,
                "state": "approved",
                "body": "",
                "user": {"login": "autop-reviewer[bot]"},
            },
            "pull_request": {
                "number": number,
                "state": "open",
                "draft": False,
                "labels": [{"name": "autop"}],
                "head": {"sha": SHA, "ref": "epic/x"},
                "base": {"ref": "main"},
            },
            "repository": {"id": APP["id"], "full_name": "acme/app"},
            "sender": {"login": "autop-reviewer[bot]", "type": "Bot"},
        },
        delivery=f"findings-approve-{number}",
    )
    assert response.status_code == 200, response.text


@requires_db
def test_automerge_waits_on_the_record_without_a_status(api):
    api.fake.add_pull("acme/app", 12, sha=SHA, ref="epic/x")
    world = World(api, AUTOMERGE)
    with api.db.transaction() as conn:
        gate.reconcile(
            conn,
            world.workspace_id,
            world.project,
            repo_id=APP["id"],
            repo="acme/app",
            pr=12,
            epic=50,
            refs=["acme/app#60"],
            head=SHA,
        )
    _approve(api)
    assert _statuses(api.fake, "acme/app") == []
    assert not [w for w in api.fake.writes if w["what"] in {"merge", "auto_merge"}]
    with api.db.transaction() as conn:
        snapshot = conn.execute("SELECT payload FROM pr_snapshots").fetchone()[
            "payload"
        ]
    assert "epic-findings-pending" in snapshot["reasons"]


@requires_db
def test_the_gate_clears_when_the_findings_close_and_then_writes_nothing(api):
    world = World(api, SCHEDULED, extra_repos=(WEB,))
    _release(world, api)
    _sweep(world)
    api.fake.issues[("acme/web", 60)]["state"] = "closed"
    _sweep(world)
    gate_actions = [
        action
        for action in world.actions()
        if action["kind"] in {"status", "release_status"}
        and action["group_key"] == f"findings-gate:{WEB['id']}#57"
    ]
    _sweep(world)

    assert [status["state"] for status in _statuses(api.fake)] == [
        "pending",
        "success",
    ]
    (comment,) = _comments(api.fake)
    assert "**Findings closed.**" in comment["body"]
    assert _gate_record(world)["state"] == "success"
    assert len(gate_actions) == 4
    assert [
        action
        for action in world.actions()
        if action["kind"] in {"status", "release_status"}
        and action["group_key"] == f"findings-gate:{WEB['id']}#57"
    ] == gate_actions


@requires_db
def test_a_synchronize_posts_the_state_on_the_new_head(api):
    world = World(api, SCHEDULED, extra_repos=(WEB,))
    _release(world, api)
    _sweep(world)
    api.fake.pulls[("acme/web", 57)]["head"]["sha"] = MOVED
    pull = {
        "number": 57,
        "state": "open",
        "draft": False,
        "labels": [{"name": "autop"}],
        "head": {"sha": MOVED, "ref": "epic/x", "repo": {"full_name": "acme/web"}},
        "base": {"ref": "main"},
    }
    response = api.webhook(
        "atc",
        "pull_request",
        {
            "action": "synchronize",
            "pull_request": pull,
            "repository": {"id": WEB["id"], "full_name": "acme/web"},
            "sender": {"login": "bob", "type": "User"},
        },
        delivery="findings-sync-1",
    )
    assert response.status_code == 200, response.text
    world.run_actions()
    assert [status["state"] for status in _statuses(api.fake, sha=MOVED)] == ["pending"]
    assert _gate_record(world)["sha"] == MOVED


@requires_db
def test_a_repo_without_findings_is_untouched(api):
    world = World(api, SCHEDULED, extra_repos=(WEB, SHOP))
    _epic(api.fake)
    api.fake.add_pull("acme/shop", 57, sha=SHA, ref="epic/x")
    api.fake.issues[("acme/web", 60)] = issue(60, "bug")
    _finding_record(world)
    _sweep(world)
    assert _statuses(api.fake, "acme/shop") == []
    assert _comments(api.fake, "acme/shop") == []
    assert _gate_record(world, "acme/shop") == {}


@requires_db
def test_unfiled_counts_as_open_and_unknown_leaves_the_gate_alone(api):
    world = World(api, SCHEDULED, extra_repos=(WEB,))
    _release(world, api, finding_issue=None)
    _sweep(world)
    assert (
        _statuses(api.fake)[0]["description"] == "Waiting on 1 finding(s) being filed"
    )
    before = _gate_record(world)
    before_actions = _gate_actions(world)

    _finding_record(world, finding_issue=60)  # no such issue: state is unknown
    _sweep(world)
    assert _gate_record(world) == before
    # Only the gate's own writes: every sweep also plans its routine merge pass.
    assert _gate_actions(world) == before_actions


def _gate_actions(world):
    return [
        a for a in world.actions() if str(a["group_key"]).startswith("findings-gate:")
    ]


@requires_db
def test_closing_the_bugs_requeues_the_finalize_with_its_counter_intact(api):
    world = World(api, SCHEDULED, extra_repos=(WEB,))
    _epic(api.fake, status="Todo")
    api.fake.branches.add(("acme/app", "epic/x"))  # the builder checks origin
    api.fake.issues[("acme/web", 60)] = issue(60, "bug")
    api.fake.dependencies[("acme/app", 50)] = [
        {
            "number": 60,
            "state": "open",
            "repository_url": "https://api.github.test/repos/acme/web",
        }
    ]
    _finding_record(world)
    with api.db.transaction() as conn:
        counters.bump(
            conn,
            world.workspace_id,
            world.project,
            "epicfinal:acme/app#50",
        )
    _sweep(world)
    assert world.counter("epicfinal:acme/app#50") == 1
    assert not _rows(world, "SELECT kind FROM jobs WHERE kind = 'epic_finalize'")

    api.fake.issues[("acme/web", 60)]["state"] = "closed"
    _sweep(world)
    jobs = _rows(world, "SELECT kind, state FROM jobs WHERE kind = 'epic_finalize'")
    assert len(jobs) == 1 and jobs[0]["state"] == "queued"
    assert world.counter("epicfinal:acme/app#50") == 1


def _rows(world, sql):
    with world.api.db.transaction() as conn:
        return conn.execute(sql).fetchall()
