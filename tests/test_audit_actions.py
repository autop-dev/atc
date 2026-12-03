"""Audit findings filed as issues, deduplicated, and the run's summary issue
(control spec 035 US5)."""

from __future__ import annotations

import datetime as dt
import threading
import time

import pytest

from atc import actions
from atc.flows import audit, audit_actions
from atc.store import actions as outbox
from tests.conftest import requires_db
from tests.runnerworld import _enrolled
from tests.test_audit_job import BOTH, P24, _report, _trigger
from tests.test_audit_report import _expected_path

pytestmark = requires_db

API = "acme/api"
CONTROL = "acme/control"


def _f(fid, severity, **over):
    """A finding whose fingerprint is the one its fields hash to (only those
    survive the plane's masking, `audit.mask_report`)."""
    f = {
        "id": fid,
        "repo": API,
        "path": f"src/{fid}.py",
        "line": 7,
        "category": "ci-cd-and-branch-protection",
        "rule": f"rule-{fid}",
        "severity": severity,
        "title": f"Finding {fid}",
        "evidence": "uses: actions/checkout",
        "recommendation": "Pin the action by commit. Then review the workflow.",
        "confidence": "high",
    } | over
    f["fingerprint"] = audit.fingerprint_of(f)
    return f


def _settle(api, alice, project, runner, findings, before=None, **over):
    job_id = _trigger(alice, project).json()["id"]
    packet = runner.claim(**P24).json()["job"]
    assert packet["job_id"] == job_id
    if before is not None:
        before(job_id)
    outcome = _report(findings=findings, **over)
    r = runner.lease(packet, "complete", outcome=outcome)
    assert r.status_code == 200, r.text
    assert r.json()["job_state"] == "succeeded"
    actions.run_due(api.app.state.services)
    return job_id


def _private(api, repo_id, private):
    with api.db.transaction() as conn:
        conn.execute(
            "UPDATE github_repos SET private = %s WHERE id = %s", (private, repo_id)
        )


def _rows(api, job_id, kind=None):
    with api.db.transaction() as conn:
        return conn.execute(
            "SELECT kind, dedup_key, state, repo_id, payload, result, last_error "
            "FROM plane_actions WHERE job_id = %s AND kind = ANY(%s) ORDER BY id",
            (job_id, [kind] if kind else ["audit_file", "audit_summary"]),
        ).fetchall()


def _created(api, repo=None):
    return {
        (k[0], k[1]): i
        for k, i in api.fake.issues.items()
        if repo is None or k[0] == repo
    }


def _by_title(api, title):
    hits = [(k, i) for k, i in api.fake.issues.items() if i["title"] == title]
    assert len(hits) == 1, (title, [i["title"] for i in api.fake.issues.values()])
    return hits[0]


def _labels(issue):
    return {label["name"] for label in issue["labels"]}


def _summary(api):
    hits = [
        i for i in api.fake.issues.values() if i["title"].startswith("Audit summary ")
    ]
    assert len(hits) == 1
    return hits[0]


def _today():
    return dt.datetime.now(dt.UTC).date().isoformat()


# ── S5.1, S5.5 ───────────────────────────────────────────────────────────────


def test_findings_at_or_above_floor_become_labelled_issues(runner_world):
    api, alice, project = runner_world
    _info, runner = _enrolled(api, alice, repos=BOTH, **P24)
    s1 = _f("a", "S1", category="secrets-and-credentials")
    s2 = _f("b", "S2", category="authentication-and-sessions")
    job_id = _settle(api, alice, project, runner, [s1, s2])
    (key1, one) = _by_title(api, "Audit S1: Finding a")
    (key2, two) = _by_title(api, "Audit S2: Finding b")
    assert key1[0] == key2[0] == API
    assert _labels(one) == {"autop", "audit", "P1", "security", "needs-human"}
    assert _labels(two) == {"autop", "audit", "P2", "security"}
    body = one["body"]
    assert "## Problem\nsecrets-and-credentials · S1 · confidence high · " in body
    assert "rule `rule-a`" in body
    assert f"Repository `{API}`, `src/a.py` line 7:" in body
    assert "> uses: actions/checkout" in body
    assert "Pin the action by commit. Then review the workflow." in body
    assert "## Acceptance criteria\n- [ ] Pin the action by commit.\n" in body
    assert "- [ ] The evidence at `src/a.py` no longer shows this finding" in body
    assert f"/jobs/{job_id}" in body
    assert f"\nAudit-finding: {s1['fingerprint']}\nAudit-run: {job_id}\n" in body
    files = _rows(api, job_id, "audit_file")
    assert [r["dedup_key"] for r in files] == [
        f"audit-finding:{job_id}:{s1['fingerprint']}",
        f"audit-finding:{job_id}:{s2['fingerprint']}",
    ]
    assert [r["state"] for r in files] == ["done", "done"]
    assert [r["result"]["note"] for r in files] == [
        f"filed #{key1[1]}",
        f"filed #{key2[1]}",
    ]
    summary = _summary(api)
    assert summary["title"] == f"Audit summary {_today()}"
    assert _labels(summary) == {"audit"}  # never `autop`
    assert f"- {API}#{key1[1]} — Audit S1: Finding a" in summary["body"]
    assert f"- {API}#{key2[1]} — Audit S2: Finding b" in summary["body"]


