"""The pending-work queue of one project: what waits to start, in start
order, and what each item waits on (core c81652d, #391, spec 296).

Ported from app.py @c81652d `_queue_block` / `_waiting_rows` and scheduler.py
`queue_snapshot`, read from the store instead of process memory:

* **requests** — queued `implement` jobs (the core's parked requests: a P0
  webhook, the console trigger, a sweep pick not yet claimed), in the claim
  query's own order (`priority, created_at` = P0 first, then arrival);
* **board** — the cards the last succeeded sweep would start but did not, in
  its `start_order` (`sweep._waiting`, persisted in `sweep_runs.payload`),
  every one of them and not only the free-slot share. A report from before
  the queue was recorded falls back to its deferred trace rows (core's
  fallback). A card that has a live job since is listed once, as that job;
* **job** — every other queued job, in claim order;
* **held** — PR reviews an unhealthy reviewer runtime holds (D80); they are
  requeued by recovery, not by a claim.

"Waiting on" follows the claim predicate (`LeaseStore.claim_next`): project
paused → a live runner with the repo and runtime → the agent cap for
implement → the branch's running job (C43: change-making jobs on one
branch run one at a time) → a runner online → a free slot. The whole-epic
lock is the sweep's, shown on board rows.
The credential hold (D78) holds sweeps, not jobs, so it marks board rows only.

Read-only, one transaction, every statement filtered by workspace and
project. Only kind, target, priority, epic, job id and fixed texts leave: no
packet, no incident evidence (it can carry runner-reported text), no runner
identity.
"""

from __future__ import annotations

import datetime as dt
from collections.abc import Mapping
from typing import Any

from atc import projectconfig
from atc.flows.suppression import HANDOFF_PENDING
from atc.protocol import FALLBACK_CLAIM
from atc.store import incidents, review_health
from atc.store.leases import REQUIREMENT_EXEMPT_KINDS
from atc.store.records import Project

MAX_ITEMS = 500
CREDENTIAL_HOLD = "credential hold: sweeps wait for a new token, Resume or Sweep now"
PAUSED = "project paused"
_AGENT_KINDS = ("implement", "epic_finalize")
_LIVE = ("queued", "leased", "reconciling")
# `leases.branch_of` in SQL: the branch a job works on.
_BRANCH = (
    "COALESCE(NULLIF(packet->>'branch', ''), "
    "NULLIF(packet #>> ARRAY['pr', 'branch'], ''))"
)


def board_waiting_on(row: Mapping[str, Any]) -> str:
    """What a board row of the sweep's queue waits on, in fixed words."""
    decision, reason = row.get("decision"), str(row.get("reason") or "")
    repo = str(row.get("ref") or "").partition("#")[0]
    if decision == "suppressed":
        if reason == HANDOFF_PENDING:
            return "its needs-human hand-off to land"
        return "a change to the issue or its branch (unchanged since its hand-off)"
    if reason == "coder_app_uncovered":
        return f"Autop Coder installed on {repo}"
    if reason.startswith("epic "):
        return f"epic {row.get('epic') or reason[5:]} (a sibling is being worked)"
    return "a free agent slot at the next sweep"


def _runners(conn: Any, workspace_id: str, window: int) -> list[dict[str, Any]]:
    """Runners a claim can come from: registered, not revoked, not draining."""
    rows = conn.execute(
        "SELECT r.id, r.last_seen_at, r.protocol, c.inventory FROM runners r "
        "LEFT JOIN runner_capabilities c ON c.runner_id = r.id "
        "WHERE r.workspace_id = %s AND r.revoked_at IS NULL "
        "AND r.registered_at IS NOT NULL AND NOT r.drain_requested",
        (workspace_id,),
    ).fetchall()
    now = dt.datetime.now(dt.UTC)
    out = []
    for r in rows:
        inv = dict(r["inventory"] or {})
        seen = r["last_seen_at"]
        out.append(
            {
                "id": str(r["id"]),
                "repo_ids": {int(i) for i in inv.get("repo_ids") or ()},
                "runtimes": {str(x) for x in inv.get("runtimes") or ()},
                "tools": {str(x) for x in inv.get("tools") or ()},
                "online": bool(seen and now - seen < dt.timedelta(seconds=window)),
                "protocol": int(r["protocol"] or 0),
            }
        )
    return out


