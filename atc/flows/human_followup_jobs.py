"""The post-release follow-up analysis job (control spec 023, US2).

Once every member of an epic's release set is open or merged, the plane
queues one `epic_human_followups` job: a tool-free Claude or Codex analyst
(retro's isolation, `routing.flow_route`) reading the frozen source bundle of
`human_followup_context`. Nothing here runs a model or writes to GitHub.

* One job per epic and release set: the idempotency key hashes the epic ref
  and the ordered `{repo, PR, base}` identities, never a head or a body, so a
  later push or edit creates nothing new; the first packet is frozen. The key
  is not replaceable (`followups._REPLACE_TERMINAL`): a finished analysis is
  never queued again by a later sweep.
* `packet.min_protocol` is `HUMAN_FOLLOWUPS`: an older runner never claims
  the job, which stays queued without holding the release.
* `epic_release.release` calls `observe` with the states it read, before it
  plans a close, so a fast all-merged release cannot outrun the analysis.
  Until the job exists a workspace-scoped record marks the release set
  pending (written before the job is built, beside the last analysed set);
  `retry` re-reads it every sweep for a closed epic whose card is still on
  the board, since a closed epic never reaches the release flow again. A
  missing or unreadable member only defers the analysis, also after an
  earlier set's analysis; a replaced member PR is another release set, with
  its own key and job.
* A single-repository epic never reaches the release flow: its finalize
  settle (`expect_single`) records its one-member set pending once the
  release PR opens, and `retry` observes that set while the epic is open
  too; its `Closes #N` may close the epic before any sweep sees the PR.
* Each member's `base` is the target the finalize flow authorizes (the
  repository's default branch), never the observed PR's: a release PR
  retargeted elsewhere defers the analysis with a note.
"""

from __future__ import annotations

import hashlib
import json
import uuid
from collections.abc import Mapping, Sequence
from typing import Any

from atc import projectconfig, routing
from atc.db import Rejected
from atc.flows import human_followup_context as context
from atc.github.client import GitHubError
from atc.protocol import HUMAN_FOLLOWUPS
from atc.services import Services
from atc.store import counters, intake
from atc.store.records import JobRecord, Project

KIND = "epic_human_followups"
_RECORD = "human-followups:"
_RELEASED = ("merged", "open")


def key(project: Project, epic_ref: str, releases: Sequence[Mapping]) -> str:
    """The one idempotency key of an epic's release set."""
    ids = sorted(
        (str(r["repo"]).lower(), int(r["pr"]), str(r["base"])) for r in releases
    )
    digest = hashlib.sha256(json.dumps([epic_ref.lower(), ids]).encode()).hexdigest()
    return f"{_RECORD}{project.id}:{epic_ref.lower()}:{digest[:24]}"


def build_job(
    svc: Services,
    project: Project,
    *,
    epic_repo: str,
    number: int,
    branch: str,
    releases: Sequence[Mapping[str, Any]],
) -> JobRecord:
    """The analysis job over the frozen bundle (raises `Rejected`)."""
    if project.status != "active":
        raise Rejected("the project is paused")
    # The route first: a project without an isolated analyst reads nothing.
    route = routing.flow_route(projectconfig.for_project(project), KIND)
    with svc.database().transaction() as conn:
        inst = intake.live_installation(conn, "atc", project.account_id)
        control = conn.execute(
            "SELECT full_name FROM github_repos WHERE id = %s",
            (project.control_repo_id,),
        ).fetchone()["full_name"]
    if inst is None or inst.status != "active":
        raise Rejected("Autop ATC is not installed on the organisation")
    bundle, note = context.build_context(
        svc,
        inst.installation_id,
        control,
        project.control_repo_id,
        epic_repo=epic_repo,
        epic_number=number,
        branch=branch,
        releases=releases,
    )
    if bundle is None:
        raise Rejected(note)
    ref = f"{epic_repo}#{number}"
    return JobRecord(
        id=str(uuid.uuid4()),
        idempotency_key=key(project, ref, releases),
        project_id=project.id,
        kind=KIND,
        target=ref,
        priority="P3",
        state="queued",
        packet={
            "epic": ref,
            "bundle": bundle,
            "route": route,
            "min_protocol": HUMAN_FOLLOWUPS,
        },
        repo_id=None,  # no clone and no token: any runner of the workspace
        runtime=route["full"]["provider"],
        mutating=False,
    )