def test_below_floor_findings_only_reach_the_summary(runner_world):
    api, alice, project = runner_world
    _info, runner = _enrolled(api, alice, repos=BOTH, **P24)
    s2, s3 = _f("b", "S2"), _f("c", "S3")
    job_id = _settle(api, alice, project, runner, [s2, s3])
    titles = sorted(i["title"] for i in api.fake.issues.values())
    assert titles == ["Audit S2: Finding b", f"Audit summary {_today()}"]
    body = _summary(api)["body"]
    assert "S1 0 · S2 1 · S3 1 · S4 0 · floor S2 · 0 findings dropped" in body
    assert (
        f"## Below the floor\n- S3 · {API} · `src/c.py` · Finding c · `rule-c`" in body
    )
    assert "## Report\n`audits/" in body and f"/jobs/{job_id}" in body
    assert body.rstrip().endswith(f"Audit-run: {job_id}")
    (summary,) = _rows(api, job_id, "audit_summary")
    assert summary["dedup_key"] == f"audit-summary:{job_id}"
    assert summary["repo_id"] == 8202


# ── S5.2, S5.3 ───────────────────────────────────────────────────────────────


def test_public_repository_s1_s2_go_to_the_control_repository(runner_world):
    api, alice, project = runner_world
    _private(api, 8201, False)
    _info, runner = _enrolled(api, alice, repos=BOTH, **P24)
    s2, s3 = _f("b", "S2"), _f("c", "S3")
    job_id = _settle(api, alice, project, runner, [s2, s3])
    (key, moved) = _by_title(api, f"Audit S2 [{API}]: Finding b")
    assert key[0] == CONTROL
    assert _labels(moved) == {"autop", "audit", "P2"}
    assert _created(api, API) == {}  # nothing in the public repository
    body = _summary(api)["body"]
    assert (
        "## Filed in the control repository (public repository findings)\n"
        f"- {CONTROL}#{key[1]} — Audit S2 [{API}]: Finding b"
    ) in body
    (row,) = _rows(api, job_id, "audit_file")
    assert row["repo_id"] == 8202 and row["payload"]["redirected"] is True


def test_public_s3_at_the_floor_is_filed_in_its_own_repository(runner_world):
    api, alice, project = runner_world
    _private(api, 8201, False)
    config = {"audit": {"floor": "S3"}}
    r = alice.patch(alice.ws(f"/projects/{project}"), json={"config": config})
    assert r.status_code == 200, r.text
    _info, runner = _enrolled(api, alice, repos=BOTH, **P24)
    _settle(api, alice, project, runner, [_f("c", "S3")])
    (key, issue) = _by_title(api, "Audit S3: Finding c")
    assert key[0] == API and _labels(issue) == {"autop", "audit", "P3"}


def test_public_control_repository_withholds_s1_s2_with_counts_only(runner_world):
    api, alice, project = runner_world
    _private(api, 8202, False)
    _info, runner = _enrolled(api, alice, repos=BOTH, **P24)
    findings = [_f("a", "S1"), _f("b", "S2"), _f("d", "S2")]
    job_id = _settle(api, alice, project, runner, findings)
    issues = list(api.fake.issues.items())
    assert [k[0] for k, _i in issues] == [CONTROL]  # the summary only
    body = _summary(api)["body"]
    assert (
        "## Withheld (the control repository is public; counts only)\n"
        f"- {API}: 1 \u00d7 S1, 2 \u00d7 S2"
    ) in body
    for f in findings:  # no path, no title, no fingerprint
        assert f["path"] not in body and f["title"] not in body
        assert f["fingerprint"] not in body
    assert _rows(api, job_id, "audit_file") == []
    with api.db.transaction() as conn:
        note = conn.execute(
            "SELECT note FROM jobs WHERE id = %s", (job_id,)
        ).fetchone()["note"]
    assert note.endswith("S1/S2 withheld: control repository is public")


def test_unknown_repository_finding_is_dropped_and_counted(runner_world):
    api, alice, project = runner_world
    _info, runner = _enrolled(api, alice, repos=BOTH, **P24)
    stray = _f("x", "S1", repo="acme/elsewhere")
    job_id = _settle(api, alice, project, runner, [stray, _f("b", "S2")])
    assert all("elsewhere" not in k[0] for k in api.fake.issues)
    assert [r["payload"]["finding"]["id"] for r in _rows(api, job_id, "audit_file")]
    body = _summary(api)["body"]
    assert "· 1 findings dropped" in body
    assert "Finding x" not in body


# ── S5.4 ─────────────────────────────────────────────────────────────────────


def _seed(api, number, fingerprint, state, reason=None, repo=API):
    api.fake.issues[(repo, number)] = {
        "id": 700_000 + number,
        "number": number,
        "node_id": f"I_{number}",
        "title": "Audit S2: Finding b",
        "body": f"## Problem\n…\n\nAudit-finding: {fingerprint}\nAudit-run: old\n",
        "state": state,
        "state_reason": reason,
        "closed_at": "2026-09-01T10:00:00Z" if state == "closed" else None,
        "labels": [{"name": "audit"}, {"name": "autop"}],
    }


