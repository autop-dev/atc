"""`project_audit`: queued once by itself, on request, addressed to the runner
holding every clone (control spec 035 US2)."""

from __future__ import annotations

import hashlib
import threading

from atc import actions
from atc.db import Rejected
from atc.flows import audit, audit_actions, followups
from atc.store import JobStore, WorkspaceStore
from atc.store.leases import expire_leases
from tests.conftest import requires_db
from tests.runnerworld import API_REPO, CTL_REPO, _enrolled, _expire, _runner

pytestmark = requires_db

P24 = {"protocol_max": 24}
BOTH = (API_REPO["full_name"], CTL_REPO["full_name"])
FP = "sha256:" + "a" * 64
PLANTED = "ghp_" + "Q" * 36


def _svc(api):
    return api.app.state.services


def _audits(api, ws):
    with api.db.transaction() as conn:
        return conn.execute(
            "SELECT id, state, note, priority, idempotency_key, repo_id, mutating, "
            "runtime, packet FROM jobs WHERE workspace_id = %s AND kind = %s "
            "ORDER BY created_at",
            (ws, audit.KIND),
        ).fetchall()


def _trigger(alice, project):
    return alice.post(alice.ws(f"/projects/{project}/jobs"), json={"kind": audit.KIND})


def _resume(alice, project):
    r = alice.patch(alice.ws(f"/projects/{project}"), json={"status": "active"})
    assert r.status_code == 200, r.text


def _finding(**over):
    return {
        "id": "f1",
        "repo": "acme/api",
        "path": ".github/workflows/ci.yml",
        "line": 3,
        "category": "ci-and-workflows",
        "rule": "untrusted-checkout",
        "severity": "S2",
        "title": "CI checks out a fork with a write token",
        "evidence": "uses: actions/checkout",
        "recommendation": "Use pull_request, not pull_request_target.",
        "confidence": "high",
        "fingerprint": FP,
    } | over


def _report(**over):
    return {
        "run": {"ok": True, "headline": "audited", "turns": 41, "cap": 60},
        "findings": [_finding()],
        "summary": "One CI finding.",
        "report": "# Audit\n",
        "counts": {"S1": 0, "S2": 1, "S3": 0, "S4": 0},
        "dropped": 0,
    } | over


# ── S2.1, S2.2, S2.7: the automatic trigger ─────────────────────────────────


def test_last_clone_settling_queues_one_addressed_audit(runner_world):
    api, alice, project = runner_world
    info, runner = _enrolled(api, alice, repos=("acme/api",), **P24)
    assert _audits(api, alice.workspace_id) == []  # the control clone is missing
    prepared = runner.claim(**P24).json()["job"]
    assert prepared["kind"] == "prepare_repo"
    r = runner.lease(prepared, "complete", outcome={"repo": "acme/control"})
    assert r.status_code == 200, r.text
    actions.run_due(_svc(api))
    (job,) = _audits(api, alice.workspace_id)
    assert job["state"] == "queued"
    assert job["priority"] == "P2"
    assert job["idempotency_key"] == f"project_audit:{project}"
    assert job["repo_id"] is None and job["mutating"] is False
    assert job["runtime"] == job["packet"]["route"]["full"]["provider"]
    assert job["packet"]["runner_id"] == info["id"]
    assert job["packet"]["min_protocol"] == 24
    assert job["packet"]["trigger"] == "auto"
    claimed = runner.claim(**P24).json()["job"]
    assert claimed["job_id"] == str(job["id"])


def test_project_patch_with_clones_present_queues_once(runner_world):
    api, alice, project = runner_world
    info, _runner = _enrolled(api, alice, repos=BOTH, **P24)
    assert _audits(api, alice.workspace_id) == []  # registration is no trigger
    _resume(alice, project)
    _resume(alice, project)
    assert audit.plan(_svc(api), alice.workspace_id) == []
    (job,) = _audits(api, alice.workspace_id)
    assert job["packet"]["runner_id"] == info["id"]


