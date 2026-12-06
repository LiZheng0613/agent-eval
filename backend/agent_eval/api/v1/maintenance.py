"""数据治理接口：保留策略、清理预览与执行。"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from agent_eval.core.audit import record_cleanup_audit
from agent_eval.core.authz import get_current_project, require_permission
from agent_eval.core.config import settings
from agent_eval.core.context import current_project_var
from agent_eval.core.security import get_current_operator
from agent_eval.db.session import get_db
from agent_eval.models.maintenance import MaintenanceRun
from agent_eval.models.workspace import Project
from agent_eval.schemas.maintenance import CleanupRunRequest
from agent_eval.services.maintenance.cleanup import CleanupService, normalize_categories
from agent_eval.services.maintenance.dispatcher import submit_manual_cleanup
from agent_eval.services.maintenance.retention import RetentionPolicy

router = APIRouter(prefix="/maintenance", tags=["数据治理"], dependencies=[Depends(get_current_project)])


def _policy() -> RetentionPolicy:
    policy = RetentionPolicy.from_settings()
    policy.validate()
    return policy


@router.get("/retention", summary="当前数据保留策略")
async def get_retention(
    _: Any = Depends(require_permission("maintenance:read")),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    policy = _policy()
    info = current_project_var.get()
    project = await db.get(Project, info.id) if info is not None else None
    if project is None:
        return policy.to_dict()
    return policy.for_project(project).to_dict()


@router.post("/cleanup/preview", summary="预览待清理数据")
async def preview_cleanup(
    _: Any = Depends(require_permission("maintenance:read")),
) -> dict[str, Any]:
    info = current_project_var.get()
    if info is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail="缺少项目上下文"
        )
    return (
        await CleanupService(_policy()).preview(project_id=info.id)
    ).to_dict()


@router.post("/cleanup/run", summary="执行数据清理", status_code=status.HTTP_202_ACCEPTED)
async def run_cleanup(
    payload: CleanupRunRequest,
    operator: str = Depends(get_current_operator),
    _: Any = Depends(require_permission("maintenance:write")),
) -> dict[str, Any]:
    """P2-07：手动清理改为异步——写入 PENDING 运行记录后立即返回 202（含 run_id），
    由 CleanupDispatcher 的后台协程消费，避免数百批次在 HTTP 请求内同步执行导致断连。"""
    info = current_project_var.get()
    if info is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail="缺少项目上下文"
        )
    run_id = await submit_manual_cleanup(
        dry_run=payload.dry_run,
        categories=payload.categories,
        operator=operator,
        trigger="MANUAL",
        project_id=info.id,
    )
    # R2 FINAL-28：手动清理写详尽审计（run_id / dry_run / categories / project_id）
    await record_cleanup_audit(
        actor_id=None,
        actor_username=str(operator or ""),
        project_id=info.id,
        scope="project",
        run_id=run_id,
        dry_run=settings.cleanup_dry_run if payload.dry_run is None else bool(payload.dry_run),
        categories=normalize_categories(payload.categories),
        trigger="MANUAL",
        path="/maintenance/cleanup/run",
    )
    return {
        "run_id": run_id,
        "status": "PENDING",
        "message": "清理请求已受理，正在后台执行，请稍后通过 /maintenance/runs 查看结果",
    }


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