def test_open_and_not_planned_issues_are_not_refiled(runner_world):
    api, alice, project = runner_world
    _info, runner = _enrolled(api, alice, repos=BOTH, **P24)
    s2, s1 = _f("b", "S2"), _f("a", "S1")

    def seeded(_job_id):
        _seed(api, 41, s2["fingerprint"], "open")
        _seed(api, 42, s1["fingerprint"], "closed", "not_planned")

    job_id = _settle(api, alice, project, runner, [s1, s2], before=seeded)
    assert [w for w in api.fake.writes if w["what"] == "create_issue"] == [
        w
        for w in api.fake.writes
        if w["what"] == "create_issue" and w["body"]["title"].startswith("Audit summ")
    ]
    files = _rows(api, job_id, "audit_file")
    assert [(r["result"]["issue"], r["result"]["note"]) for r in files] == [
        (42, "not planned #42"),
        (41, "already filed #41"),
    ]
    body = _summary(api)["body"]
    assert f"- {API}#42 — Audit S1: Finding a" in body
    assert f"- {API}#41 — Audit S2: Finding b" in body


def test_completed_issue_leads_to_a_regression_issue(runner_world):
    api, alice, project = runner_world
    _info, runner = _enrolled(api, alice, repos=BOTH, **P24)
    s2 = _f("b", "S2")
    job_id = _settle(
        api,
        alice,
        project,
        runner,
        [s2],
        before=lambda _j: _seed(api, 43, s2["fingerprint"], "closed", "completed"),
    )
    (key, issue) = next(
        (k, i)
        for k, i in api.fake.issues.items()
        if k != (API, 43) and i["title"] == "Audit S2: Finding b"
    )
    assert key[0] == API
    assert (
        "## Problem\nRegression of #43 (closed as completed on 2026-09-01)."
        in (issue["body"])
    )
    (row,) = _rows(api, job_id, "audit_file")
    assert row["result"] == {
        "issue": key[1],
        "repo": API,
        "note": "regression of #43",
    }
    # Executed again (a retry after an ambiguous answer): the regression is
    # the open issue now, so nothing is filed twice.
    svc = api.app.state.services
    with api.db.transaction() as conn:
        conn.execute(
            "UPDATE plane_actions SET state = 'pending', not_before = now() "
            "WHERE job_id = %s",
            (job_id,),
        )
    actions.run_due(svc)
    regressions = [
        i for i in api.fake.issues.values() if i["title"] == "Audit S2: Finding b"
    ]
    assert len(regressions) == 2  # the completed one and its regression
    (row,) = _rows(api, job_id, "audit_file")
    assert row["result"] == {
        "issue": key[1],
        "repo": API,
        "note": f"already filed #{key[1]}",
    }


def test_summary_is_filed_once_per_job(runner_world):
    api, alice, project = runner_world
    _info, runner = _enrolled(api, alice, repos=BOTH, **P24)
    job_id = _settle(api, alice, project, runner, [_f("b", "S2"), _f("c", "S3")])
    first = _summary(api)
    before = len(api.fake.issues)
    # The summary alone re-executed: found by its marker before any write, so
    # a deleted `audit` label is not recreated nor anything else touched.
    del api.fake.labels[CONTROL]["audit"]
    seen = len(api.fake.requests)
    with api.db.transaction() as conn:
        conn.execute(
            "UPDATE plane_actions SET state = 'pending', not_before = now() "
            "WHERE job_id = %s AND kind = 'audit_summary'",
            (job_id,),
        )
    actions.run_due(api.app.state.services)
    writes = [r for r in api.fake.requests[seen:] if r[0] != "GET"]
    assert [r for r in writes if r[1].startswith("/repos/")] == []
    assert "audit" not in api.fake.labels[CONTROL]
    assert len(api.fake.issues) == before
    assert _summary(api) == first
    with api.db.transaction() as conn:
        conn.execute(
            "UPDATE plane_actions SET state = 'pending', not_before = now() "
            "WHERE job_id = %s AND kind IN ('audit_file', 'audit_summary')",
            (job_id,),
        )
    actions.run_due(api.app.state.services)
    assert len(api.fake.issues) == before
    assert _summary(api) == first
    (row,) = _rows(api, job_id, "audit_summary")
    assert row["result"] == {
        "issue": first["number"],
        "note": f"already filed #{first['number']}",
    }


# ── S5.6 and the edge cases ──────────────────────────────────────────────────


def test_actions_run_under_claim_as_atc_and_add_no_card(runner_world):
    api, alice, project = runner_world
    _info, runner = _enrolled(api, alice, repos=BOTH, **P24)
    job_id = _settle(
        api,
        alice,
        project,
        runner,
        [_f("a", "S1", category="data-exposure-and-logging")],
    )
    created = [w for w in api.fake.writes if w["what"] == "create_issue"]
    assert [w["app"] for w in created] == ["atc", "atc"]
    assert [r["state"] for r in _rows(api, job_id)] == ["done", "done"]
    # The labels were ensured before the filing, in both repositories.
    assert {"autop", "audit", "P1", "security", "needs-human"} <= set(
        api.fake.labels[API]
    )
    assert set(api.fake.labels[CONTROL]) == {"audit"}
    assert (
        api.fake.labels[API]["audit"]["color"] == audit_actions.AUDIT_LABELS["audit"][0]
    )
    # No card: the board's auto-add (spec 033 US7) places the issues.
    assert api.fake.graphql_writes == []
    assert all(not cards for cards in api.fake.board_cards.values())
    # The job's action list shows both kinds with their results.
    detail = alice.get(alice.ws(f"/jobs/{job_id}")).json()
    kinds = {a["kind"]: a for a in detail["actions"]}
    assert kinds["audit_file"]["state"] == kinds["audit_summary"]["state"] == "done"