def _second_project(api, alice):
    """Project Q over the same repositories as P (created after it)."""
    api.fake.add_board("acme", 2, "PVT_q")
    body = {
        "name": "Q",
        "slug": "q",
        "org_id": 820,
        "board_number": 2,
        "control_repo_id": CTL_REPO["id"],
        "repo_ids": [API_REPO["id"]],
    }
    r = alice.post(alice.ws("/projects"), json=body)
    assert r.status_code == 201, r.text
    return r.json()["id"]


def _audit_of(api, ws, project):
    with api.db.transaction() as conn:
        return conn.execute(
            "SELECT id, state, packet FROM jobs WHERE workspace_id = %s "
            "AND project_id = %s AND kind = %s",
            (ws, project, audit.KIND),
        ).fetchall()


def test_project_created_with_clones_present_queues_its_audit(runner_world):
    api, alice, _project = runner_world
    info, _runner = _enrolled(api, alice, repos=BOTH, **P24)
    assert _audits(api, alice.workspace_id) == []  # registration is no trigger
    other = _second_project(api, alice)
    (job,) = _audit_of(api, alice.workspace_id, other)
    assert job["state"] == "queued"
    assert job["packet"]["trigger"] == "auto"
    assert job["packet"]["runner_id"] == info["id"]


def test_shared_last_clone_queues_every_ready_project(runner_world):
    """The clone job belongs to the oldest project (P); settling it completes
    Q's set too, so Q gets its automatic audit as well (S2.1)."""
    api, alice, project = runner_world
    info, runner = _enrolled(api, alice, repos=("acme/api",), **P24)
    other = _second_project(api, alice)
    assert _audits(api, alice.workspace_id) == []  # the control clone is missing
    prepared = runner.claim(**P24).json()["job"]
    assert prepared["kind"] == "prepare_repo"
    r = runner.lease(prepared, "complete", outcome={"repo": "acme/control"})
    assert r.status_code == 200, r.text
    actions.run_due(_svc(api))
    for each in (project, other):
        (job,) = _audit_of(api, alice.workspace_id, each)
        assert job["state"] == "queued"
        assert job["packet"]["runner_id"] == info["id"]


def test_delayed_automatic_trigger_never_replaces_a_finished_audit(runner_world):
    """FR-007 under overlap: an automatic build passes the once-check, then
    another trigger creates and finishes an audit before the delayed one
    inserts. The insertion re-checks under the lock and refuses."""
    api, alice, project = runner_world
    svc = _svc(api)
    _info, runner = _enrolled(api, alice, repos=BOTH, **P24)
    target = WorkspaceStore(api.db, alice.workspace_id).project(project)
    delayed = audit.build_job(svc, target, trigger="auto")  # the gap opens
    r = _trigger(alice, project)
    assert r.status_code == 201, r.text
    packet = runner.claim(**P24).json()["job"]
    r = runner.lease(packet, "complete", outcome=_report())
    assert r.json()["job_state"] == "succeeded"
    try:
        followups.create(svc, target, delayed)
    except Rejected as exc:
        assert "already had its automatic audit" in str(exc)
    else:
        raise AssertionError("the delayed automatic audit was created")
    assert [j["state"] for j in _audits(api, alice.workspace_id)] == ["succeeded"]


def _race(svc, target, built):
    """Insert every built job at once; each result is a job id or the
    refusal."""
    barrier = threading.Barrier(len(built))
    results: list[object] = []

    def insert(job):
        barrier.wait()
        try:
            results.append(followups.create(svc, target, job).id)
        except Rejected as exc:
            results.append(exc)

    threads = [threading.Thread(target=insert, args=(j,)) for j in built]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)
    return results


