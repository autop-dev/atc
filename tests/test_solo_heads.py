from __future__ import annotations

import uuid

import pytest
from fastapi.testclient import TestClient

from atc.api.runner_v1 import ENROLLMENT_PREFIX
from atc.app import create_app
from atc.auth.sessions import new_token, token_hash
from atc.github import pulls
from atc.protocol import PROTOCOL_MAX
from atc.solo import events, heads
from atc.store.leases import LeaseStore
from atc.store.records import JobRecord
from atc.store.runners import RunnerStore
from tests.runnerworld import _enrolled, _noop
from tests.test_solo_pulls import REPO, _create, _git

pytest_plugins = ("tests.test_solo_events",)


@pytest.fixture
def settle(solo, db):
    services, project, repo_id, *_ = solo
    app = create_app(services.settings, db=db)
    http = TestClient(app)
    enrollment = ENROLLMENT_PREFIX + new_token()
    runner = RunnerStore(db, project.workspace_id).create(
        "solo-runner",
        policy={},
        max_concurrent_jobs=1,
        enrollment_hash=token_hash(enrollment),
    )
    registered = http.post(
        "/api/runner/v1/register",
        headers={"Authorization": f"Bearer {enrollment}"},
        json={
            "protocol_min": PROTOCOL_MAX,
            "protocol_max": PROTOCOL_MAX,
            "repos_ready": [REPO, "local/control"],
        },
    )
    assert registered.status_code == 200, registered.text
    credential = registered.json()["credential"]
    leases = LeaseStore(db, project.workspace_id)

    def terminal(path="complete", *, mutating=True, epoch_offset=0):
        job_id = str(uuid.uuid4())
        leases.create_job(
            JobRecord(
                id=job_id,
                project_id=project.id,
                idempotency_key=job_id,
                kind="noop",
                target="noop",
                priority="P1",
                state="queued",
                packet={},
                repo_id=repo_id,
                mutating=mutating,
            )
        )
        claim = leases.claim_job(job_id, runner.id, 60)
        return http.post(
            f"/api/runner/v1/jobs/{job_id}/{path}",
            headers={"Authorization": f"Bearer {credential}"},
            json={"attempt_id": claim.attempt_id, "epoch": claim.epoch + epoch_offset},
        )

    yield terminal
    app.state.services.releases.close()


def _move(tmp_path):
    worktree = tmp_path / "product"
    _git(worktree, "commit", "--allow-empty", "-qm", "revision")
    return _git(worktree, "rev-parse", "HEAD")


def _snapshot(db, repo_id, number):
    with db.transaction() as conn:
        pull = conn.execute(
            "SELECT head_sha, updated_at FROM forge_items WHERE repo_id = %s AND number = %s",
            (repo_id, number),
        ).fetchone()
        ledger = conn.execute(
            "SELECT workspace_id, project_id, branch, head_sha FROM pushed_branch_heads "
            "WHERE repo_id = %s",
            (repo_id,),
        ).fetchall()
        emitted = conn.execute(
            "SELECT event, action, payload FROM forge_events WHERE repo_id = %s "
            "AND (event = 'push' OR action = 'synchronize') ORDER BY id",
            (repo_id,),
        ).fetchall()
    return pull, ledger, emitted