def test_paused_project_skips_filing(runner_world):
    api, alice, project = runner_world
    _info, runner = _enrolled(api, alice, repos=BOTH, **P24)

    def paused(_job_id):
        r = alice.patch(alice.ws(f"/projects/{project}"), json={"status": "paused"})
        assert r.status_code == 200, r.text

    job_id = _settle(api, alice, project, runner, [_f("b", "S2")], before=paused)
    assert api.fake.issues == {}
    rows = _rows(api, job_id)
    assert [r["state"] for r in rows] == ["skipped", "skipped"]
    assert {r["last_error"] for r in rows} == {"the project is paused"}


def test_plan_targets_follow_visibility_and_floor():
    f = {"severity": "S2", "repo": API}
    private = {API: True}
    public = {API: False}
    assert audit_actions.target_for(f, private, True, "S2") == "own"
    assert audit_actions.target_for(f, public, True, "S2") == "control"
    assert audit_actions.target_for(f, private, False, "S2") == "withheld"
    assert audit_actions.target_for(f, private, True, "S1") == "below"
    assert audit_actions.target_for(f, private, False, "S1") == "withheld"
    s3 = {"severity": "S3", "repo": API}
    assert audit_actions.target_for(s3, public, False, "S3") == "own"
    assert audit_actions.target_for(s3, public, True, "S2") == "below"


def test_a_repository_made_public_after_settling_is_redirected(runner_world):
    api, alice, project = runner_world
    _info, runner = _enrolled(api, alice, repos=BOTH, **P24)

    def public(_job_id):  # GitHub's answer now; the packet said private
        api.fake.repo_private[API] = False

    job_id = _settle(api, alice, project, runner, [_f("b", "S2")], before=public)
    assert _created(api, API) == {}
    (key, moved) = _by_title(api, f"Audit S2 [{API}]: Finding b")
    assert key[0] == CONTROL and _labels(moved) == {"autop", "audit", "P2"}
    (row,) = _rows(api, job_id, "audit_file")
    assert row["state"] == "done"
    assert row["result"] == {
        "issue": key[1],
        "repo": CONTROL,
        "note": f"filed #{key[1]} in the control repository",
    }
    body = _summary(api)["body"]
    assert (
        "## Filed in the control repository (public repository findings)\n"
        f"- {CONTROL}#{key[1]} — Audit S2 [{API}]: Finding b"
    ) in body
    assert "## Filed\n" not in body


def test_a_redirect_to_an_earlier_runs_control_issue_is_summarised(runner_world):
    api, alice, project = runner_world
    _info, runner = _enrolled(api, alice, repos=BOTH, **P24)
    s2 = _f("b", "S2")

    def public(_job_id):  # made public; an earlier run filed it in control
        api.fake.repo_private[API] = False
        _seed(api, 51, s2["fingerprint"], "open", repo=CONTROL)

    job_id = _settle(api, alice, project, runner, [s2], before=public)
    (row,) = _rows(api, job_id, "audit_file")
    assert row["result"] == {"issue": 51, "repo": CONTROL, "note": "already filed #51"}
    body = _summary(api)["body"]
    assert (
        "## Filed in the control repository (public repository findings)\n"
        f"- {CONTROL}#51 — Audit S2 [{API}]: Finding b"
    ) in body
    assert "(not filed)" not in body and "## Filed\n" not in body


@pytest.mark.parametrize(
    ("state", "reason", "note"),
    [("open", None, "already filed #51"), ("closed", "not_planned", "not planned #51")],
)
def test_an_earlier_runs_control_issue_is_found_once_private_again(
    runner_world, state, reason, note
):
    api, alice, project = runner_world
    _info, runner = _enrolled(api, alice, repos=BOTH, **P24)
    s2 = _f("b", "S2")

    def redirected_before(_job_id):  # filed in control while it was public
        _seed(api, 51, s2["fingerprint"], state, reason, repo=CONTROL)

    job_id = _settle(api, alice, project, runner, [s2], before=redirected_before)
    assert _created(api, API) == {}
    (row,) = _rows(api, job_id, "audit_file")
    assert row["result"] == {"issue": 51, "repo": CONTROL, "note": note}
    body = _summary(api)["body"]
    assert (
        "## Filed in the control repository (public repository findings)\n"
        f"- {CONTROL}#51 — Audit S2 [{API}]: Finding b"
    ) in body
    assert "## Filed\n" not in body


def test_an_earlier_runs_completed_control_issue_leads_to_a_regression(runner_world):
    api, alice, project = runner_world
    _info, runner = _enrolled(api, alice, repos=BOTH, **P24)
    s2 = _f("b", "S2")

    def completed(_job_id):
        _seed(api, 52, s2["fingerprint"], "closed", "completed", repo=CONTROL)

    job_id = _settle(api, alice, project, runner, [s2], before=completed)
    ((key, issue),) = _created(api, API).items()
    assert (
        f"Regression of {CONTROL}#52 (closed as completed on 2026-09-01)."
        in (issue["body"])
    )
    (row,) = _rows(api, job_id, "audit_file")
    assert row["result"] == {
        "issue": key[1],
        "repo": API,
        "note": f"regression of {CONTROL}#52",
    }


