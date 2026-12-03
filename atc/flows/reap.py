"""`reap_worktrees`: the plane half of the worktree reaper (spec 306, adapted
to Autop; D94 item 4 — "most important: remove stalled, unused worktrees").

The core's reaper ran in the receiver, next to the checkouts, and was dead in
practice (squash-merge deleted the only origin ref of every merged branch, and
it ran only on an issue-closed webhook). Here the checkouts live on runners
and only runners read git, while only the plane reads GitHub, so the reap is
a runner-bound job the plane plans:

* **Plan** (`plan`, from every board sweep, best-effort). For each runner
  of the workspace that is registered, live, not draining, at protocol ≥
  `protocol.REAP`, and has a project repo in its inventory: at most one
  job per (runner, repo) per `CADENCE_HOURS`. The cadence needs no new
  state — the evidence is the job row itself (`idempotency_key` per pair;
  a live job, or a terminal one updated within the window, means "not
  due"). The packet carries what only GitHub knows, read once per repo
  with the ATC token: each branch's newest PR (number, open/merged/closed,
  head SHA; an open one wins) and the project's closed board issues. The
  runner never asks GitHub for PR state and the plane never touches git.
* **Claim.** `packet.runner_id` binds the job to its runner and
  `packet.min_protocol` keeps it from older ones (`LeaseStore.claim_next`,
  D91); the claim query also never leases a reap and another job of the
  same repo to one runner at once. `at_claim` adds `busy_branches` — every
  branch a live or queued job of the repo, or a pending exact-SHA
  credential recovery (D78: it needs its kept checkout), still needs —
  read at claim, not at build, because the job may have waited.
* **Settle** (`settle`). The runner's bounded report is kept on the job as
  `packet.worktree_reap` (counts, kept reasons, bounded lists; plane-only
  packet field like `review_coverage`, no schema change), the note is the
  plane-authored count line, and one audit row records the counts, all in
  the terminal transaction.

Nothing here writes to GitHub. The only GitHub write of the whole flow is
the runner's `attempt-preserve/…` push, made with the job's own Coder token
minted under the current lease epoch (D-A); a remote feature branch is never
deleted (D42). The job is `mutating=False`: a repeated preservation push of
the same content-addressed ref is a no-op, so an expired lease requeues.
"""

from __future__ import annotations

import datetime as dt
import logging
import re
import uuid
from collections.abc import Mapping
from typing import Any

from psycopg.types.json import Jsonb

from atc import protocol
from atc.db import NotFound
from atc.flows import authoring
from atc.github.client import GitHubError
from atc.services import Services
from atc.store.leases import LeaseStore
from atc.store.records import JobRecord, Project
from atc.store.runners import Runner, RunnerStore

log = logging.getLogger("atc.reap")

KIND = "reap_worktrees"
MIN_PROTOCOL = protocol.REAP
# At most one reap per (runner, repo) in this window; a sweep runs every few
# minutes, so the pass happens a few times a day at most.
CADENCE_HOURS = 6
# The newest PRs of a repo the packet describes (100 per page). A branch
# beyond them is "no known PR": the runner then removes it only as stalled
# and published, never as merged — the conservative side.
PR_PAGES = 3
MAX_CLOSED_ISSUES = 500
MAX_BUSY_BRANCHES = 500
# Bounds on the stored report (the runner bounds it too; the plane never
# trusts that).
MAX_LISTED = 100
_LIVE = ("queued", "leased", "reconciling")
_SHA = re.compile(r"^[0-9a-f]{40}$")
_COUNTS = ("scanned", "removed", "preserved", "kept", "pruned")
_ENTRY_KEYS = ("worktree", "branch", "reason", "pr", "idle_days", "preserved_as")


def idempotency_key(runner_id: str, repo_id: int) -> str:
    return f"{KIND}:{runner_id}:{int(repo_id)}"


