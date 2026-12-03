"""统一通知接口。"""

from __future__ import annotations

from fastapi import APIRouter, Depends, Query
from sqlalchemy.ext.asyncio import AsyncSession

from billing_qa.core.authz import get_current_project, is_platform_admin
from billing_qa.core.context import CurrentUser, current_domain_id_var, current_project_id_var
from billing_qa.core.security import get_current_user
from billing_qa.db.session import get_db
from billing_qa.schemas.notification import NotificationOut
from billing_qa.services.notifications import list_notifications

router = APIRouter(
    prefix="/notifications",
    tags=["通知"],
    dependencies=[Depends(get_current_project)],
)


@router.get("", response_model=list[NotificationOut], summary="统一通知列表")
async def list_notifications_api(
    limit: int = Query(default=5, ge=1, le=20),
    include_platform: bool = Query(default=False),
    db: AsyncSession = Depends(get_db),
    user: CurrentUser = Depends(get_current_user),
) -> list[NotificationOut]:
    return await list_notifications(
        db,
        limit=limit,
        project_id=current_project_id_var.get(),
        domain_id=current_domain_id_var.get(),
        include_platform=bool(include_platform and is_platform_admin(user)),
    )
