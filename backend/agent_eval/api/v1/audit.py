"""审计日志接口。"""

from __future__ import annotations

from datetime import datetime

from fastapi import APIRouter, Depends, Query, Request
from sqlalchemy.ext.asyncio import AsyncSession

from agent_eval.core.authz import get_current_project, require_platform_permission
from agent_eval.core.context import (
    CurrentUser,
    current_domain_id_var,
    current_project_id_var,
)
from agent_eval.core.schedule_time import normalize_local
from agent_eval.core.security import get_current_user
from agent_eval.db.session import get_db
from agent_eval.schemas.audit import AuditLogOut
from agent_eval.schemas.common import Page
from agent_eval.services.auth.service import list_audit_logs

router = APIRouter(
    prefix="/audit-logs",
    tags=["审计日志"],
    # ARCH-001 §5.2：平台级 audit:read 独立校验（PLATFORM_AUDITOR 可查 scope=all；PAT 恒拒绝）
    dependencies=[Depends(require_platform_permission("audit:read"))],
)


@router.get("", response_model=Page[AuditLogOut], summary="审计日志列表")
async def list_audit_logs_api(
    request: Request,
    scope: str | None = Query(default=None, pattern="^(all|project)$"),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
    actor_id: int | None = Query(default=None),
    action: str | None = Query(default=None, max_length=64),
    resource: str | None = Query(default=None, max_length=64),
    success: bool | None = Query(default=None),
    date_from: datetime | None = Query(default=None),
    date_to: datetime | None = Query(default=None),
    db: AsyncSession = Depends(get_db),
    user: CurrentUser = Depends(get_current_user),
) -> Page[AuditLogOut]:
    has_project_header = bool(
        request.headers.get("X-Project-Id")
        or request.headers.get("X-Project-Code")
    )
    if scope == "all":
        # 具备平台级 audit:read 者（SYSTEM_ADMIN / PLATFORM_AUDITOR / 带 audit:read 的超管全局令牌）可查全平台
        project_id = None
        domain_id = None
    elif scope is None and not has_project_header:
        # 平台审计员等具备 audit:read 者未显式指定项目时，默认查看全平台审计（无需 X-Project-Id）
        project_id = None
        domain_id = None
    else:
        # 普通成员必须携带有效项目上下文；管理员带项目头时按项目 + 域过滤。
        await get_current_project(request, user=user, db=db)
        project_id = current_project_id_var.get()
        domain_id = current_domain_id_var.get()

    rows, total = await list_audit_logs(
        db,
        page=page,
        page_size=page_size,
        actor_id=actor_id,
        action=action or None,
        resource=resource or None,
        success=success,
        date_from=normalize_local(date_from),
        date_to=normalize_local(date_to),
        project_id=project_id,
        domain_id=domain_id,
    )
    return Page(
        items=[AuditLogOut.model_validate(row, from_attributes=True) for row in rows],
        total=total,
        page=page,
        page_size=page_size,
    )