@pytest.mark.parametrize(
    ("path", "state"),
    [("complete", "succeeded"), ("fail", "failed"), ("abandon", "queued")],
)
def test_moved_head_updates_record_ledger_and_events(
    event_solo, db, settle, tmp_path, path, state
):
    services, project, repo_id, token, _base, old_head = event_solo
    forge = services.github
    number = _create(event_solo)["number"]
    pulls.add_labels(forge, token, REPO, number, ["autop"])
    pulls.mark_ready(forge, token, pulls.pull(forge, token, REPO, number)["node_id"])
    reviewer = services.apps["reviewer"].installation_token(-3).token
    pulls.post_review(
        forge,
        reviewer,
        REPO,
        number,
        commit_id=old_head,
        event="APPROVE",
        body="Looks good",
    )
    assert events.drain(services) == 4
    previous, _, _ = _snapshot(db, repo_id, number)
    head = _move(tmp_path)

    response = settle(path)

    assert response.status_code == 200, response.text
    assert response.json() == {"job_state": state}
    pull, (entry,), (push, sync) = _snapshot(db, repo_id, number)
    assert pull["head_sha"] == head
    assert pull["updated_at"] > previous["updated_at"]
    assert (str(entry["workspace_id"]), str(entry["project_id"])) == (
        project.workspace_id,
        project.id,
    )
    assert (entry["branch"], entry["head_sha"]) == ("work", head)
    assert (push["event"], push["action"]) == ("push", "")
    assert (sync["event"], sync["action"]) == ("pull_request", "synchronize")
    for event in (push, sync):
        payload = event["payload"]
        assert payload["sender"] == {"login": "autop-coder[bot]"}
        assert payload["repository"]["id"] == repo_id
        assert (payload["before"], payload["after"]) == (old_head, head)
    assert push["payload"]["ref"] == "refs/heads/work"
    assert sync["payload"]["pull_request"] == pulls.pull(forge, token, REPO, number)
    (approval,) = pulls.reviews(forge, token, REPO, number)
    assert (approval["state"], approval["commit_id"]) == ("APPROVED", old_head)
    assert events.drain(services) == 2
    with db.transaction() as conn:
        assert (
            conn.execute(
                "SELECT 1 FROM jobs WHERE workspace_id = %s AND project_id = %s "
                "AND kind = 'pr_review' AND packet #>> '{pr,head_sha}' = %s",
                (project.workspace_id, project.id, head),
            ).fetchone()
            is not None
        )


def test_unmoved_head_records_nothing(solo, db, settle):
    number = _create(solo)["number"]
    previous = _snapshot(db, solo[2], number)

    assert settle().json() == {"job_state": "succeeded"}
    assert _snapshot(db, solo[2], number) == previous


def test_non_mutating_job_does_not_observe(solo, db, settle, tmp_path, monkeypatch):
    number = _create(solo)["number"]
    previous = _snapshot(db, solo[2], number)
    _move(tmp_path)
    monkeypatch.setattr(
        heads, "observe", lambda *_: pytest.fail("read-only job observed")
    )

    assert settle(mutating=False).json() == {"job_state": "succeeded"}
    assert _snapshot(db, solo[2], number) == previous


def test_failed_observation_rolls_back_and_retries_at_next_settle(
    solo, db, settle, tmp_path, monkeypatch, caplog
):
    services, project, repo_id, *_ = solo
    number = _create(solo)["number"]
    assert events.drain(services) == 1
    previous = _snapshot(db, repo_id, number)
    head = _move(tmp_path)
    record = events.record

    assert settle(epoch_offset=1).status_code == 409
    assert _snapshot(db, repo_id, number) == previous

    def fail_on_sync(conn, repo_id, event, action, payload):
        with db.transaction() as other:
            row = other.execute(
                "SELECT state FROM jobs WHERE workspace_id = %s AND project_id = %s "
                "AND state = 'succeeded'",
                (project.workspace_id, project.id),
            ).fetchone()
            assert row is not None
        record(conn, repo_id, event, action, payload)
        if action == "synchronize":
            raise RuntimeError("simulated event write failure")

    with monkeypatch.context() as patch:
        patch.setattr(events, "record", fail_on_sync)
        assert settle().json() == {"job_state": "succeeded"}

    assert "Post-settle observation failed" in caplog.text
    assert "RuntimeError" in caplog.text
    assert "simulated event write failure" not in caplog.text
    assert _snapshot(db, repo_id, number) == previous
    assert events.drain(services) == 0
    assert settle().json() == {"job_state": "succeeded"}
    assert _snapshot(db, repo_id, number)[0]["head_sha"] == head
    assert events.drain(services) == 2
    assert settle().json() == {"job_state": "succeeded"}
    assert events.drain(services) == 0


def test_cloud_settle_calls_are_unchanged(runner_world, monkeypatch):
    api, alice, project = runner_world
    assert not hasattr(api.app.state.services.github, "after_settle")
    _, runner = _enrolled(api, alice)
    job = _noop(alice, project)
    packet = runner.claim().json()["job"]
    assert packet["job_id"] == job["id"]
    monkeypatch.setattr(LeaseStore, "get_job", lambda *_: pytest.fail("extra job read"))

    assert runner.lease(packet, "complete").json() == {"job_state": "succeeded"}
