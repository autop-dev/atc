"""Observe live heads of open Solo change requests after a runner settles."""

from __future__ import annotations

from typing import TYPE_CHECKING

from atc.github.client import GitHubUnavailable
from atc.solo import events, gitread, pulls
from atc.solo.bootstrap import WORKSPACE_ID

if TYPE_CHECKING:
    from atc.services import Services


def observe(svc: Services, repo_id: int) -> None:
    sender = f"{svc.apps['coder'].slug}[bot]"
    with svc.database().transaction() as conn:
        repo = conn.execute(
            "SELECT r.full_name, r.account_id, f.git_dir FROM forge_repos f "
            "JOIN github_repos r ON r.id = f.repo_id "
            "JOIN workspace_orgs o ON o.account_id = r.account_id "
            "WHERE f.repo_id = %s AND o.workspace_id = %s AND o.role = 'admin'",
            (repo_id, WORKSPACE_ID),
        ).fetchone()
        if repo is None:
            return
        scope = {"repo": repo_id, "ws": WORKSPACE_ID, "org": repo["account_id"]}
        # Lock pull rows before sampling git, in the same order for concurrent
        # observers. Event writers take the repository lock after item locks.
        changes = conn.execute(
            "SELECT number, head_ref, head_sha FROM forge_items "
            "WHERE repo_id = %s AND kind = 'pull' AND state = 'open' "
            "ORDER BY number FOR NO KEY UPDATE",
            (repo_id,),
        ).fetchall()
        if not changes:
            return
        refs = {}
        for line in gitread.run(
            repo["git_dir"], "for-each-ref", "refs/heads"
        ).splitlines():
            sha, kind, ref = line.split(maxsplit=2)
            refs[ref] = sha, kind
        for change in changes:
            branch, before = change["head_ref"], change["head_sha"]
            ref = f"refs/heads/{branch}"
            current = refs.get(ref.encode())
            if current is None:
                continue
            sha, kind = current
            if kind != b"commit":
                raise GitHubUnavailable(0, "local git branch")
            after = sha.decode("ascii")
            if after == before:
                continue
            number = change["number"]
            conn.execute(
                "UPDATE forge_items SET head_sha = %s, updated_at = CURRENT_TIMESTAMP "
                "WHERE repo_id = %s AND number = %s",
                (after, repo_id, number),
            )
            conn.execute(
                """
                INSERT INTO pushed_branch_heads
                    (workspace_id, project_id, repo_id, branch, head_sha)
                SELECT p.workspace_id, p.id, %(repo)s, %(branch)s, %(head)s FROM projects p
                LEFT JOIN project_repos pr ON pr.workspace_id = p.workspace_id
                 AND pr.project_id = p.id AND pr.repo_id = %(repo)s
                WHERE p.workspace_id = %(ws)s AND p.account_id = %(org)s
                  AND (p.control_repo_id = %(repo)s OR pr.repo_id IS NOT NULL)
                ON CONFLICT DO NOTHING
                """,
                {**scope, "branch": branch, "head": after},
            )
            transition = {"before": before, "after": after}
            push = {**transition, "ref": ref, "sender": {"login": sender}}
            # The event table uses a non-null action, including for pushes.
            events.record(conn, repo_id, "push", "", push)
            pull = pulls._payload(conn, repo_id, repo["full_name"], number)
            sync = {**events.pull_payload(pull, sender), **transition}
            events.record(conn, repo_id, "pull_request", "synchronize", sync)