def build_job(
    project: Project, runner_id: str, repo_id: int, full_name: str, data: dict
) -> JobRecord:
    """P2: after queued work of the day, so a reap never delays it (the claim
    exclusion would otherwise make that work wait for the whole pass)."""
    return JobRecord(
        id=str(uuid.uuid4()),
        idempotency_key=idempotency_key(runner_id, repo_id),
        project_id=project.id,
        kind=KIND,
        target=full_name,
        priority="P2",
        state="queued",
        packet={"runner_id": runner_id, "min_protocol": MIN_PROTOCOL, "reap": data},
        repo_id=int(repo_id),
        runtime=None,
        mutating=False,
        max_attempts=2,
    )


# ── plan ─────────────────────────────────────────────────────────────────────


def _servable(runner: Runner) -> bool:
    return not (
        runner.revoked_at is not None
        or runner.registered_at is None
        or runner.drain_requested
        or (runner.protocol or 0) < MIN_PROTOCOL
    )


def _due(conn: Any, workspace_id: str, key: str, now: dt.datetime) -> bool:
    row = conn.execute(
        "SELECT state, updated_at FROM jobs WHERE workspace_id = %s "
        "AND idempotency_key = %s",
        (workspace_id, key),
    ).fetchone()
    if row is None:
        return True
    if row["state"] in _LIVE:
        return False
    return row["updated_at"] <= now - dt.timedelta(hours=CADENCE_HOURS)


def _wanted(
    svc: Services, project: Project, now: dt.datetime
) -> dict[int, tuple[str, list[Runner]]]:
    """repo id → (full name, due runners): the read phase, one transaction."""
    ws = project.workspace_id
    db = svc.database()
    repo_ids = {int(i) for i in (*project.repo_ids, project.control_repo_id)}
    out: dict[int, tuple[str, list[Runner]]] = {}
    with db.transaction() as conn:
        runners = RunnerStore(db, ws).runners_in(conn)
        names = {
            int(r["id"]): str(r["full_name"])
            for r in conn.execute(
                "SELECT id, full_name FROM github_repos WHERE id = ANY(%s)",
                (sorted(repo_ids),),
            ).fetchall()
        }
        for runner in runners:
            if not _servable(runner):
                continue
            have = {int(i) for i in runner.capabilities.get("repo_ids") or ()}
            for repo_id in sorted(repo_ids & have):
                if repo_id in names and _due(
                    conn, ws, idempotency_key(runner.id, repo_id), now
                ):
                    out.setdefault(repo_id, (names[repo_id], []))[1].append(runner)
    return out


def branch_prs(gh: Any, token: str, repo: str) -> dict[str, dict[str, Any]]:
    """Branch → its newest PR from this repo (forks excluded: their head
    branches are not in this clone): any open PR wins, else the most
    recently updated merged or closed one. Raises `GitHubError`."""
    out: dict[str, dict[str, Any]] = {}
    for page in range(1, PR_PAGES + 1):
        body = gh.request(
            "GET",
            f"/repos/{repo}/pulls",
            what="GET /repos/{repo}/pulls",
            bearer=token,
            params={
                "state": "all",
                "sort": "updated",
                "direction": "desc",
                "per_page": 100,
                "page": page,
            },
        ).json()
        if not isinstance(body, list):
            raise GitHubError(200, "GET /repos/{repo}/pulls (not a list)")
        for pull in body:
            head = pull.get("head") or {}
            ref = str(head.get("ref") or "")
            if not ref or ((head.get("repo") or {}).get("full_name") or "") != repo:
                continue
            state = (
                "open"
                if pull.get("state") == "open"
                else ("merged" if pull.get("merged_at") else "closed")
            )
            sha = str(head.get("sha") or "").lower()
            entry = {
                "number": int(pull.get("number") or 0),
                "state": state,
                "head_sha": sha if _SHA.match(sha) else "",
            }
            if entry["number"] <= 0:
                continue
            if ref not in out or (state == "open" and out[ref]["state"] != "open"):
                out[ref] = entry
        if len(body) < 100:
            break
    return out


