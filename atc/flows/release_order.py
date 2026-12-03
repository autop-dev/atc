"""A release PR's order gate (control spec 012), shaped like `deploy_gate`.

When an epic declares `Release order:`, every release PR opens at once, but a
PR whose predecessors have not merged and deployed is held: the plane keeps
a record per PR (`counters` evidence, which `targetmerge.consider` reads
before any merge, so an approval that arrives first never merges it) and
projects it as the `Autop / release-order` commit status on the PR head
(best effort; required checks can enforce it for manual merges too).
Nothing changes → nothing is written, so a sweep every minute posts nothing.
"""

from __future__ import annotations

from typing import Any

from atc.store import actions as outbox
from atc.store import counters

STATUS_KIND = "release-order"
PENDING, SUCCESS = "pending", "success"


def key(repo: str, pr: int) -> str:
    return f"release-order:{repo.lower()}#{int(pr)}"


def pending(conn: Any, workspace_id: str, project_id: str, repo: str, pr: int) -> bool:
    record = counters.evidence(conn, workspace_id, project_id, key(repo, pr))
    return record.get("state") == PENDING


def description(waits: list[str]) -> str:
    if not waits:
        return "Every earlier release has merged and deployed"
    return ("Waits for the release of " + ", ".join(waits))[:140]


def reconcile(
    conn: Any,
    workspace_id: str,
    project_id: str,
    *,
    repo_id: int,
    repo: str,
    pr: int,
    head: str,
    waits: list[str],
) -> list[outbox.Planned]:
    """Bring the record to `waits` on `head`; return the status to project.
    A PR never gated stays untouched while it waits for nothing."""
    record_key = key(repo, pr)
    record = counters.evidence(conn, workspace_id, project_id, record_key)
    if not waits and not record:
        return []
    state = PENDING if waits else SUCCESS
    if (
        record.get("state") == state
        and list(record.get("waits") or []) == waits
        and record.get("sha") == head
    ):
        return []
    version = int(record.get("version") or 0) + 1
    counters.set_evidence(
        conn,
        workspace_id,
        project_id,
        record_key,
        {"state": state, "waits": waits, "sha": head, "version": version},
    )
    return [
        outbox.Planned(
            kind="status",
            dedup=f"release-order:{repo_id}#{int(pr)}:v{version}:status",
            repo_id=repo_id,
            number=int(pr),
            payload={
                "kind": STATUS_KIND,
                "state": state,
                "description": description(waits),
                "sha": head,
            },
        )
    ]
