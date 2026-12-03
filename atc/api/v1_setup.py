"""`/api/v1` project setup facts (spec 044 US1, contracts/setup-facts.md).

`GET …/projects/{project_id}/setup-facts` — the facts the setup
conversation and the console checklist read (`atc.flows.setup_facts`),
collected on each request. Same guard and workspace resolution as the rest
of `/api/v1`: signed out is 401, a foreign workspace or an unknown project
the standard 404.
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends

from atc.api.deps import Scope, authenticated, workspace_scope
from atc.flows import setup_facts

router = APIRouter(prefix="/api/v1", dependencies=[Depends(authenticated)])


@router.get("/workspaces/{workspace_id}/projects/{project_id}/setup-facts")
def project_setup_facts(
    project_id: str, scope: Scope = Depends(workspace_scope)
) -> dict[str, Any]:
    project = scope.store.project(project_id)
    return setup_facts.collect(scope.ctx.svc, scope.store, project)
