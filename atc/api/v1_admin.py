"""Platform-administrator waitlist routes."""

from __future__ import annotations

from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, Path
from pydantic import BaseModel

from atc.api.deps import Ctx, authenticated, platform_admin
from atc.store.admissions import AdmissionStore
from atc.store.platform_members import PlatformMemberStore

router = APIRouter(prefix="/api/v1/admin", dependencies=[Depends(authenticated)])


class LevelBody(BaseModel):
    access_level: Literal["member", "admin"]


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


@router.get("/members")
def members(ctx: Ctx = Depends(platform_admin)) -> dict[str, list[dict[str, Any]]]:
    return PlatformMemberStore(ctx.svc.database()).members()


@router.post("/members/pending/{github_user_id}/approve")
def approve(
    github_user_id: Annotated[int, Path(gt=0)],
    ctx: Ctx = Depends(platform_admin),
) -> dict[str, Any]:
    return grant(github_user_id, ctx)


@router.put("/members/{tenant_id}/level")
def set_level(
    tenant_id: str,
    body: LevelBody,
    ctx: Ctx = Depends(platform_admin),
) -> dict[str, Any]:
    changed = PlatformMemberStore(ctx.svc.database()).set_level(
        tenant_id, body.access_level, actor_tenant_id=ctx.tenant.id
    )
    return {"access_level": body.access_level, "changed": changed}


@router.post("/members/{tenant_id}/revoke")
def revoke(
    tenant_id: str,
    ctx: Ctx = Depends(platform_admin),
) -> dict[str, bool]:
    changed = PlatformMemberStore(ctx.svc.database()).revoke(
        tenant_id, actor_tenant_id=ctx.tenant.id
    )
    return {"changed": changed}
