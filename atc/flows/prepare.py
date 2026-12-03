"""`prepare_repo`: the plane clones project repositories onto runners.

Design: specs/001-atc-platform/prepare-repo.md (D74). A runner advertises
only the repos it has a clone of, and nothing on a runner can obtain a GitHub
token outside a leased job — so cloning *is* a job. For every (runner, repo)
pair the runner's policy permits but its inventory lacks, the plane queues one
`prepare_repo` job addressed to that runner (`packet.runner_id`); the claim
query admits it to that runner only (`LeaseStore.claim_next`); on success the
settler adds the repo to the runner's inventory (`outcomes._prepare_repo`).

Four triggers, each a moment a (runner, repo) pair can newly appear:
a runner's registration, a project's creation, a project patch that changes
its repos or resumes it, and a runner's un-drain. No timer: planning runs as
a background task after the triggering request's own response, so the
request never waits on it and a planning failure never costs it.
"""

from __future__ import annotations

import logging
import uuid
from typing import Any

from atc import protocol
from atc.db import NotFound
from atc.services import Services
from atc.store.leases import LeaseStore
from atc.store.records import JobRecord, Project
from atc.store.runners import Runner, RunnerStore
from atc.store.workspace import WorkspaceStore

log = logging.getLogger("atc.prepare")

KIND = "prepare_repo"
# Protocol 3 introduced the kind; an older runner would abandon it (D29).
MIN_PROTOCOL = protocol.PREPARE_REPO


def idempotency_key(runner_id: str, repo_id: int) -> str:
    """The one `prepare_repo` job a (runner, repo) pair can ever have live at
    once — shared by `build_job` and callers that need to look a queued job
    up directly (e.g. `JobStore.get_job_by_idempotency_key`)."""
    return f"{KIND}:{runner_id}:{repo_id}"


def build_job(
    project: Project, runner_id: str, repo_id: int, full_name: str, default_branch: str
) -> JobRecord:
    """One clone of `full_name` on `runner_id`. P0 so it precedes queued work
    for the same runner; read-only so an expired lease requeues (D4)."""
    return JobRecord(
        id=str(uuid.uuid4()),
        idempotency_key=idempotency_key(runner_id, repo_id),
        project_id=project.id,
        kind=KIND,
        target=full_name,
        priority="P0",
        state="queued",
        packet={
            "runner_id": runner_id,
            "repo": {
                "id": int(repo_id),
                "full_name": full_name,
                "default_branch": default_branch,
            },
        },
        repo_id=int(repo_id),
        runtime=None,
        mutating=False,
    )


def _projects_by_repo(conn: Any, store: WorkspaceStore) -> dict[int, Project]:
    """Oldest active project per repo id (a job needs a project; the clone
    itself is per workspace)."""
    out: dict[int, Project] = {}
    for project in sorted(store.projects_in(conn), key=lambda p: p.created_at):
        if project.status != "active":
            continue
        for repo_id in (*project.repo_ids, project.control_repo_id):
            out.setdefault(int(repo_id), project)
    return out


def _repo_rows(conn: Any, repo_ids: set[int]) -> dict[int, dict[str, Any]]:
    if not repo_ids:
        return {}
    # `github_repos` is platform scope (D20); the ids were already narrowed to
    # this workspace's projects.
    rows = conn.execute(
        "SELECT id, full_name, default_branch FROM github_repos WHERE id = ANY(%s)",
        (sorted(repo_ids),),
    ).fetchall()
    return {int(r["id"]): dict(r) for r in rows}


def _servable(runner: Runner) -> bool:
    return not (
        runner.revoked_at is not None
        or runner.registered_at is None
        or runner.drain_requested
        or (runner.protocol or 0) < MIN_PROTOCOL
    )


