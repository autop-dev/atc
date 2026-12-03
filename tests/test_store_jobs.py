"""Job/claim/lease/lock/event store: the core's US1 acceptance tests, ported.

Source: example-org/autopilot-core@bfd28f6 tests/test_postgres_store.py. Each test keeps
its original assertion and now runs inside a workspace; the cross-workspace
tests at the bottom are new (SC-001, FR-007).
"""

from __future__ import annotations

import concurrent.futures
import datetime as dt
import hashlib
import uuid

import pytest

from atc.db import Conflict, Database, NotFound, SchemaMismatch, StoreUnavailable
from atc.store import JobStore, prune_event_details
from atc.store.leases import LeaseStore, expire_leases, grant_restart_grace
from atc.store.records import JobRecord
from atc.store.runners import RunnerStore
from tests import factories as f
from tests.conftest import requires_db

pytestmark = requires_db


@pytest.fixture
def ws(db):
    """(workspace_id, project, JobStore) for one tenant."""
    return f.workspace_with_project(db, "alice", 1)


def test_restart_preserves_attempt_lease_and_ordered_events(db, ws, migrated_url):
    ws_id, project, store = ws
    job = store.create_job(f.job(project.id, key="restart"))
    claim = store.claim_job(job.id, runner_id="runner-a", lease_seconds=60)
    store.append_event(claim.attempt_id, sequence=1, kind="progress", detail={"m": 1})
    store.append_event(claim.attempt_id, sequence=2, kind="summary", detail={"m": 2})

    restarted_db = Database(migrated_url)
    try:
        restarted = JobStore(restarted_db, ws_id)
        assert restarted.get_job(job.id).id == job.id
        assert restarted.attempts_for_job(job.id) == [claim.attempt_id]
        assert [e.sequence for e in restarted.events_for_attempt(claim.attempt_id)] == [
            0,
            1,
            2,
        ]
        with pytest.raises(Conflict, match="already leased"):
            restarted.claim_job(job.id, runner_id="runner-b", lease_seconds=60)
    finally:
        restarted_db.close()


def test_expired_lease_is_audited_and_reclaimed_with_a_higher_epoch(db, ws):
    _, project, store = ws
    # Read-only work: an expired lease is fenced and the job reclaimed.
    job = store.create_job(f.job(project.id, key="expired-recovery", mutating=False))
    first = store.claim_job(job.id, runner_id="runner-a", lease_seconds=60)
    db.execute(
        "UPDATE leases SET expires_at = CURRENT_TIMESTAMP - INTERVAL '1 second' "
        "WHERE job_id = %s",
        (job.id,),
    )

    second = store.claim_job(job.id, runner_id="runner-b", lease_seconds=60)

    assert second.ordinal == 2
    # Fencing: the new owner's epoch strictly exceeds the fenced owner's (D4).
    assert second.epoch > first.epoch
    attempts = store.attempt_records_for_job(job.id)
    assert [(r["runner_id"], r["state"]) for r in attempts] == [
        ("runner-a", "lost"),
        ("runner-b", "active"),
    ]
    assert [e.kind for e in store.events_for_attempt(first.attempt_id)] == [
        "claimed",
        "lease-expired",
    ]


def test_plane_restart_grace_keeps_live_leases_its_downtime_starved(db, ws):
    """C26: during a deploy heartbeats get 503; the restarted plane must not
    fence a lease only because it could not be renewed while it was down."""
    _, project, store = ws
    starved = store.create_job(f.job(project.id, key="grace-starved", mutating=True))
    fresh = store.create_job(f.job(project.id, key="grace-fresh", mutating=True))
    first = store.claim_job(starved.id, runner_id="runner-a", lease_seconds=60)
    store.claim_job(fresh.id, runner_id="runner-a", lease_seconds=600)
    db.execute(
        "UPDATE leases SET expires_at = CURRENT_TIMESTAMP - INTERVAL '5 seconds' "
        "WHERE job_id = %s",
        (starved.id,),
    )
    long_lease = store.lease_record(fresh.id)["expires_at"]
    assert grant_restart_grace(db, 60) == 1  # never shortens a longer lease
    assert store.lease_record(fresh.id)["expires_at"] == long_lease
    assert expire_leases(db) == 0
    lease = store.lease_record(starved.id)
    assert str(lease["attempt_id"]) == first.attempt_id
    assert lease["epoch"] == first.epoch
    assert [r["state"] for r in store.attempt_records_for_job(starved.id)] == ["active"]


