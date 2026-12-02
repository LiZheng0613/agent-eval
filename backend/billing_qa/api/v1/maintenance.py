"""数据治理接口：保留策略、清理预览与执行。"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, Query
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from billing_qa.core.authz import get_current_project, require_permission
from billing_qa.core.security import get_current_operator
from billing_qa.db.session import get_db
from billing_qa.models.maintenance import MaintenanceRun
from billing_qa.schemas.maintenance import CleanupRunRequest
from billing_qa.services.maintenance.cleanup import CleanupService
from billing_qa.services.maintenance.retention import RetentionPolicy

router = APIRouter(prefix="/maintenance", tags=["数据治理"], dependencies=[Depends(get_current_project)])


def _policy() -> RetentionPolicy:
    policy = RetentionPolicy.from_settings()
    policy.validate()
    return policy


@router.get("/retention", summary="当前数据保留策略")
async def get_retention(
    _: Any = Depends(require_permission("maintenance:read")),
) -> dict[str, Any]:
    return _policy().to_dict()


@router.post("/cleanup/preview", summary="预览待清理数据")
async def preview_cleanup(
    _: Any = Depends(require_permission("maintenance:read")),
) -> dict[str, Any]:
    return (await CleanupService(_policy()).preview()).to_dict()


@router.post("/cleanup/run", summary="执行数据清理")
async def run_cleanup(
    payload: CleanupRunRequest,
    operator: str = Depends(get_current_operator),
    _: Any = Depends(require_permission("maintenance:write")),
) -> dict[str, Any]:
    result = await CleanupService(_policy()).run(
        dry_run=payload.dry_run,
        categories=payload.categories,
        operator=operator,
        trigger="MANUAL",
    )
    return result.to_dict()


@router.get("/runs", summary="最近清理运行记录")
async def list_runs(
    limit: int = Query(default=20, ge=1, le=100),
    _: Any = Depends(require_permission("maintenance:read")),
    db: AsyncSession = Depends(get_db),
) -> list[dict[str, Any]]:
    rows = (
        await db.execute(
            select(MaintenanceRun).order_by(MaintenanceRun.id.desc()).limit(limit)
        )
    ).scalars().all()
    return [
        {
            "id": row.id,
            "job_name": row.job_name,
            "trigger_type": row.trigger_type,
            "operator": row.operator,
            "dry_run": row.dry_run,
            "status": row.status,
            "categories": row.categories,
            "stats": row.stats,
            "started_at": row.started_at,
            "finished_at": row.finished_at,
            "error_message": row.error_message,
        }
        for row in rows
    ]
