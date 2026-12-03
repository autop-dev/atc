"""Seed helpers for store and API tests: tenants, orgs, installations, projects.

Ids are small integers per call site so assertions stay readable; GitHub ids
(accounts, repos, installations) are plain ints as GitHub issues them.
"""

from __future__ import annotations

import itertools
import uuid

from atc.db import Database
from atc.store import IdentityStore, JobStore, WorkspaceStore, intake
from atc.store.records import APPS, JobRecord

_ids = itertools.count(1000)


def tenant(db: Database, login: str, github_user_id: int | None = None):
    """(tenant, workspace) for a GitHub user."""
    return IdentityStore(db).upsert_tenant(
        github_user_id=github_user_id or next(_ids), login=login
    )


def org_account(org_id: int, login: str, type_: str = "Organization") -> dict:
    return {"id": org_id, "login": login, "type": type_}


def repo(repo_id: int, full_name: str) -> dict:
    return {
        "id": repo_id,
        "full_name": full_name,
        "private": True,
        "node_id": f"R_{repo_id}",
    }


def install(
    db: Database,
    account: dict,
    repos: list[dict],
    *,
    apps: tuple[str, ...] = APPS,
    selection: str = "selected",
) -> dict[str, int]:
    """Install the given Apps on `account` covering `repos`; return app → id."""
    ids: dict[str, int] = {}
    with db.transaction() as conn:
        for app in apps:
            installation_id = next(_ids)
            intake.upsert_installation(
                conn,
                installation_id=installation_id,
                app=app,
                account=account,
                repository_selection=selection,
                permissions={},
                events=[],
                status="active",
            )
            intake.add_installation_repos(conn, installation_id, account["id"], repos)
            ids[app] = installation_id
    return ids


def linked_org(
    db: Database, workspace_id: str, org_id: int, login: str, repos: list[dict]
):
    """An organisation owned by the workspace's tenant, fully covered."""
    account = org_account(org_id, login)
    install(db, account, repos)
    return WorkspaceStore(db, workspace_id).link_org(org_id, "admin")


def project(
    db: Database,
    workspace_id: str,
    org_id: int,
    repo_ids: list[int],
    *,
    slug: str = "alpha",
    control_repo_id: int | None = None,
):
    return WorkspaceStore(db, workspace_id).create_project(
        name=slug.title(),
        slug=slug,
        account_id=org_id,
        board_number=1,
        board_node_id="PVT_test",
        control_repo_id=control_repo_id or repo_ids[0],
        repo_ids=repo_ids,
        config={},
    )


def workspace_with_project(db: Database, login: str, org_id: int):
    """A tenant with one org, one repo, one project: (workspace_id, project, jobs)."""
    _, ws = tenant(db, login)
    r = repo(org_id * 10, f"{login}-org/app")
    linked_org(db, ws.id, org_id, f"{login}-org", [r])
    p = project(db, ws.id, org_id, [r["id"]])
    return ws.id, p, JobStore(db, ws.id)


def job(
    project_id: str, *, key: str | None = None, mutating: bool = True, **extra
) -> JobRecord:
    return JobRecord(
        id=str(uuid.uuid4()),
        idempotency_key=key or str(uuid.uuid4()),
        project_id=project_id,
        kind="implement",
        target="autop-dev/atc-alpha#1",
        priority="P1",
        state="queued",
        packet={"repo": "autop-dev/atc-alpha"},
        mutating=mutating,
        **extra,
    )
