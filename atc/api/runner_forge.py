"""The lease-bound local forge API."""

from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.routing import APIRoute
from pydantic import ConfigDict, Field

from atc.api.runner_v1 import LeaseRef, _lease_identity, _svc, runner_identity
from atc.db import NotFound, Rejected
from atc.github.client import GitHubError
from atc.solo import runner_ops
from atc.store.leases import LeaseStore
from atc.store.runners import RunnerIdentity


class _ForgeRoute(APIRoute):
    def get_route_handler(self):
        handler = super().get_route_handler()

        async def handle(request: Request):
            try:
                return await handler(request)
            except RequestValidationError:
                raise Rejected("invalid forge request") from None

        return handle


router = APIRouter(prefix="/api/runner/v1", route_class=_ForgeRoute)


class ForgeBody(LeaseRef):
    model_config = ConfigDict(extra="forbid")

    epoch: int = Field(strict=True, ge=1)
    op: str
    args: dict[str, Any]


@router.post("/jobs/{job_id}/forge")
def forge(
    job_id: str,
    body: ForgeBody,
    request: Request,
    identity: RunnerIdentity = Depends(runner_identity),
) -> dict[str, Any]:
    svc = _svc(request)
    db = svc.database()
    lease = _lease_identity(db, identity, job_id, body.attempt_id)
    try:
        scope = LeaseStore(db, lease.workspace_id).publishing_scope(
            job_id,
            body.attempt_id,
            body.epoch,
            lease.runner_id,
            job_repository_only=True,
        )
    except Rejected:
        raise HTTPException(403, "forge repository scope refused") from None
    try:
        return {"result": runner_ops.read(svc, scope, body.op, body.args)}
    except GitHubError as exc:
        if exc.status == 404:
            raise NotFound("forge record does not exist") from None
        raise HTTPException(503, "local forge unavailable") from None