def test_completion_transitions_job_releases_ownership_and_appends_audit(ws):
    _, project, store = ws
    job = store.create_job(f.job(project.id, key="terminal-transition"))
    claim = store.claim_job(job.id, runner_id="runner-a", lease_seconds=60)
    store.acquire_lock("target:o/r#1", claim.attempt_id, ttl_seconds=60)

    store.complete_attempt(claim.attempt_id, state="succeeded")
    store.complete_attempt(claim.attempt_id, state="succeeded")

    assert store.get_job(job.id).state == "succeeded"
    assert store.attempt_records_for_job(job.id)[0]["state"] == "succeeded"
    assert store.lock_record("target:o/r#1") is None
    assert [e.kind for e in store.events_for_attempt(claim.attempt_id)] == [
        "claimed",
        "terminal",
    ]
    with pytest.raises(Conflict, match="already leased"):
        store.claim_job(job.id, runner_id="runner-b", lease_seconds=60)


def test_recurring_job_reuses_logical_key_after_terminal_transition(ws):
    _, project, store = ws
    first = store.create_job(f.job(project.id, key="sweep:fixture"))
    claim = store.claim_job(first.id, runner_id="runner-a", lease_seconds=60)
    store.complete_attempt(claim.attempt_id)
    candidate = f.job(project.id, key="sweep:fixture")

    second = store.create_job(candidate, replace_terminal=True)

    assert second.id == candidate.id
    assert store.get_job_by_idempotency_key("sweep:fixture").id == second.id
    assert store.get_job(first.id).state == "succeeded"
    assert store.attempts_for_job(first.id) == [claim.attempt_id]


@pytest.mark.parametrize("state", ["queued", "retrying"])
def test_recurring_job_deduplicates_a_nonterminal_predecessor(db, ws, state):
    _, project, store = ws
    first = store.create_job(f.job(project.id, key="sweep:fixture"))
    db.execute("UPDATE jobs SET state = %s WHERE id = %s", (state, first.id))

    second = store.create_job(
        f.job(project.id, key="sweep:fixture"), replace_terminal=True
    )

    assert second.id == first.id


def test_unavailable_and_wrong_revision_fail_closed(db):
    unavailable = Database("postgresql://atc:atc@127.0.0.1:1/atc", timeout=0.2)
    with pytest.raises(StoreUnavailable):
        unavailable.readiness()
    unavailable.close()

    db.readiness()
    assert db.accepting_work is True
    db.execute(
        "INSERT INTO schema_migrations (version, name, checksum) "
        "VALUES (999, 'future', 'x')"
    )
    try:
        with pytest.raises(SchemaMismatch):
            db.readiness()
        assert db.accepting_work is False
        # Every transition re-checks, not just readiness (FR-010).
        with pytest.raises(SchemaMismatch):
            f.tenant(db, "late")
    finally:
        db.execute("DELETE FROM schema_migrations WHERE version = 999")