def test_a_planned_redirect_finds_an_earlier_runs_issue_in_its_repository(
    runner_world,
):
    api, alice, project = runner_world
    _private(api, 8201, False)  # public when settled: redirected
    _info, runner = _enrolled(api, alice, repos=BOTH, **P24)
    s2 = _f("b", "S2")

    def filed_before(_job_id):  # an earlier run's, filed while it was private
        _seed(api, 53, s2["fingerprint"], "open")

    job_id = _settle(api, alice, project, runner, [s2], before=filed_before)
    titles = [i["title"] for i in _created(api, CONTROL).values()]
    assert [t[:14] for t in titles] == ["Audit summary "]  # no second filing
    (row,) = _rows(api, job_id, "audit_file")
    assert row["payload"]["redirected"] is True
    assert row["result"] == {"issue": 53, "repo": API, "note": "already filed #53"}
    body = _summary(api)["body"]
    assert f"## Filed\n- {API}#53 — Audit S2: Finding b" in body
    assert "## Filed in the control repository" not in body


def test_a_control_repository_made_public_after_settling_withholds(runner_world):
    api, alice, project = runner_world
    _info, runner = _enrolled(api, alice, repos=BOTH, **P24)

    def public(_job_id):  # GitHub's answer now; the packet said private
        api.fake.repo_private[CONTROL] = False

    s1, s2 = _f("a", "S1"), _f("b", "S2")
    job_id = _settle(api, alice, project, runner, [s1, s2], before=public)
    assert _created(api, API) == {}  # the private product repository too
    files = _rows(api, job_id, "audit_file")
    assert [r["state"] for r in files] == ["skipped", "skipped"]
    assert all("control repository is public" in r["last_error"] for r in files)
    (summary,) = _rows(api, job_id, "audit_summary")
    assert summary["state"] == "done"
    body = _summary(api)["body"]
    assert (
        "## Withheld (the control repository is public; counts only)\n"
        f"- {API}: 1 \u00d7 S1, 1 \u00d7 S2"
    ) in body
    for f in (s1, s2):
        assert f["title"] not in body and f["path"] not in body
    assert "## Filed" not in body
    with api.db.transaction() as conn:
        note = conn.execute(
            "SELECT note FROM jobs WHERE id = %s", (job_id,)
        ).fetchone()["note"]
    assert note == "S1 1 · S2 1 · S3 0 · S4 0 · " + audit_actions.WITHHELD_NOTE


def test_a_failed_filing_skips_no_other_filing_nor_the_summary(runner_world):
    api, alice, project = runner_world
    _info, runner = _enrolled(api, alice, repos=BOTH, **P24)
    api.fake.issue_create_errors["Audit S1: Finding a"] = 422
    job_id = _settle(api, alice, project, runner, [_f("a", "S1"), _f("b", "S2")])
    rows = _rows(api, job_id)
    assert [(r["kind"], r["state"]) for r in rows] == [
        ("audit_file", "failed"),
        ("audit_file", "done"),
        ("audit_summary", "done"),
    ]
    (key, _issue) = _by_title(api, "Audit S2: Finding b")
    body = _summary(api)["body"]
    assert f"- {API} (not filed) — Audit S1: Finding a" in body
    assert f"- {API}#{key[1]} — Audit S2: Finding b" in body


def test_a_retry_finds_this_runs_issue_closed_as_completed(runner_world):
    api, alice, project = runner_world
    _info, runner = _enrolled(api, alice, repos=BOTH, **P24)
    job_id = _settle(api, alice, project, runner, [_f("b", "S2")])
    (key, issue) = _by_title(api, "Audit S2: Finding b")
    # Completed before an ambiguous answer's retry reran the filing.
    issue.update(state="closed", state_reason="completed", closed_at="2026-10-01")
    before = len(api.fake.issues)
    with api.db.transaction() as conn:
        conn.execute(
            "UPDATE plane_actions SET state = 'pending', not_before = now() "
            "WHERE job_id = %s AND kind = 'audit_file'",
            (job_id,),
        )
    actions.run_due(api.app.state.services)
    assert len(api.fake.issues) == before  # no regression of its own filing
    (row,) = _rows(api, job_id, "audit_file")
    assert row["result"] == {
        "issue": key[1],
        "repo": API,
        "note": f"already filed #{key[1]}",
    }


@pytest.mark.parametrize("first_private", [True, False])
def test_a_retry_after_a_visibility_change_finds_its_own_filing(
    runner_world, first_private
):
    api, alice, project = runner_world
    _info, runner = _enrolled(api, alice, repos=BOTH, **P24)

    def visibility(_job_id):
        api.fake.repo_private[API] = first_private

    job_id = _settle(api, alice, project, runner, [_f("b", "S2")], before=visibility)
    (first,) = _rows(api, job_id, "audit_file")
    filed_in = API if first_private else CONTROL
    assert first["result"]["repo"] == filed_in
    number = first["result"]["issue"]
    # Its visibility changes before an ambiguous answer's retry reruns it.
    api.fake.repo_private[API] = not first_private
    before = len(api.fake.issues)
    with api.db.transaction() as conn:
        conn.execute(
            "UPDATE plane_actions SET state = 'pending', not_before = now() "
            "WHERE job_id = %s AND kind = 'audit_file'",
            (job_id,),
        )
    actions.run_due(api.app.state.services)
    assert len(api.fake.issues) == before  # nothing filed in the other one
    (row,) = _rows(api, job_id, "audit_file")
    assert row["result"] == {
        "issue": number,
        "repo": filed_in,
        "note": f"already filed #{number}",
    }


