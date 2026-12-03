"""统一审计写入辅助（支持项目级与业务域级事件）。"""

from __future__ import annotations

from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from billing_qa.core.context import CurrentUser
from billing_qa.models.user import SysAuditLog


def write_audit(
    db: AsyncSession,
    *,
    project_id: int | None,
    domain_id: int | None = None,
    user: CurrentUser | None,
    action: str,
    resource: str,
    resource_id: int | str,
    detail: dict[str, Any] | None = None,
    method: str | None = None,
    path: str | None = None,
    success: bool = True,
) -> SysAuditLog:
    row = SysAuditLog(
        project_id=project_id,
        domain_id=domain_id,
        actor_id=user.id if user is not None else None,
        actor_username=user.username if user is not None else "system",
        action=action,
        resource=resource,
        resource_id=str(resource_id),
        method=method,
        path=path,
        success=success,
        detail=detail,
    )
    db.add(row)
    return row
