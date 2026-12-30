"""Registration of repositories owned by the Solo forge."""

from __future__ import annotations

import pathlib
import re
from typing import TYPE_CHECKING, Any

from atc.db import Conflict, NotFound, Rejected
from atc.solo.bootstrap import INSTALLATION_IDS, LOCAL_ACCOUNT_ID

if TYPE_CHECKING:
    from atc.services import Services

_NAME = re.compile(r"[A-Za-z0-9_.-]{1,100}")


def validate_name(name: str) -> None:
    if _NAME.fullmatch(name) is None or name in {".", ".."}:
        raise Rejected(
            "repository name must be 1-100 letters, digits, dots, dashes or underscores"
        )


def register(
    svc: Services,
    workspace: Any,
    project_id: str,
    name: str,
    git_dir: str,
    default_branch: str,
    *,
    exist_ok: bool = False,
) -> int:
    """Attach an absolute local git directory to a Solo project."""
    workspace_id = str(workspace.id)
    with svc.database().transaction_group() as conn:
        project = conn.execute(
            "SELECT 1 FROM projects WHERE workspace_id = %s AND id = %s "
            "AND account_id = %s",
            (workspace_id, project_id, LOCAL_ACCOUNT_ID),
        ).fetchone()
        if project is None:
            raise NotFound("project does not exist")
        repo_id = register_control(
            svc, name, git_dir, default_branch, exist_ok=exist_ok
        )
        conn.execute(
            "INSERT INTO project_repos (workspace_id, project_id, repo_id) "
            "VALUES (%s, %s, %s) ON CONFLICT DO NOTHING",
            (workspace_id, project_id, repo_id),
        )
    return repo_id


def register_control(
    svc: Services,
    name: str,
    git_dir: str,
    default_branch: str,
    *,
    exist_ok: bool = True,
) -> int:
    """Register a local repository before it can be bound to a project."""
    validate_name(name)
    path = pathlib.Path(git_dir)
    if not path.is_absolute():
        raise Rejected("repository git directory must be absolute")
    if not default_branch:
        raise Rejected("repository default branch must not be empty")

    with svc.database().transaction() as conn:
        # Serialize name checks and allocation on the fixed local organisation.
        conn.execute(
            "SELECT id FROM github_accounts WHERE id = %s FOR UPDATE",
            (LOCAL_ACCOUNT_ID,),
        )
        full_name = f"local/{name}"
        existing = conn.execute(
            "SELECT r.id, f.git_dir FROM github_repos r "
            "LEFT JOIN forge_repos f ON f.repo_id = r.id "
            "WHERE r.account_id = %s AND lower(r.full_name) = lower(%s)",
            (LOCAL_ACCOUNT_ID, full_name),
        ).fetchone()
        if existing:
            if exist_ok and existing["git_dir"] == str(path):
                return int(existing["id"])
            raise Conflict("a repository with this name already exists")
        row = conn.execute(
            "SELECT COALESCE(max(id), 0) + 1 AS id FROM github_repos WHERE id > 0"
        ).fetchone()
        repo_id = int(row["id"])
        conn.execute(
            "INSERT INTO github_repos "
            "(id, account_id, full_name, private, default_branch) "
            "VALUES (%s, %s, %s, TRUE, %s)",
            (repo_id, LOCAL_ACCOUNT_ID, full_name, default_branch),
        )
        for installation_id in INSTALLATION_IDS.values():
            conn.execute(
                "INSERT INTO installation_repos (installation_id, repo_id) "
                "VALUES (%s, %s)",
                (installation_id, repo_id),
            )
        conn.execute(
            "INSERT INTO forge_repos (repo_id, git_dir) VALUES (%s, %s)",
            (repo_id, str(path)),
        )
    return repo_id