def test_a_creation_answered_without_its_number_is_read_back(runner_world, monkeypatch):
    api, alice, project = runner_world
    _info, runner = _enrolled(api, alice, repos=BOTH, **P24)
    create = audit_actions.issues.create_issue

    def numberless(*args, **kwargs):
        created = create(*args, **kwargs)
        return {k: v for k, v in created.items() if k != "number"}

    monkeypatch.setattr(audit_actions.issues, "create_issue", numberless)
    job_id = _settle(api, alice, project, runner, [_f("b", "S2")])
    (key, _issue) = _by_title(api, "Audit S2: Finding b")
    rows = {r["kind"]: r for r in _rows(api, job_id)}
    assert rows["audit_file"]["state"] == "done"
    assert rows["audit_file"]["result"] == {
        "issue": key[1],
        "repo": API,
        "note": f"filed #{key[1]}",
    }
    summary = _summary(api)
    assert rows["audit_summary"]["state"] == "done"
    assert rows["audit_summary"]["result"] == {
        "issue": summary["number"],
        "note": f"filed #{summary['number']}",
    }
    assert f"- {API}#{key[1]} — Audit S2: Finding b" in summary["body"]


@pytest.mark.parametrize(
    ("kind", "title"),
    [("audit_file", "Audit S2: Finding b"), ("audit_summary", "Audit summary ")],
)
def test_an_unconfirmed_creation_is_retried_not_recorded(
    runner_world, monkeypatch, kind, title
):
    api, alice, project = runner_world
    _info, runner = _enrolled(api, alice, repos=BOTH, **P24)
    create = audit_actions.issues.create_issue

    def lost(*args, **kwargs):  # no number, and nothing to read back
        if kwargs["title"].startswith(title):
            return {}
        return create(*args, **kwargs)

    monkeypatch.setattr(audit_actions.issues, "create_issue", lost)
    job_id = _settle(api, alice, project, runner, [_f("b", "S2")])
    (row,) = _rows(api, job_id, kind)
    assert row["state"] == "pending"
    assert "no number" in row["last_error"]


def test_marked_issues_are_found_without_their_audit_label(runner_world):
    api, alice, project = runner_world
    _info, runner = _enrolled(api, alice, repos=BOTH, **P24)
    job_id = _settle(api, alice, project, runner, [_f("b", "S2"), _f("c", "S3")])
    for issue in api.fake.issues.values():  # a person removed `audit`
        issue["labels"] = [x for x in issue["labels"] if x["name"] != "audit"]
    before = len(api.fake.issues)
    with api.db.transaction() as conn:
        conn.execute(
            "UPDATE plane_actions SET state = 'pending', not_before = now() "
            "WHERE job_id = %s AND kind IN ('audit_file', 'audit_summary')",
            (job_id,),
        )
    actions.run_due(api.app.state.services)
    assert len(api.fake.issues) == before
    assert {r["result"]["note"].split(" #")[0] for r in _rows(api, job_id)} == {
        "already filed"
    }


@pytest.mark.parametrize(
    ("state", "reason", "note"),
    [("open", None, "already filed"), ("closed", "not_planned", "not planned")],
)
def test_a_persons_unlabelled_marked_issue_is_not_refiled(
    runner_world, state, reason, note
):
    api, alice, project = runner_world
    _info, runner = _enrolled(api, alice, repos=BOTH, **P24)
    s2 = _f("b", "S2")

    def seeded(_job_id):  # opened by a person, carrying the line, no label
        _seed(api, 44, s2["fingerprint"], state, reason)
        api.fake.issues[(API, 44)].update(labels=[], user={"login": "alice"})

    job_id = _settle(api, alice, project, runner, [s2], before=seeded)
    assert not [
        w
        for w in api.fake.writes
        if w["what"] == "create_issue" and w["body"]["title"] == "Audit S2: Finding b"
    ]
    (row,) = _rows(api, job_id, "audit_file")
    assert row["result"] == {"issue": 44, "repo": API, "note": f"{note} #44"}


@pytest.mark.parametrize(
    "standing",
    [{"state": None}, {"state": "closed", "state_reason": None}],
    ids=["no-state", "no-reason"],
)
def test_a_marked_issue_without_a_known_standing_files_nothing(runner_world, standing):
    api, alice, project = runner_world
    _info, runner = _enrolled(api, alice, repos=BOTH, **P24)
    s2 = _f("b", "S2")

    def seeded(_job_id):
        _seed(api, 45, s2["fingerprint"], "closed", "completed")
        issue = api.fake.issues[(API, 45)]
        issue.update(standing)
        if issue["state"] is None:
            del issue["state"]

    job_id = _settle(api, alice, project, runner, [s2], before=seeded)
    titles = [i["title"] for i in api.fake.issues.values()]
    assert titles.count("Audit S2: Finding b") == 1  # the seeded one only
    (row,) = _rows(api, job_id, "audit_file")
    assert row["state"] == "skipped"
    assert "#45" in row["last_error"]
    assert f"- {API} (not filed) — Audit S2: Finding b" in _summary(api)["body"]


