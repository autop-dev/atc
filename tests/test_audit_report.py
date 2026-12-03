"""The audit report committed to the control repository by Autop Coder
(control spec 035 US6)."""

from __future__ import annotations

import datetime as dt
import logging

import httpx

from atc import actions
from atc.flows import audit_actions
from atc.logconfig import JsonFormatter
from tests.conftest import requires_db
from tests.runnerworld import _enrolled
from tests.test_audit_job import BOTH, P24, PLANTED, _report, _trigger

pytestmark = requires_db

CONTROL = "acme/control"
REPORT = "# Audit of P\n\nS1 0 · S2 1 · S3 0 · S4 0\n"


def _settle(api, alice, project, runner, report=REPORT, before=None):
    """Trigger, claim and settle one audit. The settlement runs the outbox
    (a background task of the finish route), so `before(job_id)` arranges
    GitHub and the plane's rows once the packet is built."""
    job_id = _trigger(alice, project).json()["id"]
    packet = runner.claim(**P24).json()["job"]
    assert packet["job_id"] == job_id
    if before is not None:
        before(job_id)
    r = runner.lease(packet, "complete", outcome=_report(report=report))
    assert r.status_code == 200, r.text
    assert r.json()["job_state"] == "succeeded"
    return job_id


def _rows(api, job_id):
    with api.db.transaction() as conn:
        return conn.execute(
            "SELECT id, dedup_key, group_key, state, attempts, repo_id, payload, "
            "result, last_error FROM plane_actions WHERE job_id = %s AND kind = %s",
            (job_id, audit_actions.REPORT_KIND),
        ).fetchall()


def _expected_path(job_id):
    today = dt.datetime.now(dt.UTC).date().isoformat()
    return f"audits/{today}/p-{job_id[:8]}.md", today


def _coder_installation(api):
    with api.db.transaction() as conn:
        return conn.execute(
            "SELECT installation_id FROM app_installations WHERE app = 'coder' "
            "AND account_id = 820"
        ).fetchone()["installation_id"]


# ── S6.1 ─────────────────────────────────────────────────────────────────────


def test_report_is_written_with_the_coder_token_at_the_expected_path(runner_world):
    api, alice, project = runner_world
    _info, runner = _enrolled(api, alice, repos=BOTH, **P24)
    job_id = _settle(api, alice, project, runner, report=f"{REPORT}leak {PLANTED}\n")
    path, today = _expected_path(job_id)
    (row,) = _rows(api, job_id)
    assert row["dedup_key"] == f"audit-report:{job_id}"
    assert row["group_key"] == f"job:{job_id}:report"  # apart from the filing
    assert row["repo_id"] == 8202
    assert row["payload"]["path"] == path
    assert PLANTED not in str(row["payload"])  # the stored report is redacted
    actions.run_due(api.app.state.services)
    (write,) = api.fake.content_writes
    assert write["app"] == "coder"
    assert write["installation_id"] == _coder_installation(api)
    assert (write["repo"], write["branch"], write["path"]) == (CONTROL, "main", path)
    assert write["message"] == f"audit: project audit report {today}"
    assert write["content"] == f"{REPORT}leak [redacted]\n"
    assert write["sha"] is None  # created
    (row,) = _rows(api, job_id)
    assert row["state"] == "done"
    assert row["result"] == {"path": path, "sha": write["commit"], "note": "created"}
    # A fresh token, narrowed to the control repository and `contents: write`.
    minted = [
        m for m in api.fake.minted if m.get("permissions") == {"contents": "write"}
    ]
    assert minted == [
        {
            "installation_id": _coder_installation(api),
            "repository_ids": [8202],
            "permissions": {"contents": "write"},
        }
    ]


def test_report_lands_on_the_live_default_branch_not_the_cached_one(runner_world):
    api, alice, project = runner_world
    _info, runner = _enrolled(api, alice, repos=BOTH, **P24)

    def renamed(_job_id):  # GitHub's default is now `trunk`; `main` remains
        with api.db.transaction() as conn:  # the plane's row names the old one
            conn.execute(
                "UPDATE github_repos SET default_branch = 'main' WHERE id = 8202"
            )
        api.fake.repo_default_branch[CONTROL] = "trunk"

    job_id = _settle(api, alice, project, runner, before=renamed)
    path, _today = _expected_path(job_id)
    actions.run_due(api.app.state.services)
    (write,) = api.fake.content_writes
    assert (write["repo"], write["branch"], write["path"]) == (CONTROL, "trunk", path)
    assert (CONTROL, "main", path) not in api.fake.files
    (row,) = _rows(api, job_id)
    assert row["state"] == "done"
    assert row["result"] == {"path": path, "sha": write["commit"], "note": "created"}