def closed_issues(cards: list[Mapping[str, Any]], repo: str) -> list[int]:
    """Closed board issues of this repo: a `feat/issue-N` branch with no PR
    whose issue is closed is finished work, like a merged PR."""
    numbers = {
        int(c["number"])
        for c in cards
        if c.get("repo") == repo
        and str(c.get("state") or "").upper() == "CLOSED"
        and isinstance(c.get("number"), int)
    }
    return sorted(numbers)[-MAX_CLOSED_ISSUES:]


def plan(
    svc: Services,
    project: Project,
    token: str,
    cards: list[Mapping[str, Any]],
    *,
    now: dt.datetime | None = None,
) -> list[str]:
    """Queue the due reaps of this project's repos; returns `repo@runner`
    for each job created. A failed GitHub read skips that repo this sweep
    (the next sweep retries: nothing was recorded)."""
    now = now or dt.datetime.now(dt.UTC)
    ws = project.workspace_id
    store = LeaseStore(svc.database(), ws)
    queued: list[str] = []
    for repo_id, (repo, runners) in sorted(_wanted(svc, project, now).items()):
        try:
            prs = branch_prs(svc.github, token, repo)
        except GitHubError as exc:
            log.warning("reap: PR list failed for %s: %s", repo, exc)
            continue
        data = {"prs": prs, "closed_issues": closed_issues(cards, repo)}
        for runner in runners:
            job = build_job(project, runner.id, repo_id, repo, data)
            try:
                with svc.database().transaction() as conn:
                    got = store.create_job_in(conn, job, replace_terminal=True)
                    if got.id != job.id:
                        continue  # a concurrent sweep queued it first
                    _audit(
                        conn,
                        ws,
                        "worktree_reap_queued",
                        {
                            "project_id": str(project.id),
                            "runner_id": runner.id,
                            "repo": repo,
                            "job_id": job.id,
                        },
                    )
            except NotFound as exc:
                log.warning("reap: skipped %s on %s: %s", repo, runner.id, exc)
                continue
            queued.append(f"{repo}@{runner.name}")
    return queued


# ── claim ────────────────────────────────────────────────────────────────────


def _issue_number(target: str) -> int:
    tail = str(target).rpartition("#")[2]
    return int(tail) if tail.isdigit() else 0


def busy_branches(
    conn: Any, workspace_id: str, job_id: str, repo_id: int, repo: str, prs: Mapping
) -> list[str]:
    """Branches the reap must not touch, read now: those of every other live
    or queued job of the repo (its packet's branch, its PR's head branch, or
    `feat/issue-N` for an issue job) and of every pending exact-SHA
    credential recovery of the repo (tombstones included: a human may still
    need the kept checkout)."""
    by_number = {
        int(v["number"]): str(ref)
        for ref, v in prs.items()
        if isinstance(v, Mapping) and str(v.get("number") or "").isdigit()
    }
    out: set[str] = set()
    for row in conn.execute(
        "SELECT kind, target, packet FROM jobs WHERE workspace_id = %s "
        "AND repo_id = %s AND state = ANY(%s) AND id <> %s",
        (workspace_id, int(repo_id), list(_LIVE), job_id),
    ).fetchall():
        packet = row["packet"] or {}
        pr = packet.get("pr")
        recover = packet.get("recover")
        for branch in (
            packet.get("branch"),
            pr.get("branch") if isinstance(pr, Mapping) else None,
            recover.get("branch") if isinstance(recover, Mapping) else None,
        ):
            if isinstance(branch, str) and branch:
                out.add(branch)
        number = _issue_number(row["target"])
        if row["kind"] in ("implement", "issue_mention") and number:
            out.add(f"feat/issue-{number}")
        elif number in by_number:
            out.add(by_number[number])
    prefix = f"impl:{repo}#"
    for row in conn.execute(
        "SELECT state_key, evidence FROM retry_state WHERE workspace_id = %s "
        "AND state_key LIKE 'impl:%%:credential-recovery'",
        (workspace_id,),
    ).fetchall():
        if str(row["state_key"]).startswith(prefix):
            branch = (row["evidence"] or {}).get("branch")
            number = _issue_number(str(row["state_key"]).split(":")[1])
            out.add(str(branch) if branch else f"feat/issue-{number}")
    # Spec 042: a live conversation's `authoring/<sid>` of the control repo,
    # every one of them past the bound too: a dropped one would be reaped.
    chats = set(authoring.busy_branches(conn, workspace_id, int(repo_id)))
    return sorted(out - chats)[:MAX_BUSY_BRANCHES] + sorted(chats)


