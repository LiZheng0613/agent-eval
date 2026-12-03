"""Phase 3 运维接口：Worker 算力池状态与并存软排空。"""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel
from sqlalchemy import select

from billing_qa.core.authz import is_platform_admin
from billing_qa.core.config import settings
from billing_qa.core.context import CurrentUser
from billing_qa.core.control_store import control_store
from billing_qa.core.security import get_current_user
from billing_qa.db.session import open_bypass_session
from billing_qa.models.workspace import AgentDomain, Project
from billing_qa.schemas.maintenance import CleanupRunRequest
from billing_qa.services.maintenance.cleanup import CleanupService
from billing_qa.services.maintenance.retention import RetentionPolicy
from billing_qa.services.storage.trace_store import TraceStorageError, trace_store

router = APIRouter(prefix="/ops", tags=["运维"])


class DrainOldRequest(BaseModel):
    keep_version: str


class DrainResponse(BaseModel):
    worker_id: str
    status: str


class DrainOldResponse(BaseModel):
    keep_version: str
    drained: list[str]


def _require_platform_admin(user: CurrentUser) -> None:
    if not is_platform_admin(user):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN, detail="需要平台管理员权限"
        )


def _worker_out(raw: dict[str, str]) -> dict:
    def _int(value: object) -> int:
        try:
            return int(value)  # type: ignore[arg-type]
        except (TypeError, ValueError):
            return 0

    return {
        "worker_id": raw.get("worker_id"),
        "status": raw.get("status", "UNKNOWN"),
        "stage": raw.get("stage"),
        "version": raw.get("version"),
        "in_flight": _int(raw.get("in_flight")),
        "started_at": raw.get("started_at"),
        "heartbeat_at": raw.get("heartbeat_at"),
        "status_changed_at": raw.get("status_changed_at"),
    }


@router.get("/workers", summary="Worker 算力池实时状态")
async def list_workers(
    user: CurrentUser = Depends(get_current_user),
) -> dict:
    _require_platform_admin(user)
    workers = [_worker_out(item) for item in await control_store.list_workers()]
    workers.sort(key=lambda item: (str(item.get("stage") or ""), item["worker_id"] or ""))
    return {
        "items": workers,
        "online": sum(1 for item in workers if item["status"] == "ACTIVE"),
        "draining": sum(1 for item in workers if item["status"] == "DRAINING"),
        "app_version": settings.app_version,
    }


@router.get("/storage-summary", summary="按业务域 + 团队统计 Trace 磁盘占用")
async def storage_summary(
    user: CurrentUser = Depends(get_current_user),
) -> dict:
    _require_platform_admin(user)
    async with open_bypass_session() as db:
        rows = (
            await db.execute(
                select(Project, AgentDomain.code)
                .join(AgentDomain, AgentDomain.id == Project.domain_id)
                .order_by(AgentDomain.code.asc(), Project.stage.asc(), Project.id.asc())
            )
        ).all()
    items = []
    for project, domain_code in rows:
        try:
            stats = await trace_store.get_project_storage_stats(
                project.id, domain_code=domain_code, stage=project.stage
            )
        except TraceStorageError:
            stats = {"files": 0, "size_bytes": 0}
        items.append(
            {
                "project_id": project.id,
                "project_code": project.code,
                "domain_code": domain_code,
                "stage": project.stage,
                "trace_retention_days": project.trace_retention_days,
                "is_active": project.is_active,
                "files": stats["files"],
                "size_bytes": stats["size_bytes"],
            }
        )
    return {
        "items": items,
        "total_files": sum(item["files"] for item in items),
        "total_size_bytes": sum(item["size_bytes"] for item in items),
    }


@router.post(
    "/workers/{worker_id}/drain",
    response_model=DrainResponse,
    summary="向指定 Worker 写入 DRAINING 信号",
)
async def drain_worker(
    worker_id: str,
    user: CurrentUser = Depends(get_current_user),
) -> DrainResponse:
    _require_platform_admin(user)
    worker = await control_store.get_worker(worker_id)
    if not worker:
        raise HTTPException(status_code=404, detail="Worker 不在线或已过期")
    await control_store.set_worker_status(
        worker_id, "DRAINING", settings.worker_heartbeat_ttl_seconds
    )
    return DrainResponse(worker_id=worker_id, status="DRAINING")


@router.post(
    "/workers/drain-old",
    response_model=DrainOldResponse,
    summary="一键排空所有版本不等于 keep_version 的旧 Worker",
)
async def drain_old_workers(
    payload: DrainOldRequest,
    user: CurrentUser = Depends(get_current_user),
) -> DrainOldResponse:
    _require_platform_admin(user)
    keep_version = payload.keep_version.strip()
    if not keep_version:
        raise HTTPException(status_code=400, detail="keep_version 不能为空")
    drained: list[str] = []
    for worker in await control_store.list_workers():
        worker_id = str(worker.get("worker_id") or "")
        if not worker_id:
            continue
        if str(worker.get("version") or "") == keep_version:
            continue
        if str(worker.get("status") or "").upper() == "DRAINING":
            continue
        await control_store.set_worker_status(
            worker_id, "DRAINING", settings.worker_heartbeat_ttl_seconds
        )
        drained.append(worker_id)
    return DrainOldResponse(keep_version=keep_version, drained=drained)


@router.post(
    "/maintenance/cleanup/run",
    summary="全平台数据清理（仅平台管理员）",
)
async def run_platform_cleanup(
    payload: CleanupRunRequest | None = None,
    user: CurrentUser = Depends(get_current_user),
) -> dict:
    """全平台批量清理入口：覆盖已停用项目，防止磁盘孤儿。"""
    _require_platform_admin(user)
    policy = RetentionPolicy.from_settings()
    policy.validate()
    result = await CleanupService(policy).run(
        dry_run=payload.dry_run if payload is not None else None,
        categories=payload.categories if payload is not None else None,
        operator=user.username,
        trigger="OPS",
        project_id=None,
    )
    return result.to_dict()


@router.get("/workers/health", summary="Worker 池健康摘要")
async def worker_health(
    user: CurrentUser = Depends(get_current_user),
    stage: str | None = Query(default=None),
) -> dict:
    _require_platform_admin(user)
    workers = await control_store.list_workers()
    if stage:
        target = stage.strip().upper()
        workers = [
            item for item in workers if str(item.get("stage") or "").upper() == target
        ]
    active = [item for item in workers if str(item.get("status")) == "ACTIVE"]
    in_flight = 0
    for item in workers:
        try:
            in_flight += int(item.get("in_flight") or 0)
        except (TypeError, ValueError):
            continue
    return {
        "online": len(active),
        "draining": sum(
            1 for item in workers if str(item.get("status")) == "DRAINING"
        ),
        "in_flight": in_flight,
        "versions": sorted({str(item.get("version")) for item in workers}),
    }
