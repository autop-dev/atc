"""Building a `retro` job: bounded evidence from the plane's own job history.

Ported from retro.py @48839d0 (`compile_packet`, `_incident`, the 30-incident
/ 24 KB bounds) and dispatcher.py `retro` (13019) up to the analyst run. The
core read local state files (history.jsonl, attempts.json, runs/); the plane
reads the project's terminal jobs and their last attempt's outcome from
PostgreSQL — workspace-scoped, one project at a time. Transcripts never leave
the runner, so `transcript` is always empty. The window starts at the last
successful retro of this project (else 24 h ago) and ends now.

Deferred (D38): reviewer corrections (they need phase 4's reviewer-feedback
tracking); deduplication and filing of the proposals, pending the operator's
decision on where proposals may be filed. Until then the allowed target is the
project's own control repository only — evidence never leaves the tenant's
organisation — and the proposals stay in the job outcome.
"""

from __future__ import annotations

import datetime as dt
import json
import uuid
from typing import Any

from atc import projectconfig, routing
from atc.db import Rejected
from atc.flows.outcomes_pr import PRE_REVIEW_RETRY_NOTE
from atc.protocol import CODEX_RETRO
from atc.services import Services
from atc.store.records import JobRecord, Project

MAX_INCIDENTS = 30
MAX_PACKET_BYTES = 24_000
_INCIDENT_STATES = ("failed", "exhausted", "reconciling")


def _reason(outcome: dict[str, Any]) -> str:
    run = outcome.get("run") if isinstance(outcome.get("run"), dict) else {}
    return str(run.get("headline") or outcome.get("note") or outcome.get("error") or "")


def compile_evidence(svc: Services, project: Project, *, now: dt.datetime) -> dict:
    ws = project.workspace_id
    with svc.database().transaction() as conn:
        last = conn.execute(
            "SELECT max(updated_at) AS at FROM jobs WHERE workspace_id = %s "
            "AND project_id = %s AND kind = 'retro' AND state = 'succeeded'",
            (ws, project.id),
        ).fetchone()["at"]
        start = last or (now - dt.timedelta(days=1))
        rows = conn.execute(
            """
            SELECT j.idempotency_key, j.kind, j.state, j.note, j.updated_at,
                   r.full_name,
                   (SELECT count(*) FROM attempts a WHERE a.workspace_id = j.workspace_id
                      AND a.job_id = j.id) AS attempts,
                   (SELECT a.outcome FROM attempts a WHERE a.workspace_id = j.workspace_id
                      AND a.job_id = j.id ORDER BY a.ordinal DESC LIMIT 1) AS outcome
            FROM jobs j LEFT JOIN github_repos r ON r.id = j.repo_id
            WHERE j.workspace_id = %s AND j.project_id = %s AND j.kind <> 'retro'
              AND j.state = ANY(%s) AND j.updated_at > %s AND j.updated_at <= %s
            ORDER BY j.updated_at
            """,
            (ws, project.id, list(_INCIDENT_STATES), start, now),
        ).fetchall()
    packet: dict[str, Any] = {
        "window_start": start.isoformat(timespec="seconds"),
        "incidents": [],
        "truncated": False,
    }
    for row in rows:
        state = str(row["state"])
        if row["kind"] == "pre_review" and row["note"] == PRE_REVIEW_RETRY_NOTE:
            # 23baf41: the core's `retrying` state (a clean incomplete repair
            # left for its remaining attempt) is `failed` + this note here;
            # it stays an incident, named as the core names it.
            state = "retrying"
        incident = {
            "key": str(row["idempotency_key"])[:500],
            "repo": str(row["full_name"] or "")[:500],
            "kind": str(row["kind"])[:100],
            "state": state[:100],
            "reason": (_reason(dict(row["outcome"] or {})) or str(row["note"] or ""))[
                :500
            ],
            "attempts": int(row["attempts"] or 0),
            "transcript": "",
            "updated_at": row["updated_at"].isoformat(timespec="seconds"),
        }
        candidate = {**packet, "incidents": [*packet["incidents"], incident]}
        if (
            len(packet["incidents"]) >= MAX_INCIDENTS
            or len(json.dumps(candidate).encode()) > MAX_PACKET_BYTES
        ):
            packet["truncated"] = True
            break
        packet["incidents"].append(incident)
    return packet


def build_retro_job(
    svc: Services, project: Project, *, priority: str = "P3"
) -> JobRecord:
    if project.status != "active":
        raise Rejected("the project is paused")
    now = dt.datetime.now(dt.UTC)
    evidence = compile_evidence(svc, project, now=now)
    with svc.database().transaction() as conn:
        control = conn.execute(
            "SELECT full_name FROM github_repos WHERE id = %s",
            (project.control_repo_id,),
        ).fetchone()["full_name"]
    route = routing.flow_route(projectconfig.for_project(project), "retro")
    return JobRecord(
        id=str(uuid.uuid4()),
        idempotency_key=f"retro:{project.id}:{now.date().isoformat()}",
        project_id=project.id,
        kind="retro",
        target=f"retro:{project.slug}",
        priority=priority,
        state="queued",
        packet={
            "evidence": evidence,
            "allowed_repos": [control],
            "route": route,
            **(
                {"min_protocol": CODEX_RETRO}
                if route["full"]["provider"] == "codex"
                else {}
            ),
        },
        repo_id=None,  # no clone and no token: any runner of the workspace
        runtime=route["full"]["provider"],
        mutating=False,
    )
