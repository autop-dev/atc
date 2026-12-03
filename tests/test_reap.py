"""`reap_worktrees`: the plane half of the worktree reaper (spec 306, D94).

Planning from the board sweep (one job per due (runner, repo), the job row
as the cadence evidence, the PR map read from GitHub), the protocol-5 and
runner binding of the claim, the claim-time busy branches, the mutual
exclusion with the repo's other jobs on one runner, and the settle that
keeps the revalidated report on the job.
"""

from __future__ import annotations

import datetime as dt
import uuid

import pytest

from atc.api import runner_v1
from atc.flows import credential_recovery, reap
from atc.flows import sweep as sweeps
from atc.protocol import PROTOCOL_MAX
from atc.store import WorkspaceStore, counters
from atc.store.leases import LeaseStore
from atc.store.records import JobRecord
from tests.conftest import requires_db
from tests.harness import RunnerClient
from tests.world import APP, World

pytestmark = requires_db

P5 = {"protocol_min": 1, "protocol_max": PROTOCOL_MAX}
MERGED = "b" * 40
OPEN = "c" * 40


@pytest.fixture(autouse=True)
def fast_poll(monkeypatch):
    monkeypatch.setattr(runner_v1, "CLAIM_POLL_SECONDS", 0.05)


def _no_clones(api):
    api.db.execute("DELETE FROM jobs WHERE kind = 'prepare_repo'")


@pytest.fixture
def world(api):
    fake = api.fake
    fake.issues[("acme/app", 9)] = {"number": 9, "state": "closed", "labels": []}
    fake.add_card("acme", 1, "acme/app", 9, status="Done", state="CLOSED")
    # A squash-merged PR, a closed one, an open one, and a fork's PR.
    fake.add_pull("acme/app", 1, sha=MERGED, ref="feat/issue-1", state="closed")
    fake.pulls[("acme/app", 1)]["merged_at"] = "2026-09-01T00:00:00Z"
    fake.add_pull("acme/app", 2, sha="d" * 40, ref="feat/issue-2", state="closed")
    fake.add_pull("acme/app", 3, sha=OPEN, ref="feat/issue-3")
    fake.add_pull("acme/app", 4, sha="e" * 40, ref="fork-work", head_repo="evil/app")
    w = World(api)
    # Two slots: the exclusion tests must fail on the rule, not the cap.
    api.db.execute("UPDATE runners SET max_concurrent_jobs = 2")
    r = w.runner.register(
        protocol_max=PROTOCOL_MAX,
        repos_ready=["acme/app"],
        runtimes_ready=["claude", "codex"],
        max_concurrent_jobs=2,
    )
    assert r.status_code == 200 and r.json()["protocol"] == PROTOCOL_MAX, r.text
    _no_clones(api)
    return w


def _svc(api):
    return api.app.state.services


def _project(world):
    return WorkspaceStore(world.api.db, world.workspace_id).project(world.project)


def _sweep(world):
    return sweeps.run(_svc(world.api), _project(world))


def _reaps(api) -> list[dict]:
    with api.db.transaction() as conn:
        rows = conn.execute(
            "SELECT id, state, note, packet, priority, mutating, idempotency_key "
            "FROM jobs WHERE kind = 'reap_worktrees' ORDER BY created_at"
        ).fetchall()
    return [dict(r) for r in rows]


def _runner_id(world) -> str:
    with world.api.db.transaction() as conn:
        return str(conn.execute("SELECT id FROM runners LIMIT 1").fetchone()["id"])


# ── planning ─────────────────────────────────────────────────────────────────


