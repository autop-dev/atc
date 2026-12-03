"""Plane side of `epic_finalize` and `retro` before dispatch (D38).

epic_finalize: the core's execution-time re-checks (open `Blocked-by:` refs
fail closed, the integration branch must exist, an already-merged branch is a
no-op) run on the plane as Autop ATC. retro: the evidence packet is compiled
from the plane's own job history, bounded as in the core, workspace-scoped,
and the only allowed proposal target is the project's control repo.
"""

from __future__ import annotations

import datetime as dt
import json
import uuid

import pytest

from atc.flows import epic, retro
from tests.conftest import requires_db

pytestmark = requires_db

ACME = {"id": 880, "login": "acme", "type": "Organization"}
APP = {"id": 8801, "full_name": "acme/app", "private": True}
CONTROL = {"id": 8802, "full_name": "acme/control", "private": True}


@pytest.fixture
def alice(api):
    fake = api.fake
    fake.add_user("alice", 42)
    fake.set_role("acme", "alice", "admin")
    fake.add_board("acme", 1, "PVT_1")
    api.install_all(8810, ACME, [APP, CONTROL])
    who = api.sign_in("alice")
    body = {
        "name": "P",
        "slug": "p",
        "org_id": ACME["id"],
        "board_number": 1,
        "control_repo_id": CONTROL["id"],
        "repo_ids": [APP["id"]],
    }
    project = who.post(who.ws("/projects"), json=body).json()
    return who, project["id"]


def _create(who, project, kind, **body):
    return who.post(who.ws(f"/projects/{project}/jobs"), json={"kind": kind, **body})


def _row(api, job_id):
    with api.db.transaction() as conn:
        return conn.execute(
            "SELECT packet, repo_id, runtime, mutating FROM jobs WHERE id = %s",
            (job_id,),
        ).fetchone()


# ── epic_finalize ────────────────────────────────────────────────────────────


def test_parse_blockers_is_the_cores():
    body = "Plan\nBlocked-by: #3, acme/infra#9\nblocked by: #4\nnot blocked-by #5"
    assert epic.parse_blockers(body, "acme/app") == [
        "acme/app#3",
        "acme/infra#9",
        "acme/app#4",
    ]


def test_an_epic_with_a_live_branch_and_no_blockers_becomes_a_job(api, alice):
    who, project = alice
    api.fake.issues[("acme/app", 5)] = {
        "number": 5,
        "body": "Integration branch: `epic/export`\nBlocked-by: #3",
        "labels": [],
    }
    api.fake.issues[("acme/app", 3)] = {"number": 3, "state": "closed", "body": ""}
    api.fake.branches.add(("acme/app", "epic/export"))
    r = _create(who, project, "epic_finalize", repo_id=APP["id"], issue=5)
    assert r.status_code == 201, r.text
    row = _row(api, r.json()["id"])
    assert row["packet"]["branch"] == "epic/export" and row["packet"]["issue"] == 5
    assert row["packet"]["route"]["full"]["model"] == "sonnet"
    assert row["packet"]["conventions"]["label"] == "autop"
    assert row["mutating"] is True


@pytest.mark.parametrize("blocker", [{"state": "open"}, None])
def test_open_or_unreadable_blockers_defer_the_finalize(api, alice, blocker):
    who, project = alice
    api.fake.issues[("acme/app", 5)] = {
        "number": 5,
        "body": "Integration branch: epic/export\nBlocked-by: #3",
    }
    if blocker is not None:
        api.fake.issues[("acme/app", 3)] = {"number": 3, "body": "", **blocker}
    api.fake.branches.add(("acme/app", "epic/export"))
    r = _create(who, project, "epic_finalize", repo_id=APP["id"], issue=5)
    assert r.status_code == 422 and "open blockers: acme/app#3" in r.text


def test_a_missing_branch_is_merged_or_needs_a_human(api, alice):
    who, project = alice
    api.fake.issues[("acme/app", 5)] = {"number": 5, "body": ""}
    r = _create(
        who, project, "epic_finalize", repo_id=APP["id"], issue=5, branch="epic/x"
    )
    assert r.status_code == 422 and "cannot find integration branch" in r.text
    api.fake.pull_list["acme/app"] = [
        {"number": 40, "merged_at": "2026-01-01T00:00:00Z", "head": {"ref": "epic/x"}}
    ]
    r = _create(
        who, project, "epic_finalize", repo_id=APP["id"], issue=5, branch="epic/x"
    )
    assert r.status_code == 422 and "already merged via PR #40" in r.text


# ── retro ────────────────────────────────────────────────────────────────────


