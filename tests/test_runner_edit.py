"""Editing a runner after creation (D101): `PATCH /runners/{id}`.

A policy edit takes effect on the plane at once: the stored capability is
recomputed as `new policy ∩ last report`, so a narrowed repo or runtime stops
being claimable immediately, and a widened one is claimable immediately when
the runner had already reported it ready — otherwise the prepare_repo planner
clones it (D74). Same guard, tenancy and audit as every console mutation.
"""

from __future__ import annotations

import pytest

from atc.api import runner_v1
from atc.protocol import PLANE_TAG
from atc.store.leases import LeaseStore
from tests.conftest import requires_db
from tests.runnerworld import (
    API_REPO,
    BOB_REPO,
    BOBCO,
    CTL_REPO,
    _enrolled,
    _job_state,
    _noop,
    _runner,
    _tenant,
)

pytestmark = requires_db

BOTH = ("acme/api", "acme/control")


@pytest.fixture(autouse=True)
def fast_poll(monkeypatch):
    monkeypatch.setattr(runner_v1, "CLAIM_POLL_SECONDS", 0.05)


def _patch(who, runner_id, **body):
    return who.patch(who.ws(f"/runners/{runner_id}"), json=body)


def _caps(who, runner_id):
    return who.get(who.ws(f"/runners/{runner_id}")).json()["capabilities"]


def test_widening_repos_uses_the_last_report_at_once(runner_world):
    api, alice, project = runner_world
    info, runner = _enrolled(api, alice, repos=BOTH, repo_ids=[API_REPO["id"]])
    assert _caps(alice, info["id"])["repos"] == ["acme/api"]

    r = _patch(alice, info["id"], repo_ids=[API_REPO["id"], CTL_REPO["id"]])
    assert r.status_code == 200, r.text
    assert r.json()["policy"]["repo_ids"] == [API_REPO["id"], CTL_REPO["id"]]
    assert r.json()["capabilities"]["repos"] == list(BOTH)
    job = _noop(alice, project, repo_id=CTL_REPO["id"])
    assert runner.claim().json()["job"]["job_id"] == job["id"]


def test_narrowing_repos_stops_claims_at_once_and_is_audited(runner_world):
    api, alice, project = runner_world
    info, runner = _enrolled(api, alice, repos=BOTH)
    assert _caps(alice, info["id"])["repos"] == list(BOTH)

    r = _patch(alice, info["id"], repo_ids=[API_REPO["id"]])
    assert r.status_code == 200, r.text
    assert r.json()["capabilities"]["repos"] == ["acme/api"]
    ctl_job = _noop(alice, project, repo_id=CTL_REPO["id"])
    assert runner.claim().json()["job"] is None
    assert _job_state(alice, ctl_job["id"]) == "queued"
    # The runner's next report cannot put it back: policy still narrows it.
    again = runner.register(repos_ready=list(BOTH)).json()
    assert again["capabilities"]["repos"] == ["acme/api"]

    with api.db.transaction() as conn:
        audit = conn.execute(
            "SELECT detail FROM audit_log WHERE action = 'runner_updated'"
        ).fetchone()
    assert audit["detail"]["runner_id"] == info["id"]
    assert audit["detail"]["before"]["policy"]["repo_ids"] is None
    assert audit["detail"]["after"]["policy"]["repo_ids"] == [API_REPO["id"]]


def test_a_stale_capability_read_cannot_claim_a_removed_repo(runner_world):
    """A long poll read the capability before the edit; the claim itself
    re-reads the stored inventory, so the removed repo is not offered."""
    api, alice, project = runner_world
    info, _runner_client = _enrolled(api, alice, repos=BOTH)
    stale = _caps(alice, info["id"])
    assert _patch(alice, info["id"], repo_ids=[API_REPO["id"]]).status_code == 200
    _noop(alice, project, repo_id=CTL_REPO["id"])
    leases = LeaseStore(api.db, alice.workspace_id)
    result = leases.claim_next(
        info["id"],
        lease_seconds=60,
        repo_ids=[API_REPO["id"], CTL_REPO["id"]],
        runtimes=stale["runtimes"],
        online_window=60,
        max_concurrent_jobs=1,
        protocol=1,
        runner_tag=None,
        plane_tag=PLANE_TAG,
        request_id=None,
    )
    assert result is None


def test_runtimes_follow_the_policy_against_the_last_report(runner_world):
    api, alice, _project = runner_world
    info, runner = _runner(api, alice, runtimes=["claude"])
    runner.register(repos_ready=["acme/api"], runtimes_ready=["claude", "codex"])
    rid = info["id"]
    assert _caps(alice, rid)["runtimes"] == ["claude"]

    r = _patch(alice, rid, runtimes=["claude", "codex"])
    assert r.status_code == 200, r.text
    assert r.json()["capabilities"]["runtimes"] == ["claude", "codex"]
    # Allowed but not installed on the runner: waits for its next report.
    r = _patch(alice, rid, runtimes=["gemini", "codex"])
    assert r.json()["capabilities"]["runtimes"] == ["codex"]
    assert _patch(alice, rid, runtimes=["nope"]).status_code == 422


