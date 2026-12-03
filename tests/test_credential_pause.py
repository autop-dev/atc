"""The credential hold and the one incident task (core 5885ecf, #464).

Ported from example-org/autopilot-core tests/test_project_pause.py
(`test_credential_pause_is_scoped_and_does_not_override_an_operator_pause`,
`test_load_paused_restores_a_durable_credential_hold`) and
tests/test_credential_incidents.py / test_dispatcher.py (one marker-backed
`human-task` per project/org/credential, reused on repeat, never duplicated
on an unreadable lookup). Autop adaptation under test: the hold *is* the
open `credential-invalid` incident row for (workspace, project, org) — no
separate pause state, no migration — so it survives a restart by
construction and clears with the incident (a token issued for the project,
or the operator's resume / "sweep now"). A tenant's manual pause is the
project's `status` and is never touched by it. The task is filed into the
project's control repo only (D41) by Autop ATC through the outbox.
"""

from __future__ import annotations

import datetime as dt

import pytest

from atc import scheduler
from atc.api import runner_v1
from atc.store import incidents
from tests.conftest import requires_db
from tests.world import SHA, World, run

pytestmark = requires_db

SCHEDULED = {
    "agents": {"flows": {"pr_review": {"runtime": "claude"}}},
    "scheduler": {"poll_minutes": 15, "max_agents": 1},
}
REFUSED = {
    "note": "credential_invalid: Autop refused the job credential",
    "credential": {
        "state": "credential_invalid",
        "detail": "Autop refused the job credential — repo not covered",
    },
}
AUTH_FAILED = {
    "run": run(
        False,
        subtype="publication_check_auth_failed",
        result="publication_check_auth_failed: branch='feat/issue-7'",
    ),
    "branch": "feat/issue-7",
    "credential": {
        "state": "publication_check_auth_failed",
        "detail": "remote query rc=128: HTTP 403 forbidden",
    },
}


@pytest.fixture(autouse=True)
def fast_poll(monkeypatch):
    monkeypatch.setattr(runner_v1, "CLAIM_POLL_SECONDS", 0.05)


def _issue(number, *labels, autop=True):
    return {
        "number": number,
        "state": "open",
        "body": "x",
        # Every board card here opts in to Autop; `autop=False` is a
        # person's own card.
        "labels": [{"name": n} for n in dict.fromkeys((*labels, *("autop",) * autop))],
        "node_id": f"I_{number}",
    }


@pytest.fixture
def world(api):
    fake = api.fake
    for n in (1, 7):
        fake.issues[("acme/app", n)] = _issue(n, "P1")
    fake.add_card("acme", 1, "acme/app", 1, status="Todo")
    fake.add_card("acme", 1, "acme/app", 7, status="In Progress")
    fake.add_pull("acme/app", 12, sha=SHA, ref="feat/issue-3")
    return World(api, SCHEDULED)


def _refuse(world):
    """One refused implement: the incident (and the hold) opens."""
    job = world.job("implement", issue=7)
    assert world.report(job, REFUSED, "fail", effect_free=True).status_code == 200
    return job


def _incident(api, cause=incidents.CREDENTIAL_INVALID):
    with api.db.transaction() as conn:
        row = conn.execute(
            "SELECT status, evidence FROM escalations WHERE reason = %s", (cause,)
        ).fetchone()
    return dict(row) if row else None


def _implements_for(api, target):
    with api.db.transaction() as conn:
        return conn.execute(
            "SELECT id FROM jobs WHERE kind = 'implement' AND target = %s", (target,)
        ).fetchall()


def _svc(api):
    return api.app.state.services


# ── the hold (scheduler.py pause_for_credential_failure / is_paused) ────────


def test_an_open_credential_incident_holds_the_scheduler_sweep(world, api):
    _refuse(world)
    assert _incident(api)["status"] == "open"
    # Held: no sweep, and no due stamp consumed (the core's due_projects skip).
    assert scheduler.sweep_due(_svc(api)) is None
    assert _implements_for(api, "acme/app#1") == []
    # A token issued for the project (here a webhook-driven fix) is the
    # credential working again: the automatic hold lifts with the incident.
    fix = world.job("ci_fix", pr=12)
    assert world.runner.lease(fix, "token").status_code == 200
    assert _incident(api)["status"] == "resolved"
    swept = scheduler.sweep_due(_svc(api))
    assert swept["project"] == world.project and swept["state"] == "succeeded"
    assert len(_implements_for(api, "acme/app#1")) == 1


def test_the_hold_is_keyed_by_the_projects_org_and_the_invalid_cause(world, api):
    ws, pid = world.workspace_id, world.project
    with api.db.transaction() as conn:
        # Another org's incident (not this org-bound project's) and an
        # auth-proof incident do not hold it: only `credential-invalid` for
        # (workspace, project, org) does; `unavailable` and `fenced` never
        # open an incident at all.
        for org, cause in (
            ("other", incidents.CREDENTIAL_INVALID),
            ("acme", incidents.PUBLICATION_AUTH),
        ):
            incidents.record(
                conn, ws, pid, org, cause, detail="x", repo="acme/app", job_id="j"
            )
        assert not incidents.held(conn, ws, pid)
    assert scheduler.sweep_due(_svc(api))["project"] == pid