def at_claim(
    conn: Any, workspace_id: str, job: JobRecord, repo: str, packet: dict
) -> dict:
    """The claimed packet with `reap.busy_branches` filled in."""
    data = dict(packet.get("reap") or {})
    prs = data.get("prs") if isinstance(data.get("prs"), Mapping) else {}
    data["busy_branches"] = busy_branches(
        conn, workspace_id, job.id, int(job.repo_id or 0), repo, prs
    )
    return {**packet, "reap": data}


# ── settle ───────────────────────────────────────────────────────────────────


def _count(value: Any) -> int:
    try:
        return max(0, min(1_000_000, int(value)))
    except (TypeError, ValueError):
        return 0


def _entries(value: Any) -> list[dict[str, Any]]:
    out = []
    for item in value if isinstance(value, list) else []:
        if isinstance(item, Mapping):
            out.append(
                {k: str(item[k])[:200] for k in _ENTRY_KEYS if item.get(k) is not None}
            )
        if len(out) >= MAX_LISTED:
            break
    return out


def bounded(report: Any) -> dict[str, Any] | None:
    """The runner's report, revalidated: integer counts, short string
    fields from a fixed key set, bounded lists."""
    if not isinstance(report, Mapping):
        return None
    counts = report.get("counts") if isinstance(report.get("counts"), Mapping) else {}
    reasons = report.get("kept_reasons")
    return {
        "counts": {k: _count(counts.get(k)) for k in _COUNTS},
        "kept_reasons": {
            str(r)[:80]: _count(n)
            for r, n in list((reasons if isinstance(reasons, Mapping) else {}).items())[
                :40
            ]
        },
        "removed": _entries(report.get("removed")),
        "preserved": _entries(report.get("preserved")),
        "kept": _entries(report.get("kept")),
        "truncated": bool(report.get("truncated")),
        "aborted": bool(report.get("aborted")),
    }


def note_for(report: Mapping[str, Any]) -> str:
    c = report["counts"]
    return (
        f"removed {c['removed']}, preserved {c['preserved']}, kept {c['kept']}, "
        f"pruned {c['pruned']} of {c['scanned']} worktrees"
    )


def settle(
    conn: Any, job: Any, outcome: str, detail: Mapping[str, Any]
) -> tuple[str, str]:
    state = "succeeded" if outcome == "succeeded" else "failed"
    report = bounded(detail.get("reap"))
    if report is None:
        error = str(detail.get("error") or detail.get("note") or "no report")
        return state, error[:120]
    conn.execute(
        "UPDATE jobs SET packet = jsonb_set(packet, '{worktree_reap}', %s) "
        "WHERE workspace_id = %s AND id = %s",
        (Jsonb(report), job.workspace_id, job.id),
    )
    _audit(
        conn,
        job.workspace_id,
        "worktree_reap_settled",
        {
            "project_id": str(job.project_id),
            "runner_id": str(job.packet.get("runner_id") or ""),
            "repo": job.repo,
            "job_id": job.id,
            "state": state,
            "counts": report["counts"],
        },
    )
    note = note_for(report)
    if state != "succeeded" and detail.get("error"):
        note = f"{str(detail['error'])[:60]}; {note}"
    return state, note[:120]


def _audit(conn: Any, workspace_id: str, action: str, detail: dict) -> None:
    conn.execute(
        "INSERT INTO audit_log (workspace_id, action, detail) VALUES (%s, %s, %s)",
        (workspace_id, action, Jsonb(detail)),
    )
