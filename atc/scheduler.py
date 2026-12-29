"""The plane's timers: board sweeps, reconciliation, retros, retention.

Ported from scheduler.py @48839d0 `_timer_loop` (1504), `due_projects`
(1379), `sweep` (971) and `retro_due` (1409), sized for one e2-micro: one
15 s tick in the app lifespan runs, in order,

1. `reconcile.resolve` — jobs left `reconciling` by an expired lease (D4);
2. at most one due project sweep — the project whose sweep is most overdue
   (the core started only the oldest due project per tick), after
   re-verifying the tenant still owns its organisation (D23: loss pauses the
   project and it is not swept; an open `credential-invalid` incident holds
   it too, core 5885ecf, `atc.store.incidents.HOLD_CLAUSE`);
3. retrospectives due (`scheduler.retro_hour`, once per project per day);
4. retention, once an hour, in bounded batches;
5. runner control timeouts (`atc.store.runner_control.expire_all`, spec 028
   US4): a stuck upgrade or restart request fails with its reason;
6. the runner release check (`atc.runner_releases`), on the first tick and
   then once an hour, last so a slow package index delays nothing else.

Due times and a per-project run lease live in `project_runtime_state`
(`state_key = 'sweep'`), so two plane processes never sweep one project at
once and a crashed sweep is retried after its lease. Every step is guarded:
a failure is logged by type and the tick moves on.
Solo omits steps 2, 3 and 6, including the coverage refresh inside step 2.
"""

from __future__ import annotations

import datetime as dt
import logging
import os
from pathlib import Path
from typing import Any

from atc.db import Rejected, StateStoreError
from atc.flows import comment_recovery, coverage_sync, followups, prepare, reconcile
from atc.flows import sweep as sweeps
from atc.github.client import GitHubError
from atc.services import Services
from atc.store import WorkspaceStore, coverage, incidents, retention, runner_control
from atc.tenancy import refresh_linked_org

log = logging.getLogger("atc.scheduler")

TICK_SECONDS = 15
SWEEP_LEASE_SECONDS = 600
RETENTION_EVERY_SECONDS = 3600
RELEASE_POLL_SECONDS = 3600
# One INFO line with the process's resident size: the 2026-10-20 OOM kills
# (control C76) had no memory trace at all in the plane's own log.
MEMORY_LOG_EVERY_SECONDS = 600
_ANNOUNCED: dict[str, int] = {}


def _announce(project_id: str, slug: str, config_version: int) -> None:
    if _ANNOUNCED.get(project_id) == config_version:
        return
    log.info(
        "automatic sweeps off for project %s (%s): scheduler.poll_minutes is 0; "
        "Sweep now still runs one sweep",
        project_id,
        slug,
    )
    _ANNOUNCED[project_id] = config_version


def _candidates(svc: Services) -> list[dict[str, Any]]:
    """Active projects with a poll cadence, most overdue first. A project
    under a credential hold is left out without taking its lease, so its due
    time is not consumed (the core's `due_projects` skipped a paused project
    without stamping it) and it sweeps at the first tick after the hold
    lifts. Webhook-driven work keeps flowing meanwhile, as in the core: it
    is what usually proves the credential healthy again."""
    from atc import projectconfig

    with svc.database().transaction() as conn:
        rows = conn.execute(
            """
            SELECT p.workspace_id, p.id, p.slug, p.config, p.config_version,
                   p.account_id, a.login AS org_login, s.payload AS state
            FROM projects p
            JOIN github_accounts a ON a.id = p.account_id
            LEFT JOIN project_runtime_state s ON s.workspace_id = p.workspace_id
             AND s.project_id = p.id AND s.state_key = 'sweep'
            WHERE p.status = 'active' AND """
            + incidents.HOLD_CLAUSE
        ).fetchall()
    out = []
    manual = set()
    for row in rows:
        cfg, _ = projectconfig.parse(row["config"] or {})
        pid = str(row["id"])
        state = dict(row["state"] or {})
        pending = bool(state.get("requested"))
        if cfg.poll_minutes <= 0:
            manual.add(pid)
        if cfg.poll_minutes <= 0 and not pending:
            _announce(pid, str(row["slug"]), int(row["config_version"]))
            continue
        out.append(
            {
                **dict(row),
                "poll": cfg.poll_minutes,
                "next_at": state.get("next_at") or "",
            }
        )
    for pid in _ANNOUNCED.keys() - manual:
        del _ANNOUNCED[pid]
    return sorted(out, key=lambda r: r["next_at"])