def test_concurrent_automatic_triggers_create_one_audit(runner_world):
    """Two automatic triggers built before either inserts: the lock admits
    one job; the other is refused."""
    api, alice, project = runner_world
    svc = _svc(api)
    _enrolled(api, alice, repos=BOTH, **P24)
    target = WorkspaceStore(api.db, alice.workspace_id).project(project)
    built = [audit.build_job(svc, target, trigger="auto") for _ in range(2)]
    results = _race(svc, target, built)
    (job,) = _audits(api, alice.workspace_id)
    assert [r for r in results if not isinstance(r, Rejected)] == [str(job["id"])]
    (refused,) = [r for r in results if isinstance(r, Rejected)]
    assert "already had its automatic audit" in str(refused)


def test_concurrent_manual_triggers_refuse_naming_the_live_audit(runner_world):
    """S2.3 under overlap: two manual requests built before either inserts.
    The lock admits one job; the other is refused naming it, never handed
    the live row as if it had been created."""
    api, alice, project = runner_world
    svc = _svc(api)
    _enrolled(api, alice, repos=BOTH, **P24)
    target = WorkspaceStore(api.db, alice.workspace_id).project(project)
    built = [audit.build_job(svc, target, trigger="manual") for _ in range(2)]
    results = _race(svc, target, built)
    (job,) = _audits(api, alice.workspace_id)
    assert [r for r in results if not isinstance(r, Rejected)] == [str(job["id"])]
    (refused,) = [r for r in results if isinstance(r, Rejected)]
    assert str(refused) == f"audit job {job['id']} is already queued"


def test_manual_trigger_waits_for_an_automatic_insertion(runner_world):
    """FR-007 under overlap: a manual audit cannot be inserted (and finish)
    between an automatic insertion's once-check and its insert — it takes the
    same per-project lock, waits, and is refused naming the automatic job."""
    api, alice, project = runner_world
    svc = _svc(api)
    _enrolled(api, alice, repos=BOTH, **P24)
    target = WorkspaceStore(api.db, alice.workspace_id).project(project)
    auto = audit.build_job(svc, target, trigger="auto")
    manual = audit.build_job(svc, target, trigger="manual")
    results: list[object] = []

    def insert():
        try:
            results.append(followups.create(svc, target, manual).id)
        except Rejected as exc:
            results.append(exc)

    with api.db.transaction() as conn:
        audit.guard(conn, target, "auto")  # the once-check passed, lock held
        thread = threading.Thread(target=insert)
        thread.start()
        thread.join(timeout=1)
        assert thread.is_alive(), "the manual audit did not wait for the lock"
        created = followups.create_in(conn, svc, target, auto)
    thread.join(timeout=30)
    (refused,) = results
    assert str(refused) == f"audit job {created.id} is already queued"
    (job,) = _audits(api, alice.workspace_id)
    assert job["packet"]["trigger"] == "auto" and job["state"] == "queued"


def test_no_second_automatic_audit(runner_world):
    api, alice, project = runner_world
    _info, runner = _enrolled(api, alice, repos=BOTH, **P24)
    _resume(alice, project)
    packet = runner.claim(**P24).json()["job"]
    r = runner.lease(packet, "complete", outcome=_report())
    assert r.status_code == 200, r.text
    assert r.json()["job_state"] == "succeeded"
    _resume(alice, project)
    assert audit.plan(_svc(api), alice.workspace_id) == []
    spec = {"kind": audit.KIND, "trigger": "auto"}
    assert followups.enqueue(_svc(api), alice.workspace_id, project, spec) is None
    assert [j["state"] for j in _audits(api, alice.workspace_id)] == ["succeeded"]