def _job_waiting_on(
    job: Mapping[str, Any],
    runners: list[dict[str, Any]],
    repos: Mapping[int, str],
    agents: tuple[int, int],
    runner_requires: Mapping[str, tuple[str, ...]],
    branches: Mapping[tuple[int, str], str] | None = None,
) -> str:
    if job["cancel_requested"]:
        return "its cancellation"
    if job["kind"] == "prepare_repo":
        capable = [r for r in runners if r["id"] == job["runner_id"]]
        if not capable:
            return "its runner to be registered and not draining"
    else:
        repo_id, runtime = job["repo_id"], job["runtime"]
        if repo_id is not None and not any(repo_id in r["repo_ids"] for r in runners):
            return f"a runner with {repos.get(repo_id, 'the repository')} ready"
        required = (
            runner_requires.get(repos.get(repo_id, "").casefold(), ())
            if repo_id is not None and job["kind"] not in REQUIREMENT_EXEMPT_KINDS
            else ()
        )
        covering = [r for r in runners if repo_id in r["repo_ids"]]
        online_covering = [r for r in covering if r["online"]]
        if required and online_covering:
            tool_capable = [
                r
                for r in online_covering
                if all(name in r["tools"] for name in required)
            ]
            if not tool_capable:
                best = max(
                    online_covering,
                    key=lambda r: len(set(required) & r["tools"]),
                )
                missing = [name for name in required if name not in best["tools"]]
                return f"a runner with {', '.join(missing)} ready"
        capable = [
            r
            for r in runners
            if (repo_id is None or repo_id in r["repo_ids"])
            and (not required or all(name in r["tools"] for name in required))
            and (runtime is None or runtime in r["runtimes"])
        ]
        if not capable:
            fallbacks = job.get("fallbacks")
            providers = [
                str(entry["provider"])
                for entry in (fallbacks if isinstance(fallbacks, list) else ())
                if isinstance(entry, Mapping) and isinstance(entry.get("provider"), str)
            ]
            via = [
                r
                for r in runners
                if (repo_id is None or repo_id in r["repo_ids"])
                and (not required or all(name in r["tools"] for name in required))
                and any(provider in r["runtimes"] for provider in providers)
            ]
            ready = [r for r in via if r["protocol"] >= FALLBACK_CLAIM]
            if ready:
                capable = ready
            else:
                wait = f"a runner with the {runtime} runtime"
                if providers:
                    wait += f", or {'/'.join(providers)} through its fallback"
                if via:
                    wait += (
                        f" (fallback claims need autop at protocol {FALLBACK_CLAIM})"
                    )
                return wait
    needed = str(job.get("min_protocol") or "")
    if needed.isdigit():
        # `packet.min_protocol` (an issue_mention, D86; an exact-SHA recovery,
        # D78; a post-release analysis, spec 023): an older runner never
        # claims it.
        capable = [r for r in capable if int(r.get("protocol") or 0) >= int(needed)]
        if not capable:
            return f"a runner at protocol {int(needed)} or later (upgrade autop)"
    running, cap = agents
    if job["kind"] == "implement" and running >= cap:
        return f"an agent slot ({running} of {cap} in use)"
    branch = job.get("branch")
    holder = (branches or {}).get((job["repo_id"], branch)) if branch else None
    if job.get("mutating") and holder:
        return f"the {holder} job running on its branch"
    if not any(r["online"] for r in capable):
        return "a capable runner to come online"
    return "a free runner slot"


def _last_sweep(conn: Any, ws: str, pid: str) -> tuple[dict | None, dict | None]:
    """(the latest finished sweep, the latest succeeded one)."""
    rows = conn.execute(
        "SELECT payload, finished_at FROM sweep_runs WHERE workspace_id = %s "
        "AND project_id = %s AND finished_at IS NOT NULL "
        "ORDER BY started_at DESC LIMIT 1",
        (ws, pid),
    ).fetchall()
    ok = conn.execute(
        "SELECT payload, finished_at FROM sweep_runs WHERE workspace_id = %s "
        "AND project_id = %s AND finished_at IS NOT NULL "
        "AND payload->>'state' = 'succeeded' ORDER BY started_at DESC LIMIT 1",
        (ws, pid),
    ).fetchone()
    return (dict(rows[0]) if rows else None), (dict(ok) if ok else None)


def _board_rows(payload: Mapping[str, Any]) -> list[dict[str, Any]]:
    queue = payload.get("queue")
    if not isinstance(queue, list):
        trace = payload.get("trace")
        queue = [
            t
            for t in (trace if isinstance(trace, list) else [])
            if isinstance(t, dict) and t.get("decision") == "deferred"
        ]
    out = []
    for row in queue:
        if not (
            isinstance(row, dict)
            and isinstance(row.get("ref"), str)
            and isinstance(row.get("priority"), str)
        ):
            continue
        epic = row.get("epic")
        out.append({**row, "epic": epic if isinstance(epic, str) else None})
    return out


def _board_note(last: dict | None, ok: dict | None) -> str:
    if ok is None:
        return "no sweep yet" if last is None else "no successful sweep yet"
    notes = str((ok["payload"] or {}).get("notes") or "")
    if "decision trace truncated" in notes:
        return "the last sweep's decision trace was truncated"
    state = str((last["payload"] or {}).get("state") or "") if last else ""
    if last is not None and state != "succeeded":
        return f"the last sweep {state or 'ended'}; showing the one before"
    return ""


