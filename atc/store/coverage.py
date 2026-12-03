"""Control-repository coverage: the project state that follows it (spec 032 US2).

A project may be created with a control repository that not all three Autop
Apps cover yet; it then waits `paused` with `CONTROL_UNCOVERED`. The rule
here keeps that state true: inside the transaction that changed an
installation (a verified, deduplicated delivery) or the sweep's own, an
active project whose control repository lost coverage is paused with the
reason, and a project paused for exactly that reason resumes once covered.
A project paused for any other reason (a manual pause, `ownership_lost`) is
never touched, and a project resumes only while its workspace still owns the
organisation.

Tenancy: every statement filters on a workspace id; `reconcile_account`
fans an organisation out to the workspaces linked to it and reconciles each
through its own id.

Concurrency: two deliveries that each add the last-but-one App could, under
READ COMMITTED, each miss the other's uncommitted coverage and leave the
project waiting (the sweep only visits active projects). `serialize` takes a
per-organisation transaction lock first, so the later transaction's
statements see the earlier one's committed rows. Every writer takes it before
its `workspace_orgs` and `projects` row locks, so the order cannot invert.
"""

from __future__ import annotations

from typing import Any

from psycopg.types.json import Jsonb

CONTROL_UNCOVERED = "control_repo_uncovered"

# The control repository `p.control_repo_id` is covered when all three Apps
# have an active installation on its account that selects all repositories
# or lists it (the `WorkspaceStore._repos` rule), and it is still in the
# project's organisation (a transferred repo is not covered by the new one's;
# one an all-repositories listing omitted is `absent_since`, FR-008).
_COVERED = """
(SELECT count(DISTINCT i.app) FROM app_installations i
 JOIN github_repos r ON r.id = p.control_repo_id AND i.account_id = r.account_id
  AND r.account_id = p.account_id AND r.absent_since IS NULL
 WHERE i.status = 'active' AND (i.repository_selection = 'all' OR EXISTS (
     SELECT 1 FROM installation_repos ir
     WHERE ir.installation_id = i.installation_id AND ir.repo_id = r.id))) = 3
"""

_OWNED = """
EXISTS (SELECT 1 FROM workspace_orgs o WHERE o.workspace_id = p.workspace_id
        AND o.account_id = p.account_id AND o.role = 'admin')
"""


def serialize(conn: Any, account_id: int) -> None:
    """Hold the organisation's coverage lock until the transaction ends."""
    conn.execute(
        "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
        (f"control-coverage:{int(account_id)}",),
    )


def reconcile_workspace(conn: Any, workspace_id: str, account_id: int) -> list[dict]:
    """Pause and resume one workspace's projects in one organisation; one
    audit row per project that changed. Returns the changes."""
    serialize(conn, account_id)
    paused = conn.execute(
        "UPDATE projects p SET status = 'paused', paused_reason = %s, "
        "updated_at = CURRENT_TIMESTAMP WHERE p.workspace_id = %s "
        "AND p.account_id = %s AND p.status = 'active' AND NOT " + _COVERED + " "
        "RETURNING p.id, p.control_repo_id",
        (CONTROL_UNCOVERED, workspace_id, account_id),
    ).fetchall()
    resumed = conn.execute(
        "UPDATE projects p SET status = 'active', paused_reason = NULL, "
        "updated_at = CURRENT_TIMESTAMP WHERE p.workspace_id = %s "
        "AND p.account_id = %s AND p.status = 'paused' AND p.paused_reason = %s "
        "AND " + _OWNED + " AND " + _COVERED + " "
        "RETURNING p.id, p.control_repo_id",
        (workspace_id, account_id, CONTROL_UNCOVERED),
    ).fetchall()
    changes = []
    for rows, action, status in (
        (paused, "project_paused_control_uncovered", "paused"),
        (resumed, "project_resumed_control_covered", "active"),
    ):
        for row in rows:
            detail = {
                "project_id": str(row["id"]),
                "control_repo_id": int(row["control_repo_id"]),
            }
            _audit(conn, workspace_id, action, detail)
            changes.append({**detail, "workspace_id": workspace_id, "status": status})
    return changes


def reconcile_account(conn: Any, account_id: int) -> list[dict]:
    """`reconcile_workspace` for every workspace linked to the organisation
    (co-owners each through their own workspace)."""
    serialize(conn, account_id)
    rows = conn.execute(
        "SELECT workspace_id FROM workspace_orgs WHERE account_id = %s "
        "ORDER BY workspace_id",
        (account_id,),
    ).fetchall()
    changes: list[dict] = []
    for row in rows:
        changes += reconcile_workspace(conn, str(row["workspace_id"]), account_id)
    return changes


def _audit(conn: Any, workspace_id: str, action: str, detail: dict) -> None:
    conn.execute(
        "INSERT INTO audit_log (workspace_id, action, detail) VALUES (%s, %s, %s)",
        (workspace_id, action, Jsonb(detail)),
    )