def test_concurrency_is_capped_by_the_runners_own_report(runner_world):
    api, alice, _project = runner_world
    info, runner = _runner(api, alice)
    runner.register(repos_ready=["acme/api"], max_concurrent_jobs=4)
    rid = info["id"]
    assert _caps(alice, rid)["max_concurrent_jobs"] == 1
    assert (
        _patch(alice, rid, max_concurrent_jobs=3).json()["capabilities"][
            "max_concurrent_jobs"
        ]
        == 3
    )
    body = _patch(alice, rid, max_concurrent_jobs=16).json()
    assert body["max_concurrent_jobs"] == 16
    assert body["capabilities"]["max_concurrent_jobs"] == 4
    assert _patch(alice, rid, max_concurrent_jobs=0).status_code == 422


def test_omitted_fields_are_kept_and_null_means_every_repo(runner_world):
    api, alice, _project = runner_world
    info, _ = _enrolled(api, alice, repos=BOTH, repo_ids=[API_REPO["id"]])
    rid = info["id"]
    r = _patch(alice, rid, name="renamed")
    assert r.status_code == 200, r.text
    assert r.json()["name"] == "renamed"
    assert r.json()["policy"]["repo_ids"] == [API_REPO["id"]]

    r = _patch(alice, rid, repo_ids=None)
    assert r.json()["policy"]["repo_ids"] is None
    assert r.json()["capabilities"]["repos"] == list(BOTH)


def test_an_unregistered_runner_is_edited_without_capabilities(runner_world):
    api, alice, _project = runner_world
    info, runner = _runner(api, alice, repo_ids=[API_REPO["id"]])
    r = _patch(alice, info["id"], repo_ids=[CTL_REPO["id"]])
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "pending"
    assert r.json()["capabilities"]["repos"] == []
    # The installer's offer reflects the edit before enrollment.
    offer = runner.http.get(
        "/api/runner/v1/enrollment",
        headers={"Authorization": f"Bearer {runner.token}"},
    ).json()
    assert offer["policy"]["repos"] == ["acme/control"]


def test_widening_queues_a_clone_for_a_repo_the_runner_lacks(runner_world):
    api, alice, _project = runner_world
    info, _ = _enrolled(api, alice, repos=("acme/api",), repo_ids=[API_REPO["id"]])
    assert _patch(alice, info["id"], repo_ids=None).status_code == 200
    with api.db.transaction() as conn:
        rows = conn.execute(
            "SELECT target FROM jobs WHERE kind = 'prepare_repo' AND state = 'queued'"
        ).fetchall()
    assert [r["target"] for r in rows] == ["acme/control"]


def test_rejections(runner_world):
    api, alice, _project = runner_world
    info, _ = _enrolled(api, alice)
    rid = info["id"]
    _runner(api, alice, name="taken")
    assert _patch(alice, rid, repo_ids=[999]).status_code == 422
    assert _patch(alice, rid, name="Bad Name").status_code == 422
    assert _patch(alice, rid, name="taken").status_code == 409
    assert alice.delete(alice.ws(f"/runners/{rid}")).status_code == 204
    assert _patch(alice, rid, name="late").status_code == 422
    assert _patch(alice, "not-a-uuid", name="x").status_code == 404


def test_patch_needs_csrf_and_origin(runner_world):
    api, alice, _project = runner_world
    info, _ = _enrolled(api, alice)
    r = alice.client.patch(alice.ws(f"/runners/{info['id']}"), json={"name": "x"})
    assert r.status_code == 403
    assert alice.get(alice.ws(f"/runners/{info['id']}")).json()["name"] == "mini"


def test_another_workspace_cannot_edit_the_runner(runner_world):
    api, alice, _project = runner_world
    bob, _bob_project = _tenant(api, "bob", 43, BOBCO, [BOB_REPO], "PVT_b")
    info, _ = _enrolled(api, alice)
    assert _patch(bob, info["id"], name="mine").status_code == 404
    # Nor widen his own runner onto alice's repos.
    bob_info, _ = _enrolled(api, bob, repos=("bobco/app",))
    assert _patch(bob, bob_info["id"], repo_ids=[API_REPO["id"]]).status_code == 422
    assert alice.get(alice.ws(f"/runners/{info['id']}")).json()["name"] == "mini"


def test_narrowing_cancels_queued_clones_of_a_removed_repo(runner_world):
    """A queued prepare_repo for a repo the edit removed would clone a repo
    the runner may no longer serve; like revoke, it is cancelled at once."""
    from atc.flows import prepare
    from atc.store.workspace import WorkspaceStore

    api, alice, project = runner_world
    info, runner = _enrolled(api, alice, repos=("acme/api",))
    ws = alice.workspace_id
    p = WorkspaceStore(api.db, ws).project(project)
    clone = LeaseStore(api.db, ws).create_job(
        prepare.build_job(p, info["id"], CTL_REPO["id"], "acme/control", "main")
    )
    work = _noop(alice, project, repo_id=API_REPO["id"])
    assert _patch(alice, info["id"], repo_ids=[API_REPO["id"]]).status_code == 200
    assert _job_state(alice, clone.id) == "cancelled"
    assert _job_state(alice, work["id"]) == "queued"
    assert runner.claim().json()["job"]["job_id"] == work["id"]