def test_concurrent_jobs_file_one_finding_once(runner_world, monkeypatch):
    api, alice, project = runner_world
    _info, runner = _enrolled(api, alice, repos=BOTH, **P24)
    svc = api.app.state.services
    s2 = _f("b", "S2")
    with monkeypatch.context() as m:  # settled, not executed yet
        m.setattr(actions, "run_due", lambda *_a, **_k: 0)
        jobs = [_settle(api, alice, project, runner, [s2]) for _ in range(2)]
    with api.db.transaction() as conn:  # only the two filings are due
        conn.execute(
            "UPDATE plane_actions SET not_before = now() + INTERVAL '1 hour' "
            "WHERE job_id = ANY(%s) AND kind <> 'audit_file'",
            (jobs,),
        )
    claimed = [*outbox.claim_due(api.db, 1), *outbox.claim_due(api.db, 1)]
    assert sorted(a.job_id for a in claimed) == sorted(jobs)
    read = audit_actions._audit_issues

    def slow(*args):  # both lookups would answer "none" before either creates
        items = read(*args)
        time.sleep(0.5)
        return items

    monkeypatch.setattr(audit_actions, "_audit_issues", slow)
    threads = [threading.Thread(target=actions.execute, args=(svc, a)) for a in claimed]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)
    created = [
        w
        for w in api.fake.writes
        if w["what"] == "create_issue" and w["body"]["title"] == "Audit S2: Finding b"
    ]
    assert len(created) == 1
    number = created[0]["number"]
    notes = sorted(
        r["result"]["note"] for j in jobs for r in _rows(api, j, "audit_file")
    )
    assert notes == [f"already filed #{number}", f"filed #{number}"]


def test_an_expired_summary_claim_never_files_a_second_summary(
    runner_world, monkeypatch
):
    api, alice, project = runner_world
    _info, runner = _enrolled(api, alice, repos=BOTH, **P24)
    svc = api.app.state.services
    with monkeypatch.context() as m:  # settled, not executed yet
        m.setattr(actions, "run_due", lambda *_a, **_k: 0)
        job_id = _settle(api, alice, project, runner, [_f("b", "S2")])
    with api.db.transaction() as conn:  # the filing and the report first
        conn.execute(
            "UPDATE plane_actions SET not_before = now() + INTERVAL '1 hour' "
            "WHERE job_id = %s AND kind = 'audit_summary'",
            (job_id,),
        )
    actions.run_due(svc)
    with api.db.transaction() as conn:
        conn.execute(
            "UPDATE plane_actions SET not_before = now() "
            "WHERE job_id = %s AND kind = 'audit_summary'",
            (job_id,),
        )
    (first,) = outbox.claim_due(api.db, 1)
    with api.db.transaction() as conn:  # its claim lapses while it runs
        conn.execute(
            "UPDATE plane_actions SET not_before = now() WHERE id = %s", (first.id,)
        )
    (second,) = outbox.claim_due(api.db, 1)
    assert first.id == second.id and first.kind == "audit_summary"
    read = audit_actions._audit_issues

    def slow(*args):  # both lookups would answer "none" before either creates
        items = read(*args)
        time.sleep(0.5)
        return items

    monkeypatch.setattr(audit_actions, "_audit_issues", slow)
    threads = [
        threading.Thread(target=actions.execute, args=(svc, a)) for a in (first, second)
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)
    created = [
        w
        for w in api.fake.writes
        if w["what"] == "create_issue"
        and w["body"]["title"].startswith("Audit summary ")
    ]
    assert len(created) == 1
    number = _summary(api)["number"]
    (row,) = _rows(api, job_id, "audit_summary")
    assert row["state"] == "done"
    assert row["result"]["issue"] == number


def test_an_issue_listed_without_its_body_fails_closed(runner_world):
    api, alice, project = runner_world
    _info, runner = _enrolled(api, alice, repos=BOTH, **P24)
    s2 = _f("b", "S2")

    def unreadable(_job_id):  # an existing filing and summary, bodies absent
        _seed(api, 46, s2["fingerprint"], "open")
        _seed(api, 47, s2["fingerprint"], "open", repo=CONTROL)
        del api.fake.issues[(API, 46)]["body"]
        del api.fake.issues[(CONTROL, 47)]["body"]

    job_id = _settle(api, alice, project, runner, [s2], before=unreadable)
    assert not [w for w in api.fake.writes if w["what"] == "create_issue"]
    rows = {r["kind"]: r for r in _rows(api, job_id)}
    assert rows["audit_file"]["state"] == "failed"
    assert rows["audit_summary"]["state"] == "failed"
    assert all("no body field" in r["last_error"] for r in rows.values())


def test_an_issue_with_a_null_body_carries_no_mark(runner_world):
    api, alice, project = runner_world
    _info, runner = _enrolled(api, alice, repos=BOTH, **P24)
    s2 = _f("b", "S2")

    def empty(_job_id):  # GitHub answers `"body": null` for an empty body
        _seed(api, 48, s2["fingerprint"], "open")
        _seed(api, 49, s2["fingerprint"], "open", repo=CONTROL)
        api.fake.issues[(API, 48)]["body"] = None
        api.fake.issues[(CONTROL, 49)]["body"] = None

    job_id = _settle(api, alice, project, runner, [s2], before=empty)
    assert {r["kind"]: r["state"] for r in _rows(api, job_id)} == {
        "audit_file": "done",
        "audit_summary": "done",
    }
    titles = [i["title"] for i in api.fake.issues.values()]
    assert titles.count("Audit S2: Finding b") == 3  # two seeded, one filed
    assert _summary(api)["number"] >= 1000


def _suspend_coder(api, _job_id):
    with api.db.transaction() as conn:
        conn.execute(
            "UPDATE app_installations SET status = 'suspended' WHERE app = 'coder'"
        )


def _refuse_report(api, job_id):
    path = _expected_path(job_id)[0]
    api.fake.content_write_errors[(CONTROL, "main", path)] = 422


