"""A direct story PR waits for its epic's coordinated release."""

from __future__ import annotations

import types

import pytest

from atc.flows import (
    deploy_gate,
    epic_findings,
    epic_release_hold,
    findings_gate,
    targetmerge,
)
from atc.github import issues
from atc.store import counters
from tests.conftest import requires_db
from tests.test_sweep import SCHEDULED, issue, run_sweep
from tests.world import SHA, World

DOCS = {
    "id": 8811,
    "full_name": "acme/docs",
    "private": True,
    "node_id": "R_docs",
    "default_branch": "main",
}


@requires_db
def test_reconcile_states_and_dedup(api):
    world = World(api, {}, extra_repos=(DOCS,))
    ws, pid = world.workspace_id, world.project
    with api.db.transaction() as conn:
        first = epic_release_hold.reconcile(
            conn, ws, pid, repo_id=DOCS["id"], repo="acme/docs", pr=7, head=SHA
        )
        assert first[0].payload == {
            "kind": "epic-release",
            "state": "pending",
            "description": "Waits for the epic's release set",
            "sha": SHA,
        }
        assert issues.status_context(first[0].payload["kind"]) == "Autop / epic-release"
        assert (
            epic_release_hold.reconcile(
                conn, ws, pid, repo_id=DOCS["id"], repo="acme/docs", pr=7, head=SHA
            )
            == []
        )
        moved = epic_release_hold.reconcile(
            conn, ws, pid, repo_id=DOCS["id"], repo="acme/docs", pr=7, head="b" * 40
        )
        assert moved[0].payload["state"] == "pending"
        released = epic_release_hold.reconcile(
            conn,
            ws,
            pid,
            repo_id=DOCS["id"],
            repo="acme/docs",
            pr=7,
            head="b" * 40,
            release=True,
        )
        assert released[0].payload["state"] == "success"
        kept = epic_release_hold.reconcile(
            conn, ws, pid, repo_id=DOCS["id"], repo="acme/docs", pr=7, head="c" * 40
        )
        assert kept[0].payload["state"] == "success"
        assert epic_release_hold.released(conn, ws, pid, "acme/docs", 7)


def _cards(*, draft=False):
    epic = {
        "ref": "acme/control#1",
        "repo": "acme/control",
        "number": 1,
        "state": "OPEN",
        "labels": {"epic"},
        "body": "Integration branch: epic/x\nDirect repositories: acme/docs",
    }
    story = {
        "ref": "acme/docs#5",
        "repo": "acme/docs",
        "number": 5,
        "state": "OPEN",
        "labels": {"autop"},
        "parent": epic["ref"],
        "prs": [{"number": 7, "state": "OPEN", "is_draft": draft, "base": "main"}],
    }
    return [epic, story]


def _rows(head=SHA):
    return {
        "acme/docs": [
            {
                "number": 7,
                "state": "OPEN",
                "baseRefName": "main",
                "headRefOid": head,
            }
        ]
    }


def _sweep_family(api, *, draft=False, blocker=False):
    world = World(api, SCHEDULED, extra_repos=(DOCS,))
    body = "Integration branch: epic/x\nDirect repositories: acme/docs"
    if blocker:
        body += "\nBlocked-by: acme/control#2"
    parent = issue(1, "epic", body=body)
    parent["repository_url"] = "https://api.github.test/repos/acme/control"
    story = issue(5, "P1", state="closed")
    sibling = issue(6, "P1")
    api.fake.issues[("acme/control", 1)] = parent
    api.fake.issues[("acme/docs", 5)] = story
    api.fake.issues[("acme/app", 6)] = sibling
    api.fake.parents[("acme/docs", 5)] = parent
    api.fake.parents[("acme/app", 6)] = parent
    api.fake.subs[("acme/control", 1)] = [
        {"number": 5, "state": "closed"},
        {"number": 6, "state": "open"},
    ]
    api.fake.add_card("acme", 1, "acme/control", 1, status="Todo")
    api.fake.add_card("acme", 1, "acme/docs", 5, status="Done")
    api.fake.add_card("acme", 1, "acme/app", 6, status="In Progress")
    pull = api.fake.add_pull("acme/docs", 7, sha=SHA, ref="feat/issue-5", draft=draft)
    pull["closes"] = [5]
    if blocker:
        api.fake.issues[("acme/control", 2)] = issue(2, "human-task")
    return world