def test_runner_below_protocol_24_is_never_addressed(runner_world):
    api, alice, project = runner_world
    _old, old = _enrolled(api, alice, name="old", repos=BOTH, protocol_max=23)
    _resume(alice, project)
    assert _audits(api, alice.workspace_id) == []
    r = _trigger(alice, project)
    assert r.status_code == 422
    assert r.json()["detail"] == "no runner holds every repository of this project"
    info, new = _enrolled(api, alice, name="new", repos=BOTH, **P24)
    _resume(alice, project)
    (job,) = _audits(api, alice.workspace_id)
    assert job["packet"]["runner_id"] == info["id"]
    assert old.claim(protocol_max=23).json()["job"] is None
    # Re-registered below 24, the addressee leaves the queued audit alone.
    assert new.register(protocol_max=23, repos_ready=list(BOTH)).status_code == 200
    assert new.claim(protocol_max=23).json()["job"] is None
    assert [j["state"] for j in _audits(api, alice.workspace_id)] == ["queued"]


# ── S2.3, S2.6: the console ──────────────────────────────────────────────────


def test_console_trigger_creates_and_refuses_while_live(runner_world):
    api, alice, project = runner_world
    _info, runner = _enrolled(api, alice, repos=BOTH, **P24)
    r = _trigger(alice, project)
    assert r.status_code == 201, r.text
    first = r.json()
    assert first["kind"] == audit.KIND and first["state"] == "queued"
    again = _trigger(alice, project)
    assert again.status_code == 422
    assert first["id"] in again.json()["detail"]
    packet = runner.claim(**P24).json()["job"]
    assert packet["packet"]["trigger"] == "manual"
    runner.lease(packet, "complete", outcome=_report())
    r = _trigger(alice, project)
    assert r.status_code == 201, r.text
    assert r.json()["id"] != first["id"]
    states = sorted(j["state"] for j in _audits(api, alice.workspace_id))
    assert states == ["queued", "succeeded"]


def test_paused_project_and_no_ready_runner_are_refused(runner_world):
    api, alice, project = runner_world
    _enrolled(api, alice, repos=("acme/api",), **P24)  # no control clone
    r = _trigger(alice, project)
    assert r.status_code == 422
    assert r.json()["detail"] == "no runner holds every repository of this project"
    # Every clone, but not the route's runtime: the claim could never match.
    _info, codex = _runner(api, alice, "codex-only")
    r = codex.register(
        protocol_max=24, repos_ready=list(BOTH), runtimes_ready=["codex"]
    )
    assert r.status_code == 200, r.text
    r = _trigger(alice, project)
    assert r.status_code == 422
    assert r.json()["detail"] == "no runner holds every repository of this project"
    r = alice.patch(alice.ws(f"/projects/{project}"), json={"status": "paused"})
    assert r.status_code == 200, r.text
    r = _trigger(alice, project)
    assert r.status_code == 422 and r.json()["detail"] == "the project is paused"
    assert _audits(api, alice.workspace_id) == []


def test_ownership_and_app_coverage_are_revalidated_before_queuing(runner_world):
    """Constitution I: a repository transferred out of the organisation, a
    repository no longer covered by all three Apps, or a lost ownership
    refuses the audit, though the runner's inventory still holds every clone."""
    api, alice, project = runner_world
    _enrolled(api, alice, repos=BOTH, **P24)
    ws = alice.workspace_id

    def refused(detail):
        r = _trigger(alice, project)
        assert r.status_code == 422 and r.json()["detail"] == detail
        assert _audits(api, ws) == []

    with api.db.transaction() as conn:
        conn.execute(
            "INSERT INTO github_accounts (id, login, type) "
            "VALUES (830, 'bobco', 'Organization') ON CONFLICT (id) DO NOTHING"
        )
        conn.execute("UPDATE github_repos SET account_id = 830 WHERE id = 8201")
    refused("every repository must belong to the project's organisation")
    with api.db.transaction() as conn:
        conn.execute("UPDATE github_repos SET account_id = 820 WHERE id = 8201")
        conn.execute(
            "UPDATE app_installations SET status = 'suspended' WHERE app = 'reviewer'"
        )
    refused(
        "install all three Autop Apps on these repositories first: "
        "acme/api, acme/control"
    )
    with api.db.transaction() as conn:
        conn.execute(
            "UPDATE app_installations SET status = 'active' WHERE app = 'reviewer'"
        )
        conn.execute(
            "UPDATE workspace_orgs SET role = 'member' WHERE workspace_id = %s", (ws,)
        )
    refused("organisation ownership is not verified")
    with api.db.transaction() as conn:
        conn.execute(
            "UPDATE workspace_orgs SET role = 'admin' WHERE workspace_id = %s", (ws,)
        )
    assert _trigger(alice, project).status_code == 201


