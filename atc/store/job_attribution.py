"""Runner attribution of console job-list rows (control spec 024 US1).

One bounded read per list: for the selected jobs of one workspace, the runner
holding a live lease (`current`, the database clock decides liveness), else
the runner of the highest-ordinal attempt (`latest`), else `none`. The runner
name comes only from a runner row of the same workspace; a removed or foreign
runner leaves `name` null and never borrows another runner's name. Nothing
but the runner id and name is read: no credential, outcome, event or packet.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from atc.db import Database

MAX_JOBS = 500  # the job list's own `limit` ceiling

_NONE: dict[str, Any] = {"id": None, "name": None, "source": "none"}

_SQL = """
SELECT j.id::text AS job_id,
       COALESCE(l.runner_id, a.runner_id) AS runner_id,
       r.name AS runner_name,
       CASE WHEN l.runner_id IS NOT NULL THEN 'current'
            WHEN a.runner_id IS NOT NULL THEN 'latest'
            ELSE 'none' END AS source
FROM jobs AS j
LEFT JOIN leases AS l
       ON l.workspace_id = j.workspace_id AND l.job_id = j.id
      AND l.expires_at > CURRENT_TIMESTAMP
LEFT JOIN LATERAL (
    SELECT runner_id FROM attempts
    WHERE workspace_id = j.workspace_id AND job_id = j.id
    ORDER BY ordinal DESC LIMIT 1
) AS a ON TRUE
LEFT JOIN runners AS r
       ON r.workspace_id = j.workspace_id
      AND r.id::text = COALESCE(l.runner_id, a.runner_id)
WHERE j.workspace_id = %s AND j.id = ANY(%s::uuid[])
"""


def runners(
    db: Database, workspace_id: str, job_ids: Sequence[str]
) -> dict[str, dict[str, Any]]:
    """`{job_id: {id, name, source}}` for every requested id; an id that
    names no job of this workspace maps to the `none` attribution."""
    if len(job_ids) > MAX_JOBS:
        raise ValueError(f"at most {MAX_JOBS} jobs per attribution read")
    out = {job_id: dict(_NONE) for job_id in job_ids}
    if not job_ids:
        return out
    with db.transaction() as conn:
        rows = conn.execute(_SQL, (workspace_id, list(job_ids))).fetchall()
    for row in rows:
        out[row["job_id"]] = {
            "id": row["runner_id"],
            "name": row["runner_name"],
            "source": row["source"],
        }
    return out