def test_astra_retro_requires_protocol_7_and_no_repository(api, alice):
    from tests.runnerworld import _enrolled

    who, project = alice
    config = {
        "agents": {
            "flows": {
                "retro": {
                    "runtime": "codex",
                    "model": "gpt-6-astra",
                    "effort": "high",
                }
            }
        }
    }
    r = who.patch(who.ws(f"/projects/{project}"), json={"config": config})
    assert r.status_code == 200, r.text
    repos = ("acme/app", "acme/control")
    _, old = _enrolled(api, who, "old", repos=repos, runtimes=["codex"])
    # A protocol-6 runner is refused at the floor (16, spec 027).
    assert old.register(protocol_max=6, repos_ready=list(repos)).status_code == 426
    _, new = _enrolled(api, who, "new", repos=repos, runtimes=["codex"])
    new.register(runtimes_ready=["codex"], repos_ready=list(repos))
    r = _create(who, project, "retro")
    assert r.status_code == 201, r.text
    row = _row(api, r.json()["id"])
    assert row["runtime"] == "codex"
    assert row["repo_id"] is None and row["mutating"] is False
    assert row["packet"]["min_protocol"] == 7
    assert old.claim(protocol_max=6, wait_seconds=0).status_code == 426
    claim = new.claim(wait_seconds=0)
    assert claim.status_code == 200, claim.text
    assert claim.json()["job"]["job_id"] == r.json()["id"]


def _terminal_job(api, who, project, kind, state, outcome, *, when=None):
    job_id = str(uuid.uuid4())
    when = when or dt.datetime.now(dt.UTC) - dt.timedelta(hours=1)
    with api.db.transaction() as conn:
        conn.execute(
            "INSERT INTO jobs (id, workspace_id, project_id, idempotency_key, kind, "
            "target, priority, state, repo_id, created_at, updated_at) VALUES "
            "(%s, %s, %s, %s, %s, 't', 'P1', %s, %s, %s, %s)",
            (
                job_id,
                who.workspace_id,
                project,
                f"k-{job_id}",
                kind,
                state,
                APP["id"],
                when,
                when,
            ),
        )
        conn.execute(
            "INSERT INTO attempts (id, workspace_id, job_id, ordinal, runner_id, "
            "state, outcome) VALUES (gen_random_uuid(), %s, %s, 1, 'r', 'failed', %s)",
            (who.workspace_id, job_id, json.dumps(outcome)),
        )
    return job_id


def test_retro_evidence_is_the_projects_failures_in_the_window(api, alice):
    who, project = alice
    _terminal_job(api, who, project, "ci_fix", "failed", {"run": {"headline": "flaky"}})
    _terminal_job(api, who, project, "implement", "succeeded", {})
    _terminal_job(
        api,
        who,
        project,
        "address_review",
        "failed",
        {"note": "old"},
        when=dt.datetime.now(dt.UTC) - dt.timedelta(days=3),
    )
    r = _create(who, project, "retro")
    assert r.status_code == 201, r.text
    row = _row(api, r.json()["id"])
    packet = row["packet"]
    (incident,) = packet["evidence"]["incidents"]
    assert incident["kind"] == "ci_fix" and incident["reason"] == "flaky"
    assert incident["repo"] == "acme/app" and incident["transcript"] == ""
    assert incident["attempts"] == 1
    assert packet["allowed_repos"] == ["acme/control"]
    # No clone and no token: any runner of the workspace can analyse it.
    assert row["repo_id"] is None and row["runtime"] == "claude"
    assert row["mutating"] is False


def test_retro_evidence_is_bounded(api, alice, monkeypatch):
    who, project = alice
    monkeypatch.setattr(retro, "MAX_INCIDENTS", 2)
    for _ in range(3):
        _terminal_job(api, who, project, "ci_fix", "failed", {"note": "x"})
    r = _create(who, project, "retro")
    evidence = _row(api, r.json()["id"])["packet"]["evidence"]
    assert len(evidence["incidents"]) == 2 and evidence["truncated"] is True


def test_retro_never_sees_another_workspaces_history(api, alice):
    who, project = alice
    api.fake.add_user("mallory", 66)
    mallory = api.sign_in("mallory")
    with api.db.transaction() as conn:
        other = conn.execute(
            "SELECT id FROM projects WHERE workspace_id <> %s", (who.workspace_id,)
        ).fetchone()
    assert other is None  # mallory has no project; her workspace is empty
    _terminal_job(api, who, project, "ci_fix", "failed", {"note": "alice-only"})
    r = mallory.post(
        f"/api/v1/workspaces/{mallory.workspace_id}/projects/{project}/jobs",
        json={"kind": "retro"},
    )
    assert r.status_code == 404