def test_rerun_uses_the_gated_builder(runner_world):
    api, alice, project = runner_world
    info, _runner = _enrolled(api, alice, repos=BOTH, **P24)
    first = _trigger(alice, project).json()
    r = alice.post(alice.ws(f"/jobs/{first['id']}/cancel"))
    assert r.status_code == 200, r.text
    assert alice.get(alice.ws(f"/jobs/{first['id']}")).json()["state"] == "cancelled"
    r = alice.post(alice.ws(f"/jobs/{first['id']}/rerun"))
    assert r.status_code == 201, r.text
    second = r.json()
    assert second["kind"] == audit.KIND and second["id"] != first["id"]
    job = JobStore(api.db, alice.workspace_id).get_job(second["id"])
    assert job.packet["trigger"] == "manual"
    assert job.packet["runner_id"] == info["id"]
    r = alice.post(alice.ws(f"/jobs/{first['id']}/rerun"))  # the live gate
    assert r.status_code == 422 and second["id"] in r.json()["detail"]
    alice.post(alice.ws(f"/jobs/{second['id']}/cancel"))
    r = alice.post(alice.ws(f"/runners/{info['id']}/drain"), json={"drain": True})
    assert r.status_code == 200, r.text
    r = alice.post(alice.ws(f"/jobs/{second['id']}/rerun"))  # the runner gate
    assert r.status_code == 422
    assert r.json()["detail"] == "no runner holds every repository of this project"


# ── S2.4: the packet ─────────────────────────────────────────────────────────


def test_packet_carries_repos_floor_route_and_profile_text(runner_world):
    api, alice, project = runner_world
    _enrolled(api, alice, repos=BOTH, **P24)
    # The profiles exist before the patch that makes the project ready, so the
    # automatic audit it queues reads them.
    front = "profile: 1\nrepository: acme/api\nnotes: " + "n" * 9000
    api.fake.files[("acme/control", "main", "profile/api.md")] = (
        f"---\n{front}\n---\n# API\nBody text the audit never sees.\n"
    )
    # Horizontal rules below a heading are no front matter.
    api.fake.files[("acme/control", "main", "profile/control.md")] = (
        "# Control\n---\nnot front matter\n---\n"
    )
    config = {
        "audit": {"floor": "S3"},
        "prompt_appends": {"audit": "Weigh the payment paths first."},
    }
    r = alice.patch(
        alice.ws(f"/projects/{project}"), json={"config": config, "status": "active"}
    )
    assert r.status_code == 200, r.text
    (job,) = _audits(api, alice.workspace_id)
    packet = job["packet"]
    assert packet["trigger"] == "auto"
    assert packet["repos"] == [
        {"id": 8201, "full_name": "acme/api", "default_branch": "main", "private": True}
    ]
    assert packet["control_repo"] == {
        "id": 8202,
        "full_name": "acme/control",
        "default_branch": "main",
        "private": True,
    }
    assert packet["floor"] == "S3"
    assert packet["prompt_append"] == "Weigh the payment paths first."
    assert packet["route"]["flow"] == "audit"
    assert packet["route"]["cheap"] is None
    assert packet["conventions"]["label"] == "autop"
    assert set(packet["profiles"]) == {"api"}  # control's has no front matter
    text = packet["profiles"]["api"]
    assert text.startswith("profile: 1\nrepository: acme/api\n")
    assert text.endswith("…[truncated]") and "Body text" not in text
    assert len(text.removesuffix("…[truncated]").encode()) == audit.PROFILE_BYTES
    assert ("acme/control", "main", "profile/control.md") in api.fake.content_reads
    api.fake.file_errors[("acme/control", "main", "profile/api.md")] = 403
    r = alice.post(alice.ws(f"/jobs/{job['id']}/cancel"))
    assert r.status_code == 200, r.text
    r = _trigger(alice, project)
    assert r.status_code == 201, r.text
    assert (
        JobStore(api.db, alice.workspace_id).get_job(r.json()["id"]).packet["profiles"]
        == {}
    )


