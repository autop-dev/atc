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


def register(
    svc: Services,
    workspace: Any,
    project_id: str,
    name: str,
    git_dir: str,
    default_branch: str,
) -> int:
    """Attach an absolute local git directory to a Solo project."""
    if _NAME.fullmatch(name) is None:
        raise Rejected(
            "repository name must be 1-100 letters, digits, dots, dashes or underscores"
        )
    path = pathlib.Path(git_dir)
    if not path.is_absolute():
        raise Rejected("repository git directory must be absolute")
    if not default_branch:
        raise Rejected("repository default branch must not be empty")

    workspace_id = str(workspace.id)
    with svc.database().transaction() as conn:
        project = conn.execute(
            "SELECT 1 FROM projects WHERE workspace_id = %s AND id = %s "
            "AND account_id = %s",
            (workspace_id, project_id, LOCAL_ACCOUNT_ID),
        ).fetchone()
        if project is None:
            raise NotFound("project does not exist")

        # Serialize name checks and allocation on the fixed local organisation.
        conn.execute(
            "SELECT id FROM github_accounts WHERE id = %s FOR UPDATE",
            (LOCAL_ACCOUNT_ID,),
        )
        full_name = f"local/{name}"
        if conn.execute(
            "SELECT 1 FROM github_repos WHERE account_id = %s "
            "AND lower(full_name) = lower(%s)",
            (LOCAL_ACCOUNT_ID, full_name),
        ).fetchone():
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
            "INSERT INTO project_repos (workspace_id, project_id, repo_id) "
            "VALUES (%s, %s, %s)",
            (workspace_id, project_id, repo_id),
        )
        conn.execute(
            "INSERT INTO forge_repos (repo_id, git_dir) VALUES (%s, %s)",
            (repo_id, str(path)),
        )
    return repo_id