def test_a_sweep_queues_one_bound_protocol_5_reap_with_the_pr_map(world):
    report = _sweep(world)
    assert report["state"] == "succeeded", report
    assert report["worktree_reaps"] == ["acme/app@mini"]
    [job] = _reaps(world.api)
    packet = job["packet"]
    assert packet["runner_id"] == _runner_id(world)
    assert packet["min_protocol"] == 5
    assert job["priority"] == "P2" and job["mutating"] is False
    assert job["idempotency_key"] == f"reap_worktrees:{_runner_id(world)}:{APP['id']}"
    prs = packet["reap"]["prs"]
    assert prs["feat/issue-1"] == {"number": 1, "state": "merged", "head_sha": MERGED}
    assert prs["feat/issue-2"]["state"] == "closed"
    assert prs["feat/issue-3"] == {"number": 3, "state": "open", "head_sha": OPEN}
    assert "fork-work" not in prs  # a fork's branch is not in this clone
    assert packet["reap"]["closed_issues"] == [9]


def test_an_open_pr_wins_over_an_older_closed_one_on_the_same_branch(world):
    world.api.fake.add_pull(
        "acme/app", 5, sha="f" * 40, ref="feat/issue-3", state="closed"
    )
    _sweep(world)
    [job] = _reaps(world.api)
    assert job["packet"]["reap"]["prs"]["feat/issue-3"]["number"] == 3


def test_the_job_row_is_the_cadence(world):
    _sweep(world)
    _sweep(world)  # live: not queued again
    assert len(_reaps(world.api)) == 1
    job = world.runner.claim(**P5).json()["job"]
    world.report(job, {"reap": {"counts": {"scanned": 0}}, "note": "nothing"})
    _sweep(world)  # finished just now: not due
    assert len(_reaps(world.api)) == 1
    later = dt.datetime.now(dt.UTC) + dt.timedelta(hours=reap.CADENCE_HOURS, minutes=1)
    queued = reap.plan(_svc(world.api), _project(world), "t", [], now=later)
    # The planner reads GitHub with the token it is given; the fake refuses
    # "t", so the due pair is skipped, not queued with a guessed PR map.
    assert queued == []
    token = sweeps.Sweep(_svc(world.api), _project(world)).token
    assert reap.plan(_svc(world.api), _project(world), token, [], now=later) == [
        "acme/app@mini"
    ]
    assert [j["state"] for j in _reaps(world.api)] == ["succeeded", "queued"]


@pytest.mark.parametrize("protocol_max", [4, 3])
def test_an_older_runner_is_never_planned_for(api, protocol_max):
    w = World(api)
    w.runner.register(repos_ready=["acme/app"])
    # Registered before the floor rose to 16 (spec 027): it can no longer
    # claim, and is never planned for either.
    api.db.execute("UPDATE runners SET protocol = %s", (protocol_max,))
    _no_clones(api)
    assert _sweep(w)["worktree_reaps"] == []
    assert _reaps(api) == []


def test_a_draining_runner_or_one_without_the_repo_gets_none(world, api):
    api.db.execute("UPDATE runners SET drain_requested = TRUE")
    assert _sweep(world)["worktree_reaps"] == []
    api.db.execute("UPDATE runners SET drain_requested = FALSE")
    world.runner.register(repos_ready=[])
    _no_clones(api)
    assert _sweep(world)["worktree_reaps"] == []


def test_a_failed_pr_listing_skips_the_repo_and_the_sweep_succeeds(world, monkeypatch):
    from atc.github.client import GitHubError

    def boom(*_a, **_k):
        raise GitHubError(502, "GET /repos/{repo}/pulls")

    monkeypatch.setattr(reap, "branch_prs", boom)
    report = _sweep(world)
    assert report["state"] == "succeeded"
    assert report["worktree_reaps"] == [] and _reaps(world.api) == []


def test_a_planning_crash_is_a_note_not_a_failed_sweep(world, monkeypatch):
    def boom(*_a, **_k):
        raise RuntimeError("surprise")

    monkeypatch.setattr(reap, "plan", boom)
    report = _sweep(world)
    assert report["state"] == "succeeded"
    assert "worktree reap planning failed" in report["notes"]


# ── claim ────────────────────────────────────────────────────────────────────