def test_concurrent_claim_and_lock_races_admit_one_owner(ws):
    """SC-001: 100 writers see a deterministic conflict, never a second owner."""
    _, project, store = ws
    job = store.create_job(f.job(project.id, key="one-claim"))

    def claim(number: int):
        try:
            return store.claim_job(
                job.id, runner_id=f"runner-{number}", lease_seconds=60
            )
        except Conflict:
            return None

    with concurrent.futures.ThreadPoolExecutor(max_workers=32) as pool:
        claims = list(pool.map(claim, range(100)))
    assert len([c for c in claims if c is not None]) == 1

    attempts = []
    for number in range(100):
        race_job = store.create_job(f.job(project.id, key=f"lock-{number}"))
        attempts.append(
            store.claim_job(race_job.id, f"lock-runner-{number}", 60).attempt_id
        )

    def lock(attempt_id: str):
        try:
            return store.acquire_lock("target:autop-dev/atc-alpha#1", attempt_id, 60)
        except Conflict:
            return None

    with concurrent.futures.ThreadPoolExecutor(max_workers=32) as pool:
        locks = list(pool.map(lock, attempts))
    assert len([v for v in locks if v is not None]) == 1


def test_retention_prunes_only_expired_detail_in_bounded_batches(db, ws):
    _, project, store = ws
    job = store.create_job(f.job(project.id, key="retention"))
    claim = store.claim_job(job.id, runner_id="runner-a", lease_seconds=60)
    old = dt.datetime.now(dt.UTC) - dt.timedelta(days=91)
    store.append_event(
        claim.attempt_id,
        sequence=1,
        kind="log",
        detail={"m": "expired"},
        occurred_at=old,
    )
    store.append_event(
        claim.attempt_id,
        sequence=2,
        kind="summary",
        detail={"m": "audit"},
        occurred_at=old,
    )
    store.complete_attempt(claim.attempt_id)
    active_job = store.create_job(f.job(project.id, key="retention-active"))
    active = store.claim_job(active_job.id, runner_id="runner-b", lease_seconds=60)
    store.append_event(
        active.attempt_id, sequence=1, kind="log", detail={"m": "keep"}, occurred_at=old
    )

    assert prune_event_details(db, retention_days=90, batch_size=1) == 1
    assert prune_event_details(db, retention_days=90, batch_size=1) == 0
    assert [e.kind for e in store.events_for_attempt(claim.attempt_id)] == [
        "claimed",
        "summary",
        "terminal",
    ]
    assert [e.kind for e in store.events_for_attempt(active.attempt_id)] == [
        "claimed",
        "log",
    ]


def test_expired_mutating_work_reconciles_instead_of_retrying(db, ws):
    """D4: a lost lease on work that may have pushed/commented/merged is never
    blindly retried; the fencing commits even though the claim is refused."""
    _, project, store = ws
    job = store.create_job(f.job(project.id, key="mutating"))
    first = store.claim_job(job.id, runner_id="runner-a", lease_seconds=60)
    db.execute(
        "UPDATE leases SET expires_at = CURRENT_TIMESTAMP - INTERVAL '1 second' "
        "WHERE job_id = %s",
        (job.id,),
    )
    with pytest.raises(Conflict, match="reconciling"):
        store.claim_job(job.id, runner_id="runner-b", lease_seconds=60)
    assert store.get_job(job.id).state == "reconciling"
    assert store.lease_record(job.id) is None
    assert [e.kind for e in store.events_for_attempt(first.attempt_id)] == [
        "claimed",
        "lease-expired",
    ]


# ── tenancy (new) ────────────────────────────────────────────────────────────


def test_races_across_two_workspaces_never_interact(db):
    """SC-001: same lock key and idempotency key in two workspaces, 100 racers
    each — exactly one owner per workspace, and neither sees the other."""
    _, project_a, store_a = f.workspace_with_project(db, "alice", 1)
    _, project_b, store_b = f.workspace_with_project(db, "bob", 2)
    job_a = store_a.create_job(f.job(project_a.id, key="shared-key"))
    job_b = store_b.create_job(f.job(project_b.id, key="shared-key"))
    assert job_a.id != job_b.id

    def claim(args):
        store, job_id, n = args
        try:
            return store.claim_job(job_id, runner_id=f"r{n}", lease_seconds=60)
        except Conflict:
            return None

    work = [(store_a, job_a.id, n) for n in range(100)]
    work += [(store_b, job_b.id, n) for n in range(100)]
    with concurrent.futures.ThreadPoolExecutor(max_workers=32) as pool:
        claims = [c for c in pool.map(claim, work) if c is not None]
    assert sorted(c.job_id for c in claims) == sorted([job_a.id, job_b.id])

    attempt = {c.job_id: c.attempt_id for c in claims}
    store_a.acquire_lock("target:x#1", attempt[job_a.id], 60)
    # Same key, other workspace: an independent lock, not a conflict.
    assert store_b.acquire_lock("target:x#1", attempt[job_b.id], 60) == "target:x#1"
    assert (
        store_a.lock_record("target:x#1")["attempt_id"]
        != (store_b.lock_record("target:x#1")["attempt_id"])
    )