def _statuses(api, context):
    return [
        status
        for status in api.fake.statuses.get(("acme/docs", SHA), [])
        if status["context"] == context
    ]


@pytest.mark.parametrize("draft", [False, True])
@requires_db
def test_the_sweep_posts_a_pending_hold_on_an_open_direct_pr(api, draft):
    world = _sweep_family(api, draft=draft)

    run_sweep(world)
    with api.db.transaction() as conn:
        record = counters.evidence(
            conn,
            world.workspace_id,
            world.project,
            epic_release_hold.key("acme/docs", 7),
        )
    assert record == {"state": "pending", "sha": SHA, "version": 1}
    assert [status["state"] for status in _statuses(api, "Autop / epic-release")] == [
        "pending"
    ]

    run_sweep(world)
    assert [status["state"] for status in _statuses(api, "Autop / epic-release")] == [
        "pending"
    ]


def test_consider_holds_a_direct_pr_until_released(monkeypatch):
    pr = {"number": 7, "baseRefName": "main", "headRefName": "feat/issue-5"}
    reviewer = types.SimpleNamespace(slug="autop-reviewer")
    ctx = types.SimpleNamespace(
        config={"automerge": {"target": [{"base": "main"}]}},
        svc=types.SimpleNamespace(apps={"reviewer": reviewer}, github=object()),
        token="token",
    )
    monkeypatch.setattr(targetmerge, "detail", lambda *a: dict(pr))
    monkeypatch.setattr(targetmerge, "_orphaned_statuses", lambda *a: [])
    monkeypatch.setattr(targetmerge.epic_routing, "check_pr", lambda *a: "")
    monkeypatch.setattr(targetmerge.epic_routing, "direct_story", lambda *a: True)
    monkeypatch.setattr(targetmerge, "_resume_withheld_review", lambda *a: None)
    monkeypatch.setattr(targetmerge, "_request_designated_human", lambda *a: False)
    monkeypatch.setattr(targetmerge, "_record", lambda *a: None)
    monkeypatch.setattr(targetmerge, "_epic_release_released", lambda *a: False)
    assert targetmerge.consider(ctx, DOCS["id"], "acme/docs", 7) == (
        "wait:epic-release-pending"
    )
    monkeypatch.setattr(targetmerge, "_epic_release_released", lambda *a: True)
    monkeypatch.setattr(targetmerge, "_deploy_gate_pending", lambda *a: True)
    assert targetmerge.consider(ctx, DOCS["id"], "acme/docs", 7) == (
        "wait:deploy-blockers-pending"
    )
    monkeypatch.setattr(targetmerge.epic_routing, "direct_story", lambda *a: False)
    assert targetmerge.consider(ctx, DOCS["id"], "acme/docs", 7) == (
        "wait:deploy-blockers-pending"
    )


@requires_db
def test_an_open_deploy_blocker_gates_a_direct_pr(api):
    world = _sweep_family(api, blocker=True)

    run_sweep(world)

    (status,) = _statuses(api, "Autop / deploy-blockers")
    assert status["state"] == "pending"
    with api.db.transaction() as conn:
        record = counters.evidence(
            conn,
            world.workspace_id,
            world.project,
            deploy_gate.key("acme/docs", 7),
        )
    assert record["state"] == "pending"
    assert record["refs"] == ["acme/control#2"]


@requires_db
def test_an_unresolved_finding_gates_a_direct_pr(api):
    world = _sweep_family(api)
    api.fake.issues[("acme/docs", 8)] = issue(8, "bug")
    with api.db.transaction() as conn:
        counters.set_evidence(
            conn,
            world.workspace_id,
            world.project,
            epic_findings.record_key("acme/control#1"),
            {
                "findings": {
                    "f1": {
                        "repo": "acme/docs",
                        "title": "A finding",
                        "round": 1,
                        "issue": 8,
                    }
                }
            },
        )

    run_sweep(world)

    (status,) = _statuses(api, "Autop / epic-findings")
    assert status["state"] == "pending"
    with api.db.transaction() as conn:
        record = counters.evidence(
            conn,
            world.workspace_id,
            world.project,
            findings_gate.key("acme/docs", 7),
        )
    assert record["state"] == "pending"
    assert record["refs"] == ["acme/docs#8"]