def test_packet_and_events_carry_no_token(runner_world):
    api, alice, project = runner_world
    _info, runner = _enrolled(api, alice, repos=BOTH, **P24)
    api.fake.files[("acme/control", "main", "profile/api.md")] = (
        f"---\nprofile: 1\ndeploy_key: {PLANTED}\n---\n"
    )
    created = _trigger(alice, project)
    assert created.status_code == 201, created.text
    claim = runner.claim(**P24)
    packet = claim.json()["job"]
    assert packet["kind"] == audit.KIND
    assert "[redacted]" in packet["packet"]["profiles"]["api"]
    events = alice.get(alice.ws(f"/jobs/{packet['job_id']}/events"))
    detail = alice.get(alice.ws(f"/jobs/{packet['job_id']}"))
    haystack = "\n".join(r.text for r in (created, claim, events, detail))
    secrets = [PLANTED, *api.fake.inst_tokens, runner.token]
    assert api.fake.inst_tokens  # the profile read really minted one
    assert [s for s in secrets if s in haystack] == []
    assert "x-access-token" not in haystack and "@github.com" not in haystack


# ── S2.5: settlement ─────────────────────────────────────────────────────────


def test_settlement_records_counts_and_keeps_redacted_outcome(
    runner_world, monkeypatch
):
    api, alice, project = runner_world
    _info, runner = _enrolled(api, alice, repos=BOTH, **P24)
    calls = []

    def plan_actions(
        plan,
        job,
        findings,
        counts,
        control_private,
        repos_private,
        *,
        floor,
        dropped,
        report_path,
    ):
        calls.append((findings, dict(counts), control_private, repos_private))
        paths.append(report_path)
        return []

    paths = []

    monkeypatch.setattr(audit_actions, "plan_actions", plan_actions)
    job_id = _trigger(alice, project).json()["id"]
    packet = runner.claim(**P24).json()["job"]
    assert packet["job_id"] == job_id
    b64 = "AbCdEfGhIjKlMnOpQrSt/UvWxYz0123456789+ab"  # no shape; split by "/"
    findings = [
        _finding(evidence=f"token {PLANTED} key {b64}"),
        _finding(id="f2", severity="S3", fingerprint="sha256:" + "b" * 64),
        # A verified fingerprint mixing digits and letters survives masking.
        _finding(id="case", repo="ACME/api", severity="S4", path="Dockerfile")
        | {"fingerprint": audit.fingerprint_of(_finding(path="Dockerfile"))},
        _finding(id="dup"),  # a duplicate fingerprint keeps the first
        _finding(id="nl", fingerprint=FP + "\n"),
        _finding(id="out", repo="bobco/app", fingerprint="sha256:" + "c" * 64),
        _finding(id="sev", severity="S9", fingerprint="sha256:" + "d" * 64),
        _finding(id="fp", fingerprint="sha256:XYZ"),
        _finding(id="dot", path="../etc/passwd", fingerprint="sha256:" + "e" * 64),
    ]
    body = "Long report line.\n" * 1500  # ~27 KiB: past the generic 8 KiB cut
    report = _report(findings=findings, report=f"# Audit\nleaked {PLANTED}\n{body}")
    r = runner.lease(packet, "complete", outcome=report)
    assert r.status_code == 200, r.text
    assert r.json()["job_state"] == "succeeded"
    job = alice.get(alice.ws(f"/jobs/{job_id}")).json()
    assert job["state"] == "succeeded"
    assert job["note"] == "S1 0 · S2 1 · S3 1 · S4 1 · 6 dropped"
    ((kept, counts, control_private, repos_private),) = calls
    assert [(f["id"], f["repo"]) for f in kept] == [
        ("f1", "acme/api"),
        ("f2", "acme/api"),
        ("case", "acme/api"),  # the packet's casing, for the filing's lookups
    ]
    assert counts == {"S1": 0, "S2": 1, "S3": 1, "S4": 1}
    assert control_private is True and repos_private == {"acme/api": True}
    (path,) = paths  # the summary links the report's file (US6)
    assert path.startswith("audits/") and path.endswith(f"/p-{job_id[:8]}.md")
    with api.db.transaction() as conn:
        (stored,) = conn.execute(
            "SELECT outcome FROM attempts WHERE job_id = %s", (job_id,)
        ).fetchall()
    outcome = stored["outcome"]
    assert len(outcome["findings"]) == len(findings)
    assert outcome["report"] == f"# Audit\nleaked [redacted]\n{body}"
    assert PLANTED not in str(outcome) and PLANTED not in str(job)
    assert outcome["findings"][0]["evidence"] == "token [redacted] key [redacted]"