def _acquire(svc: Services, workspace_id: str, project_id: str, poll: int) -> bool:
    """Take the project's sweep lease iff it is due and not being swept;
    set the next due time in the same statement."""
    with svc.database().transaction() as conn:
        row = conn.execute(
            """
            INSERT INTO project_runtime_state (workspace_id, project_id, state_key, payload)
            VALUES (%s, %s, 'sweep', jsonb_build_object(
                'lease_until', CURRENT_TIMESTAMP + (%s * INTERVAL '1 second'),
                'next_at', CURRENT_TIMESTAMP + (%s * INTERVAL '1 minute')))
            ON CONFLICT (project_id, state_key) DO UPDATE
            SET payload = (project_runtime_state.payload - 'requested')
                || jsonb_build_object(
                    'lease_until', CURRENT_TIMESTAMP + (%s * INTERVAL '1 second'),
                    'next_at', CURRENT_TIMESTAMP + (%s * INTERVAL '1 minute')),
                updated_at = CURRENT_TIMESTAMP
            WHERE COALESCE((project_runtime_state.payload->>'next_at')::timestamptz,
                           '-infinity') <= CURRENT_TIMESTAMP
              AND COALESCE((project_runtime_state.payload->>'lease_until')::timestamptz,
                           '-infinity') <= CURRENT_TIMESTAMP
              AND (%s > 0 OR project_runtime_state.payload
                   @> '{"requested": true}'::jsonb)
            RETURNING project_id
            """,
            (
                workspace_id,
                project_id,
                SWEEP_LEASE_SECONDS,
                poll,
                SWEEP_LEASE_SECONDS,
                poll,
                poll,
            ),
        ).fetchone()
    return row is not None


def _release(svc: Services, workspace_id: str, project_id: str) -> None:
    with svc.database().transaction() as conn:
        conn.execute(
            "UPDATE project_runtime_state SET payload = payload - 'lease_until' "
            "WHERE workspace_id = %s AND project_id = %s AND state_key = 'sweep'",
            (workspace_id, project_id),
        )


def request_sweep(svc: Services, workspace_id: str, project_id: str) -> None:
    """The console's "sweep now": due at the next tick. It is the operator
    explicitly asking for the scheduler, so it also lifts the project's
    credential hold (the core's Start → `resume_credential_pauses`, 5885ecf);
    otherwise the request would silently do nothing."""
    with svc.database().transaction() as conn:
        incidents.clear_project(conn, workspace_id, project_id)
        conn.execute(
            """
            INSERT INTO project_runtime_state (workspace_id, project_id, state_key, payload)
            VALUES (%s, %s, 'sweep', jsonb_build_object(
                'next_at', CURRENT_TIMESTAMP, 'requested', true))
            ON CONFLICT (project_id, state_key) DO UPDATE
            SET payload = project_runtime_state.payload
                || jsonb_build_object('next_at', CURRENT_TIMESTAMP, 'requested', true)
            """,
            (workspace_id, project_id),
        )


def _owner_login(svc: Services, workspace_id: str) -> str | None:
    with svc.database().transaction() as conn:
        row = conn.execute(
            "SELECT t.login FROM workspaces w JOIN tenants t ON t.id = w.tenant_id "
            "WHERE w.id = %s",
            (workspace_id,),
        ).fetchone()
    return row["login"] if row else None


def sweep_due(svc: Services) -> dict[str, Any] | None:
    for row in _candidates(svc):
        ws, pid = str(row["workspace_id"]), str(row["id"])
        if not _acquire(svc, ws, pid, row["poll"]):
            continue
        try:
            store = WorkspaceStore(svc.database(), ws)
            login = _owner_login(svc, ws)
            try:
                role = refresh_linked_org(
                    svc, store, int(row["account_id"]), login or ""
                )
            except Rejected:
                store.set_org_role(int(row["account_id"]), "none")
                role = "none"
            if role != "admin":
                return {"project": pid, "state": "paused", "notes": "ownership lost"}
            # Coverage can be lost without a delivery reaching the plane:
            # re-read it from GitHub after ownership, before anything runs
            # (spec 032 US2), then re-apply the rule to the workspace's other
            # organisations. A resumed project's repos are prepared, as a
            # delivery's resume does.
            try:
                changes = coverage_sync.refresh_account(svc, int(row["account_id"]))
            except coverage_sync.Unverified as exc:
                log.warning("sweep of project %s held: %s", pid, exc)
                return {
                    "project": pid,
                    "state": "skipped",
                    "notes": "control repository coverage not verified",
                }
            changes += store.reconcile_control_coverage()
            prepare.plan_resumed(svc, changes)
            project = store.project(pid)
            if (project.status, project.paused_reason) == (
                "paused",
                coverage.CONTROL_UNCOVERED,
            ):
                return {
                    "project": pid,
                    "state": "paused",
                    "notes": "control repository not covered",
                }
            return {"project": pid, **sweeps.run(svc, project)}
        finally:
            _release(svc, ws, pid)
    return None


