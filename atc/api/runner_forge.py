"""The lease-bound local forge API."""

from contextlib import nullcontext
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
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


@router.post("/jobs/{job_id}/forge", response_model=dict[str, Any])
def forge(
    job_id: str,
    body: ForgeBody,
    request: Request,
    identity: RunnerIdentity = Depends(runner_identity),
) -> dict[str, Any] | JSONResponse:
    svc = _svc(request)
    db = svc.database()
    lease = _lease_identity(db, identity, job_id, body.attempt_id)
    leases = LeaseStore(db, lease.workspace_id)
    writing = body.op in runner_ops.WRITES
    try:
        with db.transaction_group() if writing else nullcontext() as conn:
            try:
                scope = leases.publishing_scope(
                    job_id,
                    body.attempt_id,
                    body.epoch,
                    lease.runner_id,
                    job_repository_only=True,
                )
            except Rejected:
                raise HTTPException(403, "forge repository scope refused") from None
            result = runner_ops.dispatch(svc, scope, body.op, body.args, conn)
            if writing:
                svc.identity.audit(
                    "runner_forge_write",
                    workspace_id=lease.workspace_id,
                    detail={
                        "runner_id": lease.runner_id,
                        "job_id": job_id,
                        "repo": scope.repo,
                        **body.model_dump(include={"attempt_id", "epoch", "op"}),
                        **result,
                    },
                )
            return {"result": result}
    except runner_ops.WriteRefused as exc:
        raise HTTPException(403, str(exc)) from None
    except runner_ops.PullAlreadyOpen as exc:
        return JSONResponse({"number": exc.number}, status_code=409)
    except GitHubError as exc:
        if exc.status == 404:
            raise NotFound("forge record does not exist") from None
        if writing and exc.status == 422:
            raise Rejected("forge write could not be applied") from None
        raise HTTPException(503, "local forge unavailable") from None