def test_only_the_bound_runner_at_protocol_5_claims_it(world, api):
    _sweep(world)
    assert world.runner.claim(protocol_max=4).status_code == 426  # the floor
    info = world.who.post(world.who.ws("/runners"), json={"name": "other"}).json()
    other = RunnerClient(api, info["enrollment_token"])
    other.register(repos_ready=["acme/app"])
    _no_clones(api)
    assert other.claim(**P5).json().get("job") is None
    job = world.runner.claim(**P5).json()["job"]
    assert job["kind"] == "reap_worktrees" and job["repo"]["full_name"] == "acme/app"


def test_the_claim_adds_every_branch_live_work_still_needs(world, api):
    _sweep(world)
    [reap_job] = _reaps(api)
    world.create("ci_fix", pr=3)  # its packet names the open PR's branch
    # A PR job whose packet names only the number: mapped through the PR map.
    LeaseStore(api.db, world.workspace_id).create_job(
        JobRecord(
            id=str(uuid.uuid4()),
            idempotency_key="pr-only:1",
            project_id=world.project,
            kind="pr_review",
            target="acme/app#1",
            priority="P3",
            state="queued",
            packet={"pr": {"number": 1}},
            repo_id=APP["id"],
        )
    )
    with api.db.transaction() as conn:
        counters.set_evidence(
            conn,
            world.workspace_id,
            world.project,
            credential_recovery.key("acme/app", 12),
            {"branch": "feat/issue-12", "sha": "1" * 40},
        )
        # Queued work of this repo outranks the P2 reap; move it aside so the
        # reap is claimed while the other stays queued.
        conn.execute("UPDATE jobs SET priority = 'P3' WHERE kind <> 'reap_worktrees'")
    job = world.runner.claim(**P5).json()["job"]
    assert job["job_id"] == str(reap_job["id"])
    busy = job["packet"]["reap"]["busy_branches"]
    assert {"feat/issue-3", "feat/issue-1", "feat/issue-12"} <= set(busy)
    # The build-time data is still there.
    assert job["packet"]["reap"]["prs"]["feat/issue-1"]["state"] == "merged"


def test_a_leased_reap_and_other_work_of_the_repo_exclude_each_other(world, api):
    _sweep(world)
    job = world.runner.claim(**P5).json()["job"]
    assert job["kind"] == "reap_worktrees"
    other = world.create("noop")
    # Two slots, but the repo is being reaped on this runner.
    assert world.runner.claim(**P5).json().get("job") is None
    world.report(job, {"reap": {"counts": {"scanned": 0}}})
    assert world.runner.claim(**P5).json()["job"]["job_id"] == other["id"]


def test_a_reap_waits_while_other_work_of_the_repo_is_leased(world, api):
    api.db.execute("UPDATE jobs SET priority = 'P3' WHERE kind = 'reap_worktrees'")
    world.create("noop")
    _sweep(world)
    api.db.execute("UPDATE jobs SET priority = 'P3' WHERE kind = 'reap_worktrees'")
    first = world.runner.claim(**P5).json()["job"]
    assert first["kind"] == "noop"
    assert world.runner.claim(**P5).json().get("job") is None


# ── settle ───────────────────────────────────────────────────────────────────

REPORT = {
    "counts": {"scanned": 3, "removed": 1, "preserved": 1, "kept": 1, "pruned": 2},
    "kept_reasons": {"uncommitted changes": 1},
    "removed": [
        {"worktree": "app--feat-issue-1", "branch": "feat/issue-1", "reason": "merged"}
    ],
    "preserved": [
        {
            "worktree": "app--feat-issue-4",
            "branch": "feat/issue-4",
            "reason": "stalled",
            "preserved_as": "attempt-preserve/feat-issue-4-abcdefabcdef",
        }
    ],
    "kept": [
        {
            "worktree": "app--feat-issue-5",
            "branch": "feat/issue-5",
            "reason": "uncommitted changes",
            "secret": "ghs_" + "x" * 36,
            "idle_days": 2,
        }
    ],
}


