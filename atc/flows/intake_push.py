"""`push` intake: record the implement-branch heads Autop Coder pushed (C32).

The core's receiver-ownership ledger (D39) learns a runner-created head only
from a settled attempt's report. An agent pushes during its run, though, and
a run whose lease is then lost (the plane unreachable or restarting, the
runner's machine asleep) never reports: its commits read as someone else's
work, the next implement run classifies the branch `foreign`, and the issue
waits on an orphan human task for work Autop itself published.

A push by `autop-coder[bot]` is proof enough: only the plane mints Coder
installation tokens, per job. So a verified `push` delivery whose sender is
the Coder App, to a live `feat/issue-N` head, is recorded for every project
the delivery concerns that has an implement job for that issue — a project
that never ran the issue (another tenant owning the same organisation, D23)
learns nothing. `implement.recovery_state` reads the rows back into the
packet's `owned_branch_heads`. Nothing is adopted here: the runner still
proves the checkout equals the remote head, and that no PR was closed on it,
before it resumes.
"""

from __future__ import annotations

import re
from typing import Any

from atc.flows.intake import Delivery, Work

_BRANCH = re.compile(r"^feat/issue-(\d+)$")
_SHA = re.compile(r"^[0-9a-f]{40}$")
_NULL_SHA = "0" * 40


def push_event(w: Work, d: Delivery) -> None:
    payload = d.payload
    ref = str(payload.get("ref") or "")
    branch = ref.removeprefix("refs/heads/")
    match = _BRANCH.fullmatch(branch) if ref.startswith("refs/heads/") else None
    if match is None:
        w.note("not an implement branch")
        return
    sender = str((payload.get("sender") or {}).get("login") or "")
    if sender.lower() != w.bots["coder"].lower():
        w.note("not an Autop Coder push")
        return
    head = str(payload.get("after") or "").lower()
    if payload.get("deleted") or not _SHA.fullmatch(head) or head == _NULL_SHA:
        w.note(f"no live head on {branch}")
        return
    params = {
        "ws": w.project.workspace_id,
        "pid": w.project.id,
        "repo": w.repo_id,
        "branch": branch,
        "head": head,
        "key": f"implement:{w.repo_id}#{int(match.group(1))}",
    }

    def record(conn: Any) -> None:
        conn.execute(
            """
            INSERT INTO pushed_branch_heads
                (workspace_id, project_id, repo_id, branch, head_sha)
            SELECT %(ws)s, %(pid)s, %(repo)s, %(branch)s, %(head)s
            WHERE EXISTS (
                SELECT 1 FROM jobs
                WHERE workspace_id = %(ws)s AND project_id = %(pid)s
                  AND repo_id = %(repo)s AND kind = 'implement'
                  AND (idempotency_key = %(key)s
                       OR idempotency_key LIKE %(key)s || ':terminal:%%'))
            ON CONFLICT DO NOTHING
            """,
            params,
        )

    w.ops.append(record)
    w.note(f"Autop Coder pushed {branch}")