# ── S6.2 ─────────────────────────────────────────────────────────────────────


def test_unchanged_content_is_not_rewritten_and_changed_content_is_updated_with_sha(
    runner_world,
):
    from tests.fake_contents import blob_sha

    api, alice, project = runner_world
    _info, runner = _enrolled(api, alice, repos=BOTH, **P24)

    def present(job_id):  # already there, with the same text
        api.fake.files[(CONTROL, "main", _expected_path(job_id)[0])] = REPORT

    job_id = _settle(api, alice, project, runner, before=present)
    path, _today = _expected_path(job_id)
    svc = api.app.state.services
    actions.run_due(svc)
    assert api.fake.content_writes == []
    (row,) = _rows(api, job_id)
    assert row["state"] == "done"
    assert row["result"] == {
        "path": path,
        "sha": blob_sha(REPORT.encode()),
        "note": "unchanged",
    }
    # A retry of the same row (a reconciled run) finds it unchanged again;
    # with different content on the branch, it updates with the blob's sha.
    api.fake.files[(CONTROL, "main", path)] = "# An older report\n"
    with api.db.transaction() as conn:
        conn.execute(
            "UPDATE plane_actions SET state = 'pending', result = '{}'::jsonb, "
            "not_before = CURRENT_TIMESTAMP WHERE id = %s",
            (row["id"],),
        )
    actions.run_due(svc)
    (write,) = api.fake.content_writes
    assert write["sha"] == blob_sha(b"# An older report\n")
    assert write["content"] == REPORT
    (row,) = _rows(api, job_id)
    assert row["result"] == {"path": path, "sha": write["commit"], "note": "updated"}


# ── S6.3 ─────────────────────────────────────────────────────────────────────


def test_public_control_repository_or_inactive_coder_skips_the_write(runner_world):
    api, alice, project = runner_world
    _info, runner = _enrolled(api, alice, repos=BOTH, **P24)
    svc = api.app.state.services
    # Public at settlement: no report action at all, and the summary gets no path.
    with api.db.transaction() as conn:
        conn.execute("UPDATE github_repos SET private = FALSE WHERE id = 8202")
    public = _settle(api, alice, project, runner)
    assert _rows(api, public) == []
    # Private at settlement, public by the time the action runs.
    with api.db.transaction() as conn:
        conn.execute("UPDATE github_repos SET private = TRUE WHERE id = 8202")

    def published(_job_id):
        with api.db.transaction() as conn:
            conn.execute("UPDATE github_repos SET private = FALSE WHERE id = 8202")

    turned = _settle(api, alice, project, runner, before=published)
    actions.run_due(svc)
    (row,) = _rows(api, turned)
    assert (row["state"], row["last_error"]) == (
        "skipped",
        "the control repository is public",
    )

    # Made public on GitHub, the plane's cached row still private: GitHub's
    # live answer decides.
    def published_on_github(_job_id):
        api.fake.repo_private[CONTROL] = False

    with api.db.transaction() as conn:
        conn.execute("UPDATE github_repos SET private = TRUE WHERE id = 8202")
    stale = _settle(api, alice, project, runner, before=published_on_github)
    actions.run_due(svc)
    (row,) = _rows(api, stale)
    assert (row["state"], row["last_error"]) == (
        "skipped",
        "the control repository is public",
    )
    del api.fake.repo_private[CONTROL]
    # Private, but the Coder installation is suspended by the time it runs.
    with api.db.transaction() as conn:
        conn.execute("UPDATE github_repos SET private = TRUE WHERE id = 8202")

    def suspended(_job_id):
        with api.db.transaction() as conn:
            conn.execute(
                "UPDATE app_installations SET status = 'suspended' WHERE app = 'coder'"
            )

    inactive = _settle(api, alice, project, runner, before=suspended)
    actions.run_due(svc)
    (row,) = _rows(api, inactive)
    assert (row["state"], row["last_error"]) == (
        "skipped",
        "Autop Coder is not installed on the organisation",
    )

    # Active, but its repository selection no longer holds the control repo.
    def deselected(_job_id):
        with api.db.transaction() as conn:
            conn.execute(
                "UPDATE app_installations SET status = 'active' WHERE app = 'coder'"
            )
            conn.execute(
                "DELETE FROM installation_repos WHERE repo_id = 8202 AND "
                "installation_id = %s",
                (_coder_installation(api),),
            )

    with api.db.transaction() as conn:
        conn.execute(
            "UPDATE app_installations SET status = 'active' WHERE app = 'coder'"
        )
    uncovered = _settle(api, alice, project, runner, before=deselected)
    actions.run_due(svc)
    (row,) = _rows(api, uncovered)
    assert (row["state"], row["last_error"]) == (
        "skipped",
        "Autop Coder is not installed on the control repository",
    )
    assert api.fake.content_writes == []