def retros_due(svc: Services, now: dt.datetime) -> int:
    from atc import projectconfig

    started = 0
    with svc.database().transaction() as conn:
        # A held project gets no retro either (the core's `retro_due`
        # checked `is_paused`, which included the credential hold).
        rows = conn.execute(
            "SELECT p.workspace_id, p.id, p.config FROM projects p "
            "JOIN github_accounts a ON a.id = p.account_id "
            "WHERE p.status = 'active' AND " + incidents.HOLD_CLAUSE
        ).fetchall()
    for row in rows:
        cfg, _ = projectconfig.parse(row["config"] or {})
        hour = cfg.scheduler.get("retro_hour")
        if hour is None or now.hour < int(hour):
            continue
        key = f"retro:{row['id']}:{now.date().isoformat()}"
        with svc.database().transaction() as conn:
            seen = conn.execute(
                "SELECT 1 FROM jobs WHERE workspace_id = %s AND idempotency_key = %s",
                (row["workspace_id"], key),
            ).fetchone()
        if seen:
            continue
        if followups.enqueue(
            svc, str(row["workspace_id"]), str(row["id"]), {"kind": "retro"}
        ):
            started += 1
    return started


def resident_bytes() -> int | None:
    """The process's resident set from `/proc/self/statm` (Linux; the image),
    None elsewhere. `ru_maxrss` would give the peak, which never comes down."""
    try:
        fields = Path("/proc/self/statm").read_text().split()
        return int(fields[1]) * os.sysconf("SC_PAGE_SIZE")
    except (OSError, ValueError, IndexError):
        return None


class Timers:
    """The state of the timer loop between ticks (retention and release
    check cadence)."""

    def __init__(self) -> None:
        self.last_retention: dt.datetime | None = None
        self.last_release_poll: dt.datetime | None = None
        self.last_memory: dt.datetime | None = None

    def tick(self, svc: Services, now: dt.datetime | None = None) -> dict[str, Any]:
        now = now or dt.datetime.now(dt.UTC)
        solo = svc.settings.profile == "solo"
        out: dict[str, Any] = {}
        for name, step in (
            ("reconciled", lambda: reconcile.resolve(svc)),
            ("comment_requests", lambda: comment_recovery.recover_due(svc)),
            ("sweep", lambda: sweep_due(svc)),
            ("retros", lambda: retros_due(svc, now)),
            ("retention", lambda: self._retention(svc, now)),
            ("control", lambda: runner_control.expire_all(svc.database(), now)),
            ("runner_release", lambda: self._release_poll(svc, now)),
            ("memory", lambda: self._memory(now)),
        ):
            if solo and name in {"sweep", "retros", "runner_release"}:
                continue
            try:
                out[name] = step()
            except (StateStoreError, GitHubError, Rejected) as exc:
                log.warning("scheduler %s skipped: %s", name, type(exc).__name__)
            except Exception as exc:  # noqa: BLE001 — one step must not stop the rest
                log.warning("scheduler %s crashed: %s", name, type(exc).__name__)
        return out

    def _memory(self, now: dt.datetime) -> int | None:
        if self.last_memory and (now - self.last_memory).total_seconds() < (
            MEMORY_LOG_EVERY_SECONDS
        ):
            return None
        self.last_memory = now
        rss = resident_bytes()
        if rss is not None:
            log.info("memory: rss %d MB", rss // (1024 * 1024))
        return rss

    def _retention(self, svc: Services, now: dt.datetime) -> dict[str, int] | None:
        if self.last_retention and (now - self.last_retention).total_seconds() < (
            RETENTION_EVERY_SECONDS
        ):
            return None
        self.last_retention = now
        return retention.prune(
            svc.database(), event_days=svc.settings.event_retention_days
        )

    def _release_poll(self, svc: Services, now: dt.datetime) -> str | None:
        """A failed check is not retried before the hour is up either."""
        if (
            self.last_release_poll
            and (now - self.last_release_poll).total_seconds() < RELEASE_POLL_SECONDS
        ):
            return None
        self.last_release_poll = now
        return svc.releases.poll(svc)