def test_the_report_is_kept_on_the_job_and_shown_in_the_jobs_api(world, api):
    _sweep(world)
    job = world.runner.claim(**P5).json()["job"]
    r = world.report(job, {"reap": REPORT, "note": "runner summary"})
    assert r.status_code == 200, r.text
    state = world.state(job["job_id"])
    assert state["state"] == "succeeded"
    assert state["note"] == "removed 1, preserved 1, kept 1, pruned 2 of 3 worktrees"
    listed = world.who.get(world.who.ws("/jobs"), params={"kind": "reap_worktrees"})
    [row] = listed.json()
    stored = row["worktree_reap"]
    assert stored["counts"] == REPORT["counts"]
    assert stored["kept"] == [
        {
            "worktree": "app--feat-issue-5",
            "branch": "feat/issue-5",
            "reason": "uncommitted changes",
            "idle_days": "2",
        }
    ]
    assert "ghs_" not in str(stored)
    with api.db.transaction() as conn:
        audit = conn.execute(
            "SELECT detail FROM audit_log WHERE action = 'worktree_reap_settled'"
        ).fetchone()
    assert audit["detail"]["counts"]["removed"] == 1


def test_the_jobs_list_can_leave_reaps_out(world):
    # The console lists agent work without the plane's housekeeping and
    # shows the reap on the project instead; the other jobs stay listed.
    _sweep(world)
    world.create("ci_fix", pr=3)
    every = world.who.get(world.who.ws("/jobs")).json()
    assert {"reap_worktrees", "ci_fix"} <= {j["kind"] for j in every}
    left = world.who.get(
        world.who.ws("/jobs"),
        params={
            "exclude_kind": ["reap_worktrees", "noop"],
            "project_id": world.project,
        },
    )
    assert left.status_code == 200, left.text
    kept = [j["id"] for j in every if j["kind"] not in ("reap_worktrees", "noop")]
    assert kept and [j["id"] for j in left.json()] == kept
    too_many = world.who.get(
        world.who.ws("/jobs"), params={"exclude_kind": [f"k{n}" for n in range(13)]}
    )
    assert too_many.status_code == 422


def test_a_hostile_report_is_bounded(world):
    _sweep(world)
    job = world.runner.claim(**P5).json()["job"]
    hostile = {
        "counts": {"removed": "9" * 30, "kept": -4, "scanned": "x"},
        "kept": [{"worktree": "w" * 5000, "reason": "r"}] * 500,
        "kept_reasons": {f"r{i}": i for i in range(100)},
    }
    world.report(job, {"reap": hostile})
    [row] = world.who.get(
        world.who.ws("/jobs"), params={"kind": "reap_worktrees"}
    ).json()
    stored = row["worktree_reap"]
    assert stored["counts"]["removed"] == 1_000_000
    assert stored["counts"]["kept"] == 0 and stored["counts"]["scanned"] == 0
    assert len(stored["kept"]) == reap.MAX_LISTED
    assert len(stored["kept"][0]["worktree"]) == 200
    assert len(stored["kept_reasons"]) == 40


def test_a_failed_reap_without_a_report_keeps_the_runner_reason(world):
    _sweep(world)
    job = world.runner.claim(**P5).json()["job"]
    world.report(job, {"error": "could not refresh origin: timed out"}, "fail")
    state = world.state(job["job_id"])
    assert state["state"] == "failed"
    assert state["note"].startswith("could not refresh origin")


def test_the_pending_queue_says_to_upgrade_a_protocol_4_runner(world, api):
    _sweep(world)
    world.runner.register(repos_ready=["acme/app"])
    api.db.execute("UPDATE runners SET protocol = 4")  # registered before 16
    _no_clones(api)
    body = world.who.get(world.who.ws(f"/projects/{world.project}/queue")).json()
    waiting = [i for i in body["items"] if i["kind"] == "reap_worktrees"]
    assert waiting and "upgrade autop" in waiting[0]["waiting_on"]