def test_foreign_ids_are_not_found_in_another_workspace(db):
    _, project_a, store_a = f.workspace_with_project(db, "alice", 1)
    _, _, store_b = f.workspace_with_project(db, "bob", 2)
    job_a = store_a.create_job(f.job(project_a.id))
    claim_a = store_a.claim_job(job_a.id, runner_id="r", lease_seconds=60)

    with pytest.raises(NotFound):
        store_b.get_job(job_a.id)
    with pytest.raises(NotFound):
        store_b.claim_job(job_a.id, runner_id="thief", lease_seconds=60)
    with pytest.raises(NotFound):
        store_b.complete_attempt(claim_a.attempt_id)
    with pytest.raises(NotFound):
        store_b.append_event(claim_a.attempt_id, sequence=5, kind="log", detail={})
    with pytest.raises(NotFound):
        store_b.acquire_lock("k", claim_a.attempt_id, 60)
    # A job cannot be filed under another workspace's project.
    with pytest.raises(NotFound):
        store_b.create_job(f.job(project_a.id))
    assert store_b.events_for_attempt(claim_a.attempt_id) == []
    assert store_b.lease_record(job_a.id) is None
    # The victim's state is untouched.
    assert store_a.lease_record(job_a.id)["runner_id"] == "r"


# ── prepare_repo claim addressing ────────────────────────────────────────────


def test_prepare_repo_claims_fail_closed_without_a_runner_id(db, ws):
    """claim_next's prepare_repo predicate compares packet->>'runner_id' to the
    claiming runner's id with SQL `=`; a missing key or an explicit JSON null
    must never match, the same way NULL never equals a value in SQL.

    Built with `JobRecord` directly rather than `f.job(...)`: that factory
    hardcodes `kind` and `packet` ahead of `**extra`, so passing either
    through `**extra` raises `TypeError: got multiple values for keyword
    argument` — it does not support overriding them.
    """
    ws_id, project, _store = ws
    runner = RunnerStore(db, ws_id).create(
        "r",
        policy={},
        max_concurrent_jobs=1,
        enrollment_hash=hashlib.sha256(b"prepare-repo-fail-closed").hexdigest(),
    )
    repo_packet = {"id": 1, "full_name": "alice-org/app", "default_branch": "main"}

    def prepare_job(key: str, packet: dict) -> JobRecord:
        return JobRecord(
            id=str(uuid.uuid4()),
            idempotency_key=key,
            project_id=project.id,
            kind="prepare_repo",
            target=repo_packet["full_name"],
            priority="P0",
            state="queued",
            packet=packet,
            repo_id=None,
            runtime=None,
            mutating=False,
        )

    lease_store = LeaseStore(db, ws_id)
    lease_store.create_job(prepare_job("no-runner-id-key", {"repo": repo_packet}))
    lease_store.create_job(
        prepare_job("null-runner-id-key", {"runner_id": None, "repo": repo_packet})
    )

    def claim():
        return lease_store.claim_next(
            runner.id,
            lease_seconds=60,
            repo_ids=[],
            runtimes=[],
            online_window=60,
            max_concurrent_jobs=1,
            protocol=1,
            runner_tag=None,
            plane_tag="p",
            request_id=None,
        )

    assert claim() is None
    assert claim() is None