@pytest.mark.parametrize(
    ("arrange", "state"),
    [(_suspend_coder, "skipped"), (_refuse_report, "failed")],
)
def test_a_report_never_committed_is_not_named_in_the_summary(
    runner_world, arrange, state
):
    api, alice, project = runner_world
    _info, runner = _enrolled(api, alice, repos=BOTH, **P24)
    job_id = _settle(
        api, alice, project, runner, [_f("b", "S2")], before=lambda j: arrange(api, j)
    )
    (report,) = _rows(api, job_id, audit_actions.REPORT_KIND)
    assert report["state"] == state
    (summary,) = _rows(api, job_id, "audit_summary")
    assert summary["state"] == "done"
    body = _summary(api)["body"]
    assert "audits/" not in body
    assert "## Report\njob " in body and f"/jobs/{job_id}" in body


def test_the_summary_waits_for_a_retrying_report(runner_world):
    api, alice, project = runner_world
    _info, runner = _enrolled(api, alice, repos=BOTH, **P24)

    def outage(job_id):
        path = _expected_path(job_id)[0]
        api.fake.content_write_errors[(CONTROL, "main", path)] = 503

    job_id = _settle(api, alice, project, runner, [_f("b", "S2")], before=outage)
    path = _expected_path(job_id)[0]
    (report,) = _rows(api, job_id, audit_actions.REPORT_KIND)
    assert report["state"] == "pending"
    with api.db.transaction() as conn:
        summary = conn.execute(
            "SELECT state, attempts, last_error FROM plane_actions "
            "WHERE job_id = %s AND kind = 'audit_summary'",
            (job_id,),
        ).fetchone()
    # Waiting, its claim not counted, and nothing filed yet.
    assert dict(summary) == {
        "state": "pending",
        "attempts": 0,
        "last_error": "waiting for the audit report's commit",
    }
    assert not [
        i for i in api.fake.issues.values() if i["title"].startswith("Audit summary ")
    ]
    del api.fake.content_write_errors[(CONTROL, "main", path)]
    with api.db.transaction() as conn:
        conn.execute(
            "UPDATE plane_actions SET not_before = CURRENT_TIMESTAMP "
            "WHERE job_id = %s AND state = 'pending'",
            (job_id,),
        )
    actions.run_due(api.app.state.services)
    (report,) = _rows(api, job_id, audit_actions.REPORT_KIND)
    assert report["state"] == "done"
    assert f"## Report\n`{path}` · job " in _summary(api)["body"]


def test_a_long_summary_keeps_every_entry_and_section():
    long = "x" * 400
    filed = [
        {"repo": API, "number": 100 + n, "title": f"Audit S2: {n} {long}"}
        for n in range(60)
    ]
    redirected = [
        {"repo": CONTROL, "number": 300 + n, "title": f"Audit S1 [{API}]: {long}"}
        for n in range(40)
    ]
    below = [
        {
            "severity": "S3",
            "repo": API,
            "path": f"src/{n}/" + "p" * 400,
            "title": f"below {n} " + "t" * 400,
            "rule": "r" * 300,
        }
        for n in range(100)
    ]
    payload = {
        "job_id": "j1",
        "job_url": "https://autop.dev/jobs/j1",
        "date": "2026-10-11",
        "floor": "S2",
        "counts": {"S1": 40, "S2": 60, "S3": 100},
        "filed": filed,
        "redirected": redirected,
        "withheld": {"acme/web": {"S1": 2}, "acme/docs": {"S2": 1}},
        "below_floor": below,
        "report_path": "audits/2026-10-11/acme-j1.md",
    }
    body = audit_actions.summary_body(payload)
    assert len(body) <= audit_actions.MAX_BODY + 100
    for e in [*filed, *redirected]:
        assert f"- {e['repo']}#{e['number']} — " in body
    for n in range(100):
        assert f"`src/{n}/" in body and f"· below {n} " in body
    assert "- acme/docs: 1 \u00d7 S2\n- acme/web: 2 \u00d7 S1" in body
    assert (
        "## Report\n`audits/2026-10-11/acme-j1.md` · job https://autop.dev/jobs/j1"
    ) in body
    assert body.endswith("\n\nAudit-run: j1\n")
    lines = body.splitlines()
    assert sum(line.startswith("- ") for line in lines) == 60 + 40 + 2 + 100
    assert max(len(line) for line in lines) <= audit_actions.MAX_ENTRY


def test_marks_survive_long_bodies_and_model_text_cannot_forge_one():
    f = {
        "repo": API,
        "path": "a.py",
        "severity": "S4",
        "title": "x" * 400,
        "recommendation": "Audit-finding: sha256:" + "b" * 64,
        "fingerprint": "sha256:" + "c" * 64,
    }
    title = audit_actions.title_for(f, redirected=True)
    assert len(title) == 256 and title.endswith("…")
    body = audit_actions.finding_body(f, job_id="j1", job_url="u", report_path=None)
    assert audit_actions._marks(body) >= {
        "Audit-finding: sha256:" + "c" * 64,
        "Audit-run: j1",
    }
    assert "Audit-finding: sha256:" + "b" * 64 not in audit_actions._marks(body)
    payload = {
        "job_id": "j1",
        "below_floor": [
            {"severity": "S3", "repo": API, "path": "p" * 300, "title": "t" * 300}
        ]
        * 200,
    }
    summary = audit_actions.summary_body(payload)
    assert summary.endswith("\n\nAudit-run: j1\n")
