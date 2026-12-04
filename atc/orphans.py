"""The orphan-implement hand-off: one human task per project.

Ported from dispatcher.py @48839d0 `file_orphan_implement_human_task` (4442),
`_find_orphan_implement_human_task` (4380), `_record_orphan_implement_dependency`
(4569), `_orphan_implement_task_ref` (4560) and the dependency comment of
`implement` (13560-13600). A branch holding closed-PR or foreign residue is not
labeled `needs-human` itself (one stalled card per branch starves a busy
project): one open `human-task` issue per project collects them, each worked
issue gets a native *blocked by* dependency on it, a marker comment, and its
card moves to Blocked (planned separately).

Steps are idempotent and recorded as the action's progress, so an interrupted
hand-off resumes rather than filing a second task: the task is found again by
the pointer in `orphan_handoffs` or by its marker, the dependency is read
before it is added, the comment is looked up by its marker.
"""

from __future__ import annotations

import re
from typing import Any

from psycopg.types.json import Jsonb

from atc.github import issues
from atc.github.client import GitHubError
from atc.store import actions as store

MARKER = "<!-- autop -->"
_BRANCH = re.compile(r"^feat/issue-\d+$")


def _task_marker(slug: str) -> str:
    return f"<!-- autop:orphan-implement-project:{slug} -->"


def _pointer(ctx, key: str) -> dict[str, Any] | None:
    with ctx.svc.database().transaction() as conn:
        row = conn.execute(
            "SELECT payload FROM orphan_handoffs WHERE workspace_id = %s "
            "AND handoff_key = %s AND status = 'open'",
            (ctx.action.workspace_id, key),
        ).fetchone()
    return dict(row["payload"]) if row else None


def _save_pointer(ctx, key: str, repo: str, number: int, issue_id: int) -> None:
    with ctx.svc.database().transaction() as conn:
        conn.execute(
            """
            INSERT INTO orphan_handoffs (workspace_id, handoff_key, payload, status)
            VALUES (%s, %s, %s, 'open')
            ON CONFLICT (workspace_id, handoff_key) DO UPDATE
            SET payload = EXCLUDED.payload, status = 'open',
                updated_at = CURRENT_TIMESTAMP
            """,
            (
                ctx.action.workspace_id,
                key,
                Jsonb({"repo": repo, "number": number, "id": issue_id}),
            ),
        )


def _project_repos(ctx) -> list[str]:
    with ctx.svc.database().transaction() as conn:
        rows = conn.execute(
            """
            SELECT DISTINCT r.full_name FROM github_repos r
            WHERE r.id = %s OR r.id IN (
                SELECT repo_id FROM project_repos
                WHERE workspace_id = %s AND project_id = %s)
            ORDER BY r.full_name
            """,
            (ctx.control_repo_id, ctx.action.workspace_id, ctx.action.project_id),
        ).fetchall()
    return [r["full_name"] for r in rows]


def _find_task(ctx, marker: str) -> dict[str, Any] | None:
    for repo in [ctx.repo, *[r for r in _project_repos(ctx) if r != ctx.repo]]:
        listed = ctx.svc.github.paginate_list(
            f"/repos/{repo}/issues?state=open&labels=human-task",
            bearer=ctx.token_for_repo(repo),
            what="GET /repos/{repo}/issues?labels=human-task",
        )
        for item in listed:
            if "pull_request" in item or marker not in str(item.get("body") or ""):
                continue
            author = str((item.get("user") or {}).get("login") or "").lower()
            if author == ctx.bot.lower():
                return {"repo": repo, "number": int(item["number"]), "id": item["id"]}
    return None


def _task(ctx, a: store.Action) -> dict[str, Any]:
    key = f"orphan-implement:{ctx.action.project_id}"
    marker = _task_marker(ctx.project_slug)
    pointer = _pointer(ctx, key)
    if pointer is not None:
        try:
            current = issues.issue(
                ctx.svc.github,
                ctx.token_for_repo(pointer["repo"]),
                pointer["repo"],
                pointer["number"],
            )
            if current.get("state") == "open":
                return pointer
        except GitHubError:
            pass
    found = _find_task(ctx, marker)
    if found is None:
        branch = str(a.payload.get("branch") or "")
        body = (
            f"{marker}\n\nAutop found protected implement branch `{branch}` while "
            f"working issue #{a.number} in `{ctx.repo}`. It did not overwrite or "
            "adopt the branch.\n\nOptions:\n1. Inspect the branch and any "
            "closed/unmerged pull request, then publish or preserve the intended "
            "work.\n2. If the branch is obsolete, remove it after confirming no "
            "collaborator owns the work.\n\nRecommendation: inspect provenance and "
            "the associated pull-request history before returning affected cards "
            "to Todo."
        )
        created = issues.create_issue(
            ctx.svc.github,
            ctx.token,
            ctx.repo,
            title="Human task: recover orphan implement branches for "
            f"{ctx.project_slug}",
            body=body,
            labels=["human-task"],
        )
        found = {
            "repo": ctx.repo,
            "number": int(created["number"]),
            "id": created["id"],
        }
    _save_pointer(ctx, key, found["repo"], found["number"], int(found["id"]))
    return found


def _depends(ctx, a: store.Action, task: dict[str, Any]) -> None:
    path = f"/repos/{ctx.repo}/issues/{int(a.number)}/dependencies/blocked_by"
    existing = ctx.svc.github.paginate_list(
        path,
        bearer=ctx.token,
        what="GET /repos/{repo}/issues/{n}/dependencies/blocked_by",
    )
    if any(int(item.get("id") or 0) == int(task["id"]) for item in existing):
        return
    ctx.svc.github.request(
        "POST",
        path,
        what="POST /repos/{repo}/issues/{n}/dependencies/blocked_by",
        bearer=ctx.token,
        json={"issue_id": int(task["id"])},
        ok=(200, 201),
    )


def hand_off(ctx, a: store.Action) -> dict[str, Any]:
    branch = str(a.payload.get("branch") or "")
    if not _BRANCH.fullmatch(branch):
        return {"note": f"not an implement branch: {branch!r}"}
    progress = dict(a.result)
    task = progress.get("task") or _task(ctx, a)
    progress["task"] = task
    store.save_progress(ctx.svc.database(), a, {"task": task})
    if not progress.get("dependency"):
        _depends(ctx, a, task)
        store.save_progress(ctx.svc.database(), a, {"dependency": True})
    ref = (
        f"#{task['number']}"
        if task["repo"] == ctx.repo
        else f"{task['repo']}#{task['number']}"
    )
    marker = f"<!-- autop:orphan-implement-dependency:{task['number']} -->"
    if (
        issues.find_comment(
            ctx.svc.github, ctx.token, ctx.repo, a.number, marker, ctx.bot
        )
        is None
    ):
        issues.comment(
            ctx.svc.github,
            ctx.token,
            ctx.repo,
            a.number,
            f"{MARKER}\n{marker}\ndepends on {ref}: {a.payload.get('reason') or ''}",
        )
    return {"task": task, "dependency": True, "note": f"blocked by {ref}"}