def _wanted(
    svc: Services, workspace_id: str
) -> list[tuple[Runner, Project, int, dict[str, Any]]]:
    """The read phase, in one transaction on one connection: every
    (runner, project, repo id, repo row) that needs a clone."""
    db = svc.database()
    runners = RunnerStore(db, workspace_id)
    pairs: list[tuple[Runner, int]] = []
    with db.transaction() as conn:
        by_repo = _projects_by_repo(conn, WorkspaceStore(db, workspace_id))
        workspace_ids = runners.workspace_repo_ids(conn)
        for runner in runners.runners_in(conn):
            if not _servable(runner):
                continue
            have = {int(i) for i in runner.capabilities.get("repo_ids") or ()}
            permitted = runners.permitted_repo_ids(conn, runner, workspace_ids)
            for repo_id in sorted(permitted - have):
                if repo_id in by_repo:
                    pairs.append((runner, repo_id))
        rows = _repo_rows(conn, {repo_id for _, repo_id in pairs})
    return [
        (runner, by_repo[repo_id], repo_id, rows[repo_id])
        for runner, repo_id in pairs
        if repo_id in rows
    ]


def plan(svc: Services, workspace_id: str) -> list[JobRecord]:
    """Queue a prepare_repo job for every (runner, repo) the runner may serve
    but has not reported a clone of. Idempotent: a live job for the pair is
    left alone; a terminal one is retired and a fresh job queued. Returns the
    jobs this call created. Only this workspace's runners and projects are
    read, so a job can never address another tenant's runner.

    Only repos of *active* projects are prepared (a narrowing of the design's
    "every project repo"): a paused project queues no work, and a job needs a
    project to belong to. A repo a runner's policy names outside every active
    project is therefore skipped, not an error.

    `default_branch` is NULL for a repo row inserted before GitHub reported it
    (an installation event's compact repo list carries no default branch;
    `intake.upsert_repo` keeps it NULL until a full repo payload arrives),
    hence the `"main"` fallback.

    Planning is best-effort and never raises `NotFound` into its caller: the
    triggering request (register, create or patch project) has already made
    its write, and a registering runner must still receive its credential. A
    project deleted mid-plan fails the read phase (nothing is queued) or one
    pair (the rest still are); both are logged and the next trigger re-plans.

    A queued job stays tied to the project it was planned under; if that
    project is later paused or drops the repo, the job simply waits — it is
    not cancelled — until the project resumes (or the job fails some other
    way) and a later trigger re-plans it.

    A runner that re-registers below protocol 3 is never planned for again,
    but an already-queued prepare_repo job addressed to it can still be
    claimed at the lower protocol; that runner abandons it (D29), and it
    requeues for the next trigger to replan.
    """
    try:
        wanted = _wanted(svc, workspace_id)
    except NotFound as exc:
        log.warning("prepare: read failed for workspace %s: %s", workspace_id, exc)
        return []
    store = LeaseStore(svc.database(), workspace_id)
    created: list[JobRecord] = []
    for runner, project, repo_id, row in wanted:
        wanted_job = build_job(
            project,
            runner.id,
            repo_id,
            str(row["full_name"]),
            str(row["default_branch"] or "main"),
        )
        try:
            job = store.create_job(wanted_job, replace_terminal=True)
        except NotFound as exc:
            log.warning(
                "prepare: skipped runner %s repo %s in workspace %s: %s",
                runner.id,
                repo_id,
                workspace_id,
                exc,
            )
            continue
        # `create_job` returns a pre-existing live job unchanged (same id as
        # `wanted_job` only when it inserted it); comparing ids, not
        # timestamps, survives two `plan()` calls racing on the same pair.
        if job.id == wanted_job.id:
            created.append(job)
    log.info("prepare: %d job(s) planned for workspace %s", len(created), workspace_id)
    return created


def plan_resumed(svc: Services, changes: list[dict[str, Any]]) -> None:
    """Plan every workspace in which a coverage rule resumed a project (the
    `coverage.reconcile_*` changes, spec 032 US2), as a resume request would.
    Runs after the resuming transaction committed and never raises: the
    resume is applied; the next trigger re-plans."""
    for workspace_id in sorted(
        {c["workspace_id"] for c in changes if c["status"] == "active"}
    ):
        try:
            plan(svc, workspace_id)
        except Exception as exc:  # noqa: BLE001 — applied; the next trigger re-plans
            log.warning("prepare after a coverage resume failed: %s", exc)