def test_a_held_project_gets_no_retro(api):
    world = World(api, {**SCHEDULED, "scheduler": {"poll_minutes": 0, "retro_hour": 2}})
    with api.db.transaction() as conn:
        incidents.record(
            conn,
            world.workspace_id,
            world.project,
            "acme",
            incidents.CREDENTIAL_INVALID,
            detail="x",
            repo="acme/app",
            job_id="j",
        )
    now = dt.datetime.now(dt.UTC).replace(hour=3)
    assert scheduler.retros_due(_svc(api), now) == 0


def test_the_operators_resume_clears_every_credential_hold(world, api):
    _refuse(world)
    url = world.who.ws(f"/projects/{world.project}")
    # Pausing is not a resume: the hold stays.
    assert world.who.patch(url, json={"status": "paused"}).status_code == 200
    assert _incident(api)["status"] == "open"
    # The core's Start (`resume_credential_pauses`): the operator's explicit
    # acknowledgement; every dispatch still preflights before an agent runs.
    assert world.who.patch(url, json={"status": "active"}).status_code == 200
    assert _incident(api)["status"] == "resolved"
    with api.db.transaction() as conn:
        (audit,) = conn.execute(
            "SELECT detail FROM audit_log WHERE action = 'credential_incident_cleared'"
        ).fetchall()
    assert audit["detail"]["by"] == "operator"
    assert scheduler.sweep_due(_svc(api))["project"] == world.project


def test_sweep_now_is_an_operator_resume_too(world, api):
    _refuse(world)
    r = world.who.post(world.who.ws(f"/projects/{world.project}/sweep"))
    assert r.status_code == 202
    assert _incident(api)["status"] == "resolved"
    assert scheduler.sweep_due(_svc(api))["project"] == world.project


def test_a_token_clear_leaves_a_manual_pause_alone(world, api):
    """The core: a healthy probe clears only its own automatic hold and
    cannot silently undo an operator's explicit pause."""
    _refuse(world)
    url = world.who.ws(f"/projects/{world.project}")
    world.who.patch(url, json={"status": "paused"})
    with api.db.transaction() as conn:
        # What `publishing_token` does for an issued token.
        assert incidents.clear(
            conn,
            world.workspace_id,
            world.project,
            "acme",
            incidents.CREDENTIAL_INVALID,
        )
    assert world.who.get(url).json()["status"] == "paused"
    assert scheduler.sweep_due(_svc(api)) is None


# ── one incident task (dispatcher.py file_credential_human_task) ────────────


def _tasks(api):
    return [
        i
        for (repo, _n), i in api.fake.issues.items()
        if any(label["name"] == "human-task" for label in i.get("labels") or [])
    ]


def test_an_opened_incident_files_one_human_task_into_the_control_repo(world, api):
    first = _refuse(world)
    (planned,) = [
        a for a in world.actions(first["job_id"]) if a["kind"] == "incident_task"
    ]
    assert planned["repo_id"] == 8802  # acme/control (D41)
    world.run_actions()
    (task,) = _tasks(api)
    created = world.writes("create_issue")
    assert [w["repo"] for w in created] == ["acme/control"]
    assert created[0]["app"] == "atc"
    assert task["title"] == "Human task: restore the Git credential for p (acme)"
    assert "<!-- autop:credential-incident:" in task["body"]
    assert "repo not covered" in task["body"]
    # A repeat only counts: no second task is planned.
    second = world.job("implement", issue=7)
    world.report(second, REFUSED, "fail", effect_free=True)
    assert not [
        a for a in world.actions(second["job_id"]) if a["kind"] == "incident_task"
    ]
    assert _incident(api)["evidence"]["count"] == 2


def test_a_reopened_incident_reuses_the_open_task_by_marker(world, api):
    _refuse(world)
    world.run_actions()
    fix = world.job("ci_fix", pr=12)
    world.runner.lease(fix, "token")  # clears
    world.report(fix, REFUSED, "fail", effect_free=True)  # re-opens
    world.run_actions()
    assert len(_tasks(api)) == 1
    assert len(world.writes("create_issue")) == 1
    # Once a human closes it, the next opening files a fresh one.
    next(iter(_tasks(api)))["state"] = "closed"
    fix2 = world.job("ci_fix", pr=12)
    world.runner.lease(fix2, "token")
    world.report(fix2, REFUSED, "fail", effect_free=True)
    world.run_actions()
    assert len(world.writes("create_issue")) == 2


def test_each_cause_has_its_own_task(world, api):
    _refuse(world)
    job = world.job("implement", issue=1)
    world.report(job, AUTH_FAILED, "fail")
    world.run_actions()
    markers = {t["body"].splitlines()[0] for t in _tasks(api)}
    assert len(markers) == 2
    (auth,) = [t for t in _tasks(api) if "publication proof" in t["body"]]
    assert "HTTP 403" in auth["body"]
    assert (
        auth["title"]
        == "Human task: publication proof cannot authenticate for p (acme)"
    )


def test_an_unreadable_task_lookup_never_files_a_duplicate(world, api, monkeypatch):
    from atc.github import client as gh

    real = gh.GitHubClient.paginate_list

    def broken(self, path, **kw):
        if "labels=human-task" in path:
            raise gh.GitHubError(403, "GET issues")
        return real(self, path, **kw)

    monkeypatch.setattr(gh.GitHubClient, "paginate_list", broken)
    job = _refuse(world)  # the report's background run executes the outbox
    world.run_actions()
    assert world.writes("create_issue") == []
    (task,) = [a for a in world.actions(job["job_id"]) if a["kind"] == "incident_task"]
    assert task["state"] == "failed"
