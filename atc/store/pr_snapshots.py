"""The console's read of the merge pass's per-PR snapshots (control spec 037,
US3).

`targetmerge._record` upserts one `pr_snapshots` row per evaluated pull request
(title, head, base, decision, reasons) and `_forget` deletes it on merge. This
is the one bounded read over them: restricted to the caller's workspace and to
the repositories of one project already resolved in it (its `project_repos`
and its control repository), newest first, with the recorded strings passed
through unmodified. No GitHub read.
"""

from __future__ import annotations

from typing import Any

DEFAULT_LIMIT = 100


def view(
    conn: Any,
    workspace_id: str,
    project_id: str,
    *,
    web: str,
    limit: int = DEFAULT_LIMIT,
) -> dict[str, Any]:
    """The project's latest `limit` snapshots and whether more exist."""
    # The project's repositories are its `project_repos` and its control
    # repository (as `intake.projects_for_repo` routes them).
    rows = conn.execute(
        "SELECT s.pr_number, s.payload, s.captured_at, r.full_name "
        "FROM pr_snapshots s JOIN github_repos r ON r.id = s.repo_id "
        "WHERE s.workspace_id = %(ws)s AND s.repo_id IN ("
        " SELECT repo_id FROM project_repos"
        " WHERE workspace_id = %(ws)s AND project_id = %(project)s"
        " UNION SELECT control_repo_id FROM projects"
        " WHERE workspace_id = %(ws)s AND id = %(project)s) "
        "ORDER BY s.captured_at DESC, r.full_name, s.pr_number LIMIT %(n)s",
        {"ws": workspace_id, "project": project_id, "n": limit + 1},
    ).fetchall()
    pulls = []
    for row in rows[:limit]:
        payload, repo, number = row["payload"], row["full_name"], row["pr_number"]
        pulls.append(
            {
                "repo": repo,
                "number": number,
                "url": f"{web}/{repo}/pull/{number}",
                "title": payload.get("title"),
                "head": payload.get("head"),
                "base": payload.get("base"),
                "decision": payload.get("decision"),
                "reasons": list(payload.get("reasons") or []),
                "captured_at": row["captured_at"].isoformat(),
            }
        )
    return {"pulls": pulls, "truncated": len(rows) > limit}