def test_store_cannot_be_built_without_a_workspace(db):
    for bad in ("", "not-a-uuid", None):
        with pytest.raises(NotFound):
            JobStore(db, bad)  # type: ignore[arg-type]


# ── execution end (spec 004 US1, FR-003) ─────────────────────────────────────


def _attempt_row(db, attempt_id: str) -> dict:
    with db.transaction() as conn:
        return conn.execute(
            "SELECT state, updated_at, execution_ended_at, CURRENT_TIMESTAMP AS now "
            "FROM attempts WHERE id = %s",
            (attempt_id,),
        ).fetchone()


def _touch_later(db, attempt_id: str) -> None:
    """A later reconciliation or other update of the same rows."""
    db.execute(
        "UPDATE attempts SET updated_at = CURRENT_TIMESTAMP + INTERVAL '1 hour', "
        "outcome = '{\"reconciled\": true}'::jsonb WHERE id = %s",
        (attempt_id,),
    )
    db.execute(
        "UPDATE jobs SET updated_at = CURRENT_TIMESTAMP + INTERVAL '1 hour' "
        "WHERE id = (SELECT job_id FROM attempts WHERE id = %s)",
        (attempt_id,),
    )


def test_execution_end_frozen_on_finish_complete_and_expiry(db, ws):
    ws_id, project, store = ws
    leases = LeaseStore(db, ws_id)

    # An active attempt has no end.
    done = store.create_job(f.job(project.id, key="end-complete"))
    claim = store.claim_job(done.id, runner_id="runner-a", lease_seconds=60)
    assert _attempt_row(db, claim.attempt_id)["execution_ended_at"] is None

    # `complete_attempt`: set in the ending transaction.
    store.complete_attempt(claim.attempt_id, state="succeeded")
    completed = _attempt_row(db, claim.attempt_id)
    assert completed["execution_ended_at"] == completed["updated_at"]
    _touch_later(db, claim.attempt_id)
    store.complete_attempt(claim.attempt_id, state="succeeded")  # replay
    after = _attempt_row(db, claim.attempt_id)
    assert after["updated_at"] > completed["updated_at"]
    assert after["execution_ended_at"] == completed["execution_ended_at"]

    # Runner finish through `LeaseStore.finish`.
    fin = store.create_job(f.job(project.id, key="end-finish"))
    claim = store.claim_job(fin.id, runner_id="runner-a", lease_seconds=60)
    args = (fin.id, claim.attempt_id, claim.epoch, "runner-a")
    assert leases.finish(*args, outcome="failed", detail={}) == "failed"
    finished = _attempt_row(db, claim.attempt_id)
    assert finished["execution_ended_at"] == finished["updated_at"]
    _touch_later(db, claim.attempt_id)
    assert leases.finish(*args, outcome="failed", detail={}) == "failed"  # replay
    assert (
        _attempt_row(db, claim.attempt_id)["execution_ended_at"]
        == finished["execution_ended_at"]
    )

    # Lease expiry: the end is the lease's expiry time, not the sweep's.
    gone = store.create_job(f.job(project.id, key="end-lost", mutating=False))
    first = store.claim_job(gone.id, runner_id="runner-a", lease_seconds=60)
    db.execute(
        "UPDATE leases SET expires_at = CURRENT_TIMESTAMP - INTERVAL '90 seconds' "
        "WHERE job_id = %s",
        (gone.id,),
    )
    expiry = store.lease_record(gone.id)["expires_at"]
    assert expire_leases(db) == 1
    lost = _attempt_row(db, first.attempt_id)
    assert lost["state"] == "lost"
    assert lost["execution_ended_at"] == expiry
    assert lost["updated_at"] - expiry >= dt.timedelta(seconds=90)
    # The retry and a later update of the lost row leave its end alone.
    second = store.claim_job(gone.id, runner_id="runner-b", lease_seconds=60)
    _touch_later(db, first.attempt_id)
    assert _attempt_row(db, first.attempt_id)["execution_ended_at"] == expiry
    assert _attempt_row(db, second.attempt_id)["execution_ended_at"] is None

    # The same fencing through a claim that finds the lease expired.
    db.execute(
        "UPDATE leases SET expires_at = CURRENT_TIMESTAMP - INTERVAL '30 seconds' "
        "WHERE job_id = %s",
        (gone.id,),
    )
    expiry = store.lease_record(gone.id)["expires_at"]
    store.claim_job(gone.id, runner_id="runner-c", lease_seconds=60)
    assert _attempt_row(db, second.attempt_id)["execution_ended_at"] == expiry