def observe(
    sweep: Any,
    epic_repo: str,
    number: int,
    branch: str,
    targets: Sequence[str],
    states: Mapping[str, Mapping[str, Any]],
    *,
    single: bool = False,
) -> None:
    """Queue the analysis when every member is open or merged, else (or on
    a refusal or failure) keep the set pending. Never holds the release.
    `single`: a single-repository epic's set, which `retry` also reads
    while the epic is open."""
    ref = f"{epic_repo}#{number}"
    ws, pid, name = sweep.project.workspace_id, sweep.project.id, _RECORD + ref.lower()
    with sweep.svc.database().transaction() as conn:
        authorized = _authorized(conn, sweep.project)
    releases = [
        {"repo": t, "pr": states[t].get("pr"), "base": authorized.get(t.lower())}
        for t in targets
    ]
    retargeted = [
        t
        for t, r in zip(targets, releases, strict=True)
        if states[t].get("state") in _RELEASED and states[t].get("base") != r["base"]
    ]
    complete = (
        bool(targets)
        and not retargeted
        and all(
            states[t].get("state") in _RELEASED and type(r["pr"]) is int and r["base"]
            for t, r in zip(targets, releases, strict=True)
        )
    )
    want = key(sweep.project, ref, releases) if complete else None
    waiting = {"epic_repo": epic_repo, "number": number, "branch": branch}
    waiting |= {"targets": list(targets)} | ({"single": True} if single else {})
    with sweep.svc.database().transaction() as conn:
        record = counters.evidence(conn, ws, pid, name)
        if want is not None and record.get("job") and record.get("key") == want:
            done = waiting | {"job": record["job"], "key": want}
            if record != done:  # the set came back whole: nothing pending
                counters.set_evidence(conn, ws, pid, name, done)
            return  # this set's analysis exists
        # Pending before any construction, beside the last analysed set: a
        # partial set (a replacement PR not open yet), a refusal or a failure
        # below leaves this set to `retry` and never undoes the earlier job.
        pending = waiting | {k: record[k] for k in ("job", "key") if k in record}
        pending["pending"] = True
        if record != pending:
            counters.set_evidence(conn, ws, pid, name, pending)
        if want is not None:
            existing = conn.execute(
                "SELECT id FROM jobs WHERE workspace_id = %s AND idempotency_key = %s",
                (ws, want),
            ).fetchone()
    if want is None:
        sweep.notes.append(f"{ref}: follow-up analysis waits for every release PR")
        for t in retargeted:
            sweep.notes.append(
                f"{ref}: release PR {t}#{states[t].get('pr')} targets "
                f"`{states[t].get('base')}`, not the authorized "
                f"`{authorized.get(t.lower())}`"
            )
        return
    job_id = str(existing["id"]) if existing else None
    if job_id is None:
        job_id = sweep._job(
            {
                "kind": KIND,
                "epic_repo": epic_repo,
                "number": number,
                "branch": branch,
                "releases": releases,
            }
        )
    if job_id is None:
        return  # refused: the set stays pending
    with sweep.svc.database().transaction() as conn:
        done = waiting | {"job": job_id, "key": want}
        counters.set_evidence(conn, ws, pid, name, done)


def expect_single(
    conn: Any, ws: str, pid: str, *, epic_repo: str, number: int, branch: str
) -> None:
    """A single-repository finalize opened its release PR: mark the epic's
    one-member set pending for `retry` (beside any earlier analysed set), in
    the settle's transaction, whichever path dispatched the finalize."""
    name = _RECORD + f"{epic_repo}#{number}".lower()
    record = counters.evidence(conn, ws, pid, name)
    pending = {"epic_repo": epic_repo, "number": number, "branch": branch}
    pending |= {"targets": [epic_repo], "single": True, "pending": True}
    pending |= {k: record[k] for k in ("job", "key") if k in record}
    if record != pending:
        counters.set_evidence(conn, ws, pid, name, pending)


def _authorized(conn: Any, project: Project) -> dict[str, str]:
    """Each project repository's release target as the finalize flow
    authorizes it: its default branch (`main` until GitHub reports one, as
    `prepare` does), by lowercase name. Never a base read from a PR."""
    rows = conn.execute(
        "SELECT full_name, default_branch FROM github_repos "
        "WHERE id = ANY(%s) AND account_id = %s",
        (sorted({*project.repo_ids, project.control_repo_id}), project.account_id),
    ).fetchall()
    return {
        str(r["full_name"]).lower(): str(r["default_branch"] or "main") for r in rows
    }


def retry(sweep: Any, read: Any) -> None:
    """Re-observe each pending release set of a closed epic whose card is
    still on the board: the release flow never reaches it again (an open
    epic's coordinated set is the release flow's own; a single-repository
    one is read here open or closed).
    `read(sweep, repo, branch)` is the release flow's member read."""
    ws, pid = sweep.project.workspace_id, sweep.project.id
    with sweep.svc.database().transaction() as conn:
        rows = conn.execute(
            "SELECT evidence FROM retry_state WHERE workspace_id = %s AND scope = %s "
            "AND state_key LIKE %s AND evidence ? 'pending'",
            (ws, str(pid), _RECORD + "%"),
        ).fetchall()
    cards = {ref.lower(): c for ref, c in (sweep.cards or {}).items()}
    for row in rows:
        rec = dict(row["evidence"])
        ref = f"{rec.get('epic_repo')}#{rec.get('number')}"
        card = cards.get(ref.lower())
        if card is None or (card["state"] == "OPEN" and not rec.get("single")):
            continue
        targets = [str(t) for t in rec.get("targets") or []]
        states: dict[str, Mapping[str, Any]] = {}
        try:
            for name in targets:
                states[name] = read(sweep, name, str(rec["branch"]))
            observe(
                sweep,
                str(rec["epic_repo"]),
                int(rec["number"]),
                str(rec["branch"]),
                targets,
                states,
                single=bool(rec.get("single")),
            )
        except GitHubError as exc:
            sweep.notes.append(f"{ref}: follow-up analysis deferred ({exc})")
        except Exception as exc:  # noqa: BLE001 - the analysis never stops a sweep
            sweep.notes.append(
                f"{ref}: follow-up analysis failed ({type(exc).__name__})"
            )
