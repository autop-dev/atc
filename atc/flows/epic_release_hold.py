"""Hold a direct story PR until its epic's release set has formed."""

from __future__ import annotations

from typing import Any

from atc.store import actions as outbox
from atc.store import counters

STATUS_KIND = "epic-release"
PENDING, SUCCESS = "pending", "success"


def key(repo: str, pr: int) -> str:
    return f"epic-release-hold:{repo.lower()}#{int(pr)}"


def released(conn: Any, workspace_id: str, project_id: str, repo: str, pr: int) -> bool:
    record = counters.evidence(conn, workspace_id, project_id, key(repo, pr))
    return record.get("state") == SUCCESS


def reconcile(
    conn: Any,
    workspace_id: str,
    project_id: str,
    *,
    repo_id: int,
    repo: str,
    pr: int,
    head: str,
    release: bool = False,
) -> list[outbox.Planned]:
    """Persist and project the hold, without ever reverting a release."""
    record_key = key(repo, pr)
    record = counters.evidence(conn, workspace_id, project_id, record_key)
    state = SUCCESS if release or record.get("state") == SUCCESS else PENDING
    if record.get("state") == state and record.get("sha") == head:
        return []
    version = int(record.get("version") or 0) + 1
    counters.set_evidence(
        conn,
        workspace_id,
        project_id,
        record_key,
        {"state": state, "sha": head, "version": version},
    )
    description = (
        "The epic's release set has formed"
        if state == SUCCESS
        else "Waits for the epic's release set"
    )
    return [
        outbox.Planned(
            kind="status",
            dedup=f"epic-release-hold:{repo_id}#{int(pr)}:v{version}:status",
            repo_id=repo_id,
            number=int(pr),
            payload={
                "kind": STATUS_KIND,
                "state": state,
                "description": description,
                "sha": head,
            },
        )
    ]


def sweep_holds(sweep, candidates: list[tuple]) -> None:
    """Reconcile every direct PR found in the sweep's bounded snapshot."""
    ws, pid = sweep.project.workspace_id, sweep.project.id
    for _card, repo, number, head in candidates:
        repo_id = sweep._repo_id(repo)
        if repo_id is None:
            continue
        with sweep.svc.database().transaction() as conn:
            planned = reconcile(
                conn,
                ws,
                pid,
                repo_id=repo_id,
                repo=repo,
                pr=number,
                head=head,
            )
            if planned:
                outbox.plan(
                    conn,
                    ws,
                    pid,
                    f"epic-release-hold:{repo_id}#{number}",
                    planned,
                )
        if planned and planned[0].payload["state"] == PENDING:
            sweep.notes.append(f"{repo}#{number}: epic release hold pending")
