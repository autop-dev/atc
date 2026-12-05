"""Retention: bounded pruning of what the plane keeps only for a while.

The phase-1 follow-up (DECISIONS.md "Phase 1 foundation — done"): webhook
delivery dedup rows, the audit log and job-event detail are pruned on a
schedule, in bounded batches that never touch live work — together with the
plane's own bookkeeping that grows per event (finished plane actions, sweep
reports). Each call deletes at most `batch` rows per table and returns the
counts; the maintenance loop calls it until a pass deletes nothing.

Windows: job-event detail `ATC_EVENT_RETENTION_DAYS` (90, the design's
detail window); deliveries and finished recovery records 30 days (GitHub's
redelivery window and the recovery scan are far shorter; the rows only have
to outlive them); the audit log 365 days; finished plane actions and sweep
reports 90 / 30 days; Autop Coder branch heads (C32) 90 days, far past any
run that could still resume one; runner load samples 24 hours (control spec
028 US8; the unit is in that SQL). A post-release follow-up's filing row is
kept while its task is pending, and its release row while that filing row
exists (spec 023 US6). Open escalations, jobs, attempts, pending webhook
recoveries and review posts are the record and are not pruned here.
"""

from __future__ import annotations

from atc.db import Database
from atc.store.jobs import prune_event_details

DELIVERY_DAYS = 30
WEBHOOK_RECOVERY_DAYS = 30
AUDIT_DAYS = 365
ACTION_DAYS = 90
SWEEP_DAYS = 30
PUSHED_HEAD_DAYS = 90
LOAD_HOURS = 24
# Load samples arrive every 30 s per runner and source, more than one batch
# an hour once a few runners post: the hourly pass runs up to this many.
LOAD_BATCHES = 100


# A post-release follow-up's filing row is its pending gate (spec 023 US6):
# kept until a release of it is done (one that failed for good keeps it, so
# the sweep plans another); the release rows outlive the filing row,
# so the gate never reads as unreleased again and plans a second release.
_FOLLOWUP_GATE = """NOT (
  a.kind = 'file_epic_human_followup' AND COALESCE(a.result->>'issue', '') ~ '^[0-9]+$'
  AND NOT EXISTS (
    SELECT 1 FROM plane_actions x WHERE x.workspace_id = a.workspace_id
      AND x.project_id = a.project_id AND x.kind = 'human_followup_release'
      AND x.payload->>'identity' = a.payload->>'identity' AND x.state = 'done'))
AND NOT (
  a.kind = 'human_followup_release' AND EXISTS (
    SELECT 1 FROM plane_actions f WHERE f.workspace_id = a.workspace_id
      AND f.project_id = a.project_id AND f.kind = 'file_epic_human_followup'
      AND f.payload->>'identity' = a.payload->>'identity'))"""


def _prune(db: Database, sql: str, days: int, batch: int) -> int:
    with db.transaction() as conn:
        return conn.execute(sql, (days, batch)).rowcount


def _prune_until(db: Database, sql: str, hours: int, batch: int) -> int:
    """`_prune` in bounded batches, each its own transaction, until one
    deletes less than a batch or `LOAD_BATCHES` ran."""
    total = 0
    for _ in range(LOAD_BATCHES):
        deleted = _prune(db, sql, hours, batch)
        total += deleted
        if deleted < batch:
            break
    return total


def prune(db: Database, *, event_days: int, batch: int = 500) -> dict[str, int]:
    return {
        "job_event_detail": prune_event_details(db, event_days, batch),
        "webhook_deliveries": _prune(
            db,
            "DELETE FROM webhook_deliveries WHERE ctid IN (SELECT ctid FROM "
            "webhook_deliveries WHERE received_at < CURRENT_TIMESTAMP - "
            "(%s * INTERVAL '1 day') LIMIT %s)",
            DELIVERY_DAYS,
            batch,
        ),
        "webhook_redeliveries": _prune(
            db,
            "DELETE FROM webhook_redeliveries WHERE ctid IN (SELECT ctid FROM "
            "webhook_redeliveries WHERE status <> 'pending' AND updated_at < "
            "CURRENT_TIMESTAMP - (%s * INTERVAL '1 day') "
            "ORDER BY updated_at LIMIT %s)",
            WEBHOOK_RECOVERY_DAYS,
            batch,
        ),
        "audit_log": _prune(
            db,
            "DELETE FROM audit_log WHERE id IN (SELECT id FROM audit_log WHERE "
            "occurred_at < CURRENT_TIMESTAMP - (%s * INTERVAL '1 day') "
            "ORDER BY id LIMIT %s)",
            AUDIT_DAYS,
            batch,
        ),
        "plane_actions": _prune(
            db,
            "DELETE FROM plane_actions WHERE id IN (SELECT a.id FROM plane_actions a "
            "WHERE a.state IN ('done', 'skipped', 'failed') AND a.updated_at < "
            f"CURRENT_TIMESTAMP - (%s * INTERVAL '1 day') AND {_FOLLOWUP_GATE} "
            "ORDER BY a.id LIMIT %s)",
            ACTION_DAYS,
            batch,
        ),
        "sweep_runs": _prune(
            db,
            "DELETE FROM sweep_runs WHERE id IN (SELECT id FROM sweep_runs WHERE "
            "started_at < CURRENT_TIMESTAMP - (%s * INTERVAL '1 day') LIMIT %s)",
            SWEEP_DAYS,
            batch,
        ),
        "pushed_branch_heads": _prune(
            db,
            "DELETE FROM pushed_branch_heads WHERE ctid IN (SELECT ctid FROM "
            "pushed_branch_heads WHERE pushed_at < CURRENT_TIMESTAMP - "
            "(%s * INTERVAL '1 day') LIMIT %s)",
            PUSHED_HEAD_DAYS,
            batch,
        ),
        "runner_load_samples": _prune_until(
            db,
            "DELETE FROM runner_load_samples WHERE id IN (SELECT id FROM "
            "runner_load_samples WHERE sampled_at < CURRENT_TIMESTAMP - "
            "(%s * INTERVAL '1 hour') ORDER BY id LIMIT %s)",
            LOAD_HOURS,
            batch,
        ),
    }