def test_attempt_records_carry_the_workspace_runner_name(db):
    ws_a, project_a, store_a = f.workspace_with_project(db, "alice", 1)
    ws_b, _, _ = f.workspace_with_project(db, "bob", 2)
    new = {"policy": {}, "max_concurrent_jobs": 1}
    mine = RunnerStore(db, ws_a).create("mac-mini", enrollment_hash="h-a", **new)
    theirs = RunnerStore(db, ws_b).create("not-yours", enrollment_hash="h-b", **new)

    job = store_a.create_job(f.job(project_a.id, mutating=False))
    for runner_id in (mine.id, theirs.id, "runner-a"):
        store_a.claim_job(job.id, runner_id=runner_id, lease_seconds=60)
        db.execute(
            "UPDATE leases SET expires_at = CURRENT_TIMESTAMP - INTERVAL '1 second' "
            "WHERE job_id = %s",
            (job.id,),
        )
        expire_leases(db)

    names = [r["runner_name"] for r in store_a.attempt_records_for_job(job.id)]
    # A runner of another workspace, or one that is gone, has no name here.
    assert names == ["mac-mini", None, None]


def test_terminal_transitions_record_the_job_end_once(db, ws):
    ws_id, project, store = ws
    leases = LeaseStore(db, ws_id)

    def finished(job_id: str):
        return store.get_job(job_id).finished_at

    # Cancelled while queued: ended then, and a repeated cancel moves nothing.
    queued = store.create_job(f.job(project.id, key="fin-cancel"))
    assert finished(queued.id) is None
    assert leases.request_cancel(queued.id).state == "cancelled"
    ended = finished(queued.id)
    assert ended is not None
    leases.request_cancel(queued.id)
    assert finished(queued.id) == ended

    # A cancel of leased work only raises the flag: the job has not ended.
    leased = store.create_job(f.job(project.id, key="fin-leased"))
    claim = store.claim_job(leased.id, runner_id="runner-a", lease_seconds=60)
    assert leases.request_cancel(leased.id).state == "leased"
    assert finished(leased.id) is None
    # Its lease then expires: the recovery state `cancelled` is terminal.
    db.execute(
        "UPDATE leases SET expires_at = CURRENT_TIMESTAMP - INTERVAL '1 second' "
        "WHERE job_id = %s",
        (leased.id,),
    )
    assert expire_leases(db) == 1
    assert store.get_job(leased.id).state == "cancelled"
    assert finished(leased.id) is not None

    # A requeue after expiry is not an end.
    retried = store.create_job(f.job(project.id, key="fin-retry", mutating=False))
    store.claim_job(retried.id, runner_id="runner-a", lease_seconds=60)
    db.execute(
        "UPDATE leases SET expires_at = CURRENT_TIMESTAMP - INTERVAL '1 second' "
        "WHERE job_id = %s",
        (retried.id,),
    )
    assert expire_leases(db) == 1
    assert store.get_job(retried.id).state == "queued"
    assert finished(retried.id) is None

    done = store.create_job(f.job(project.id, key="fin-complete"))
    claim = store.claim_job(done.id, runner_id="runner-a", lease_seconds=60)
    store.complete_attempt(claim.attempt_id, state="succeeded")
    assert finished(done.id) == _attempt_row(db, claim.attempt_id)["execution_ended_at"]
