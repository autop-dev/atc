"""Platform-administrator waitlist routes."""

from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, Depends, Path

from atc.api.deps import Ctx, authenticated, platform_admin
from atc.store.admissions import AdmissionStore

router = APIRouter(prefix="/api/v1/admin", dependencies=[Depends(authenticated)])


@router.get("/waitlist")
def waitlist(ctx: Ctx = Depends(platform_admin)) -> list[dict[str, Any]]:
    rows = AdmissionStore(ctx.svc.database()).waitlist()
    return [
        {
            **row,
            "first_seen_at": row["first_seen_at"].isoformat(),
            "last_seen_at": row["last_seen_at"].isoformat(),
        }
        for row in rows
    ]


@router.post("/waitlist/{github_user_id}/grant")
def grant(
    github_user_id: Annotated[int, Path(gt=0)],
    ctx: Ctx = Depends(platform_admin),
) -> dict[str, Any]:
    admitted = AdmissionStore(ctx.svc.database()).admit(
        github_user_id, admin_tenant_id=ctx.tenant.id
    )
    return {
        "tenant_id": admitted.tenant.id,
        "github_user_id": admitted.tenant.github_user_id,
        "login": admitted.tenant.login,
        "created": admitted.created,
    }