def view(conn: Any, project: Project, *, online_window: int) -> dict[str, Any]:
    ws, pid = project.workspace_id, project.id
    config = projectconfig.for_project(project)
    paused = project.status != "active"
    holds = [PAUSED] if paused else []
    held = incidents.held(conn, ws, pid)
    if held:
        holds.append(CREDENTIAL_HOLD)
    repo_rows = conn.execute(
        "SELECT id, full_name FROM github_repos WHERE id = ANY(%s)",
        ([*project.repo_ids, project.control_repo_id],),
    ).fetchall()
    repos = {int(r["id"]): str(r["full_name"]) for r in repo_rows}
    running = conn.execute(
        "SELECT count(*) AS n FROM jobs WHERE workspace_id = %s AND project_id = %s "
        "AND kind = 'implement' AND state = 'leased'",
        (ws, pid),
    ).fetchone()["n"]
    agents = (int(running), config.max_agents)
    runners = _runners(conn, ws, online_window)
    queued = conn.execute(
        "SELECT id, kind, target, priority, repo_id, runtime, cancel_requested, "
        "packet->>'epic' AS epic, packet->>'runner_id' AS runner_id, "
        "packet->>'min_protocol' AS min_protocol, "
        "packet->'route'->'fallbacks' AS fallbacks, mutating, "
        f"{_BRANCH} AS branch FROM jobs "
        "WHERE workspace_id = %s AND project_id = %s AND state = 'queued' "
        "ORDER BY priority, created_at LIMIT %s",
        (ws, pid, MAX_ITEMS),
    ).fetchall()
    live = {
        r["target"]
        for r in conn.execute(
            "SELECT target FROM jobs WHERE workspace_id = %s AND project_id = %s "
            "AND kind = ANY(%s) AND state = ANY(%s)",
            (ws, pid, list(_AGENT_KINDS), list(_LIVE)),
        ).fetchall()
    }
    # Branches held by running change-making work (C43), for the claim's
    # one-job-per-branch wait. Only the holder's kind leaves.
    branches = {
        (r["repo_id"], r["branch"]): str(r["kind"])
        for r in conn.execute(
            f"SELECT repo_id, kind, {_BRANCH} AS branch FROM jobs "
            "WHERE workspace_id = %s AND mutating AND repo_id IS NOT NULL "
            "AND state IN ('leased', 'reconciling')",
            (ws,),
        ).fetchall()
        if r["branch"]
    }
    last, ok = _last_sweep(conn, ws, pid)

    items: list[dict[str, Any]] = []

    def add(source: str, row: Mapping[str, Any], waiting_on: str, job_id=None):
        items.append(
            {
                "source": source,
                "kind": row["kind"],
                "target": row["target"],
                "priority": row["priority"],
                "epic": row.get("epic"),
                "job_id": str(job_id) if job_id else None,
                "waiting_on": waiting_on,
            }
        )

    def job_wait(job: Mapping[str, Any]) -> str:
        if paused:
            return PAUSED
        return _job_waiting_on(
            job, runners, repos, agents, config.runner_requires, branches
        )

    for job in (j for j in queued if j["kind"] == "implement"):
        add("request", job, job_wait(job), job["id"])
    seen = set(live)
    for row in _board_rows(ok["payload"] or {}) if ok else []:
        if row["ref"] in seen:
            continue
        seen.add(row["ref"])
        wait = PAUSED if paused else CREDENTIAL_HOLD if held else board_waiting_on(row)
        add("board", {**row, "kind": "implement", "target": row["ref"]}, wait)
    for job in (j for j in queued if j["kind"] != "implement"):
        add("job", job, job_wait(job), job["id"])
    reviews = {j["target"] for j in queued if j["kind"] == "pr_review"}
    for runtime in _unhealthy_runtimes(conn, ws, pid):
        for target in review_health.state(conn, ws, pid, runtime)["affected"]:
            repo = repos.get(target["repo_id"])
            ref = f"{repo}#{target['number']}"
            if repo is None or ref in reviews:
                continue
            reviews.add(ref)
            wait = PAUSED if paused else f"reviewer runtime {runtime} to recover"
            row = {"kind": "pr_review", "target": ref, "priority": "P1"}
            add("held", row, wait)
    for position, item in enumerate(items[:MAX_ITEMS], 1):
        item["position"] = position
    return {
        "agents": {"running": agents[0], "cap": agents[1]},
        "board": {
            "swept_at": ok["finished_at"].isoformat() if ok else None,
            "note": _board_note(last, ok),
        },
        "holds": holds,
        "items": items[:MAX_ITEMS],
        "truncated": len(items) > MAX_ITEMS,
    }


def _unhealthy_runtimes(conn: Any, ws: str, pid: str) -> list[str]:
    rows = conn.execute(
        "SELECT state_key FROM retry_state WHERE workspace_id = %s AND scope = %s "
        "AND state_key LIKE 'review-runtime:%%' ORDER BY state_key",
        (ws, str(pid)),
    ).fetchall()
    runtimes = []
    for r in rows:
        runtime = review_health.valid_runtime(r["state_key"].partition(":")[2])
        if runtime and review_health.state(conn, ws, pid, runtime)["unhealthy"]:
            runtimes.append(runtime)
    return runtimes