# ── S6.4 ─────────────────────────────────────────────────────────────────────


def test_report_action_is_claimed_and_logs_no_token_or_body(runner_world, caplog):
    caplog.set_level(logging.DEBUG)
    api, alice, project = runner_world
    _info, runner = _enrolled(api, alice, repos=BOTH, **P24)

    def refused(job_id):  # a refusal whose body echoes a secret and the path
        path = _expected_path(job_id)[0]
        echoed = f"Invalid request for {path}: token {PLANTED}"
        api.fake.content_write_errors[(CONTROL, "main", path)] = httpx.Response(
            422, json={"message": echoed}
        )

    job_id = _settle(api, alice, project, runner, before=refused)
    path, _today = _expected_path(job_id)
    actions.run_due(api.app.state.services)
    (row,) = _rows(api, job_id)
    assert row["state"] == "failed" and row["attempts"] == 1  # claimed once
    assert row["last_error"] == (
        "GitHub returned 422 for PUT /repos/{repo}/contents/{path}"
    )
    assert api.fake.content_writes == []
    # An outage is retried under the outbox's claim, never written twice.
    del api.fake.content_write_errors[(CONTROL, "main", path)]
    with api.db.transaction() as conn:
        conn.execute(
            "UPDATE plane_actions SET state = 'pending', "
            "not_before = CURRENT_TIMESTAMP WHERE id = %s",
            (row["id"],),
        )
    api.fake.content_write_errors[(CONTROL, "main", path)] = 503
    actions.run_due(api.app.state.services)
    (row,) = _rows(api, job_id)
    assert row["state"] == "pending" and row["attempts"] == 2
    with api.db.transaction() as conn:
        conn.execute(
            "UPDATE plane_actions SET not_before = CURRENT_TIMESTAMP WHERE id = %s",
            (row["id"],),
        )
    del api.fake.content_write_errors[(CONTROL, "main", path)]
    actions.run_due(api.app.state.services)
    (row,) = _rows(api, job_id)
    assert row["state"] == "done" and row["attempts"] == 3
    assert len(api.fake.content_writes) == 1
    detail = alice.get(alice.ws(f"/jobs/{job_id}"))
    events = alice.get(alice.ws(f"/jobs/{job_id}/events"))
    with api.db.transaction() as conn:
        stored = conn.execute(
            "SELECT payload, result, last_error FROM plane_actions WHERE job_id = %s",
            (job_id,),
        ).fetchall()
        logged = conn.execute(
            "SELECT e.detail FROM job_events e JOIN attempts a ON a.id = e.attempt_id "
            "WHERE a.job_id = %s",
            (job_id,),
        ).fetchall()
    haystack = "\n".join(
        [
            detail.text,
            events.text,
            *(str(dict(r)) for r in stored),
            *(str(r["detail"]) for r in logged),
            *(f"{r.getMessage()} {r.exc_text or ''}" for r in caplog.records),
            *(JsonFormatter().format(r) for r in caplog.records),
        ]
    )
    assert api.fake.inst_tokens
    assert [t for t in api.fake.inst_tokens if t in haystack] == []
    assert PLANTED not in haystack and "Invalid request" not in haystack


def test_a_write_answer_without_a_commit_sha_never_completes_the_action(
    runner_world,
):
    api, alice, project = runner_world
    _info, runner = _enrolled(api, alice, repos=BOTH, **P24)

    def shaless(job_id):  # a 201 whose body carries no `commit.sha`
        path = _expected_path(job_id)[0]
        api.fake.content_write_errors[(CONTROL, "main", path)] = httpx.Response(
            201, json={"content": {"path": path}, "commit": {}}
        )

    job_id = _settle(api, alice, project, runner, before=shaless)
    actions.run_due(api.app.state.services)
    (row,) = _rows(api, job_id)
    assert row["state"] == "failed"
    assert row["result"] == {}
    assert row["last_error"] == (
        "GitHub returned 502 for PUT /repos/{repo}/contents/{path} (no commit sha)"
    )