def test_fingerprint_is_the_runners_hash_of_repo_category_rule_and_path():
    """S3.3: sha256 over the canonical JSON of the lower-cased repository,
    category and rule and the plain path; line and wording never count."""
    canonical = '["acme/api","ci-and-workflows","untrusted-checkout",".github/ci.yml"]'
    want = "sha256:" + hashlib.sha256(canonical.encode()).hexdigest()
    path = ".github\\\\ci.yml/"
    assert audit.fingerprint_of(_finding(repo="ACME/api", path=path)) == want
    assert audit.fingerprint_of(_finding(path=".github/ci.yml", line=9)) == want
    assert audit.fingerprint_of(_finding(rule=None)) is None


def test_failed_report_settles_failed_with_note(runner_world):
    api, alice, project = runner_world
    _info, runner = _enrolled(api, alice, repos=BOTH, **P24)
    job_id = _trigger(alice, project).json()["id"]
    packet = runner.claim(**P24).json()["job"]
    opaque = "Ab3" * 13 + "x"  # 40 characters no credential shape knows
    outcome = {
        "run": {"ok": False, "headline": f"stopped at SECRET={opaque}"},
        "note": f"the findings document failed validation twice: {opaque}",
    }
    r = runner.lease(packet, "fail", outcome=outcome, retryable=False)
    assert r.status_code == 200, r.text
    job = alice.get(alice.ws(f"/jobs/{job_id}")).json()
    assert job["state"] == "failed"
    assert job["note"] == ("the findings document failed validation twice: [redacted]")
    with api.db.transaction() as conn:
        (stored,) = conn.execute(
            "SELECT outcome FROM attempts WHERE job_id = %s", (job_id,)
        ).fetchall()
    assert opaque not in str(stored["outcome"])


def test_lost_lease_requeues_within_cap(runner_world):
    api, alice, project = runner_world
    _info, runner = _enrolled(api, alice, repos=BOTH, **P24)
    job_id = _trigger(alice, project).json()["id"]
    for attempt in range(1, 4):
        packet = runner.claim(**P24).json()["job"]
        assert packet["job_id"] == job_id
        _expire(api, job_id)
        expire_leases(api.db)
        state = alice.get(alice.ws(f"/jobs/{job_id}")).json()["state"]
        assert state == ("queued" if attempt < 3 else "exhausted"), attempt
    assert runner.claim(**P24).json()["job"] is None
