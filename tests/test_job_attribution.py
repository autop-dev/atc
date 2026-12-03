"""Runner attribution of console job-list rows (control spec 024 US1): one
workspace-scoped batch read, never a lookup per job."""

from __future__ import annotations

import contextlib
import uuid

import pytest

from atc.store import job_attribution
from tests.conftest import requires_db
from tests.harness import RunnerClient
from tests.runnerworld import BOB_REPO, BOBCO, _enrolled, _noop, _tenant
from tests.world import World

pytestmark = requires_db


class _Counted:
    """The database, counting every statement the helper executes."""

    def __init__(self, db):
        self.db = db
        self.statements = 0

    @contextlib.contextmanager
    def transaction(self):
        with self.db.transaction() as conn:
            outer = self

            class _Conn:
                def execute(self, *args, **kwargs):
                    outer.statements += 1
                    return conn.execute(*args, **kwargs)

            yield _Conn()


def _claimed(who, project, runner) -> tuple[str, str]:
    job = _noop(who, project)
    claimed = runner.claim().json()["job"]
    assert claimed["job_id"] == job["id"]
    return job["id"], claimed["attempt_id"]


def test_attribution_workspace_and_bounded_batch(api):
    w = World(api)
    info = w.who.post(w.who.ws("/runners"), json={"name": "studio-2"}).json()
    alice_runner = RunnerClient(api, info["enrollment_token"])
    alice_runner.register(repos_ready=["acme/app", "acme/control"])
    alice_job, _ = _claimed(w.who, w.project, alice_runner)
    alice_queued = _noop(w.who, w.project)["id"]

    bob, bob_project = _tenant(api, "bob", 77, BOBCO, [BOB_REPO], "PVT_b")
    bob_info, bob_runner = _enrolled(api, bob, "studio-1", repos=("bobco/app",))
    bob_job, _ = _claimed(bob, bob_project, bob_runner)

    # Each tenant's list, filtered or not, attributes only its own jobs.
    for who, project, own, other, name in (
        (w.who, w.project, alice_job, bob_job, "studio-2"),
        (bob, bob_project, bob_job, alice_job, "studio-1"),
    ):
        for params in ({"state": "leased"}, {"project_id": project, "kind": "noop"}):
            rows = who.get(who.ws("/jobs"), params=params).json()
            runners = {r["id"]: r["runner"] for r in rows}
            assert other not in runners, params
            assert runners[own]["name"] == name, params
            assert runners[own]["source"] == "current", params
    r = bob.get(bob.ws("/jobs"), params={"project_id": w.project, "state": "leased"})
    assert r.status_code == 404 and r.json() == {"detail": "not found"}

    # A foreign job id resolves to nothing; a foreign runner id lends no name.
    counted = _Counted(api.db)
    got = job_attribution.runners(
        counted, w.workspace_id, [alice_job, alice_queued, bob_job]
    )
    assert counted.statements == 1  # one batch, not one lookup per job
    assert got == {
        alice_job: {"id": info["id"], "name": "studio-2", "source": "current"},
        alice_queued: {"id": None, "name": None, "source": "none"},
        bob_job: {"id": None, "name": None, "source": "none"},
    }
    api.db.execute(
        "UPDATE leases SET runner_id = %s WHERE job_id = %s",
        (bob_info["id"], alice_job),
    )
    foreign = job_attribution.runners(api.db, w.workspace_id, [alice_job])
    assert foreign[alice_job] == {
        "id": bob_info["id"],
        "name": None,
        "source": "current",
    }

    empty = _Counted(api.db)
    assert job_attribution.runners(empty, w.workspace_id, []) == {}
    assert empty.statements == 0
    too_many = [str(uuid.uuid4()) for _ in range(job_attribution.MAX_JOBS + 1)]
    with pytest.raises(ValueError):
        job_attribution.runners(api.db, w.workspace_id, too_many)
