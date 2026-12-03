"""A branch is a queue (C43): change-making jobs on one repository branch run
one at a time, on any runner, in claim order.

landing#20: a conflict_fix was claimed three times in seconds into the
worktree a running address_review held, abandoned each time and ended in a
false needs-human. The claim now leaves such a job queued until the branch's
holder ends; read-only work and other branches are unaffected.
"""

from __future__ import annotations

import concurrent.futures
import json
import uuid

import pytest
from psycopg.types.json import Jsonb

from atc.flows import pending_queue
from atc.store import WorkspaceStore
from atc.store.leases import LeaseStore, branch_of
from tests.conftest import requires_db
from tests.harness import RunnerClient
from tests.world import APP, World

pytestmark = requires_db


@pytest.fixture
def world(api):
    w = World(api)
    _widen(api, 4)
    return w


def _widen(api, slots: int) -> None:
    api.db.execute("UPDATE runners SET max_concurrent_jobs = %s", (slots,))
    api.db.execute(
        "UPDATE runner_capabilities SET inventory = inventory || %s",
        (Jsonb({"max_concurrent_jobs": slots}),),
    )


def _queue(world, packet: dict, *, mutating: bool = True, kind: str = "noop") -> str:
    job_id = str(uuid.uuid4())
    world.api.db.execute(
        "INSERT INTO jobs (id, workspace_id, project_id, idempotency_key, kind, "
        "target, priority, state, repo_id, mutating, packet) VALUES "
        "(%s, %s, %s, %s, %s, 'acme/app#30', 'P1', 'queued', %s, %s, %s)",
        (
            job_id,
            world.workspace_id,
            world.project,
            f"k-{job_id}",
            kind,
            APP["id"],
            mutating,
            Jsonb(packet),
        ),
    )
    return job_id


def _claim(world) -> dict | None:
    return world.runner.claim().json()["job"]


def _end(world, job_id: str) -> None:
    world.api.db.execute("UPDATE jobs SET state = 'succeeded' WHERE id = %s", (job_id,))
    world.api.db.execute("DELETE FROM leases WHERE job_id = %s", (job_id,))


def test_a_second_job_on_a_busy_branch_waits_for_the_holder(world):
    first = _queue(world, {"branch": "feat/issue-9"})
    second = _queue(world, {"branch": "feat/issue-9"})
    assert _claim(world)["job_id"] == first
    # A free slot, but the branch is held: nothing is claimed, no abandon.
    assert _claim(world) is None
    assert world.state(second)["state"] == "queued"
    _end(world, first)
    assert _claim(world)["job_id"] == second


def test_a_reconciling_holder_still_holds_the_branch(world):
    first = _queue(world, {"branch": "feat/issue-9"})
    _queue(world, {"branch": "feat/issue-9"})
    assert _claim(world)["job_id"] == first
    world.api.db.execute(
        "UPDATE jobs SET state = 'reconciling' WHERE id = %s", (first,)
    )
    assert _claim(world) is None


def test_other_branches_and_read_only_work_are_not_held(world):
    holder = _queue(world, {"branch": "feat/issue-9"})
    other = _queue(world, {"branch": "feat/issue-10"})
    reader = _queue(world, {"branch": "feat/issue-9"}, mutating=False)
    unscoped = _queue(world, {})
    claimed = {_claim(world)["job_id"] for _ in range(4)}
    assert claimed == {holder, other, reader, unscoped}


def test_a_pre_review_branch_under_pr_counts(world):
    # pre_review carries its branch as `packet.pr.branch` and repairs on it.
    first = _queue(world, {"pr": {"number": 30, "branch": "feat/issue-9"}})
    second = _queue(world, {"branch": "feat/issue-9"})
    assert _claim(world)["job_id"] == first
    assert _claim(world) is None
    _end(world, first)
    assert _claim(world)["job_id"] == second


def test_the_branch_is_held_across_runners(world, api):
    first = _queue(world, {"branch": "feat/issue-9"})
    _queue(world, {"branch": "feat/issue-9"})
    info = world.who.post(world.who.ws("/runners"), json={"name": "m2"}).json()
    other = RunnerClient(api, info["enrollment_token"])
    other.register(repos_ready=["acme/app", "acme/control"], runtimes_ready=["claude"])
    assert _claim(world)["job_id"] == first
    assert other.claim().json()["job"] is None


def test_concurrent_claims_never_take_one_branch_twice(world, api):
    """The advisory lock closes the race the claim query alone leaves: every
    racer may read "no holder" before any commits."""
    for _ in range(6):
        _queue(world, {"branch": "feat/issue-9"})
    for n in range(5):
        info = world.who.post(world.who.ws("/runners"), json={"name": f"r{n}"})
        RunnerClient(api, info.json()["enrollment_token"]).register(
            repos_ready=["acme/app", "acme/control"], runtimes_ready=["claude"]
        )
    _widen(api, 4)
    with api.db.transaction() as conn:
        runners = [str(r["id"]) for r in conn.execute("SELECT id FROM runners")]
    store = LeaseStore(api.db, world.workspace_id)

    def claim(runner_id: str):
        return store.claim_next(
            runner_id,
            lease_seconds=60,
            repo_ids=[APP["id"]],
            runtimes=["claude"],
            online_window=60,
            max_concurrent_jobs=4,
            protocol=1,
            runner_tag=None,
            plane_tag="p",
            request_id=None,
        )

    with concurrent.futures.ThreadPoolExecutor(max_workers=len(runners) * 2) as pool:
        claims = [c for c in pool.map(claim, runners * 2) if c is not None]
    assert len(claims) == 1
    with api.db.transaction() as conn:
        leased = conn.execute(
            "SELECT count(*) AS n FROM jobs WHERE state = 'leased'"
        ).fetchone()["n"]
    assert leased == 1


def test_the_queue_view_says_which_job_holds_the_branch(world, api):
    first = _queue(world, {"branch": "feat/issue-9"})
    second = _queue(world, {"branch": "feat/issue-9"})
    assert _claim(world)["job_id"] == first
    api.db.execute("UPDATE jobs SET kind = 'address_review' WHERE id = %s", (first,))
    project = WorkspaceStore(api.db, world.workspace_id).project(world.project)
    with api.db.transaction() as conn:
        view = pending_queue.view(conn, project, online_window=60)
    (item,) = [i for i in view["items"] if i["job_id"] == second]
    assert item["waiting_on"] == "the address_review job running on its branch"
    assert "feat/issue-9" not in json.dumps(view)


@pytest.mark.parametrize(
    ("packet", "expected"),
    [
        ({"branch": "feat/issue-9"}, "feat/issue-9"),
        ({"pr": {"branch": "feat/x"}}, "feat/x"),
        ({"branch": "", "pr": {"branch": "feat/x"}}, "feat/x"),
        ({"pr": "12"}, None),
        ({}, None),
    ],
)
def test_branch_of(packet, expected):
    assert branch_of(packet) == expected
