"""Board sweep history across a workspace's projects (control spec 024, US2).

One bounded read over `sweep_runs`, always restricted to the caller's
workspace and optionally to one project the caller already resolved in that
workspace (so a foreign id never reaches this query). Newest first, the
identifier breaking start ties so the order is deterministic. The report is the
stored sweep payload as-is: the same record the project history read returns.
"""

from __future__ import annotations

from typing import Any

DEFAULT_LIMIT = 100
MAX_LIMIT = 500


def history(
    conn: Any,
    workspace_id: str,
    *,
    project_id: str | None = None,
    limit: int = DEFAULT_LIMIT,
) -> list[dict[str, Any]]:
    """The workspace's latest sweeps, at most `limit` (clamped to 1..500)."""
    limit = max(1, min(limit, MAX_LIMIT))
    where, params = "workspace_id = %s", [workspace_id]
    if project_id is not None:
        where, params = where + " AND project_id = %s", [*params, project_id]
    rows = conn.execute(
        "SELECT id, project_id, payload, started_at, finished_at FROM sweep_runs "
        f"WHERE {where} ORDER BY started_at DESC, id DESC LIMIT %s",
        (*params, limit),
    ).fetchall()
    return [
        {
            "id": str(r["id"]),
            "project_id": str(r["project_id"]),
            "report": r["payload"],
            "started_at": r["started_at"].isoformat(),
            "finished_at": r["finished_at"].isoformat() if r["finished_at"] else None,
        }
        for r in rows
    ]
