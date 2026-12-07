"""Phase 3 运维接口：Worker 算力池状态与并存软排空。"""

from __future__ import annotations

import asyncio
import uuid

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel, Field
from sqlalchemy import select

from agent_eval.core.audit import record_cleanup_audit, write_audit
from agent_eval.core.authz import require_platform_permission
from agent_eval.core.config import settings
from agent_eval.core.context import CurrentUser
from agent_eval.core.control_store import control_store
from agent_eval.core.exceptions import ConflictError
from agent_eval.core.logging import active_log_paths, resolve_log_service_name
from agent_eval.db.session import open_bypass_session
from agent_eval.models.workspace import AgentDomain, Project
from agent_eval.schemas.maintenance import CleanupRunRequest
from agent_eval.services.maintenance.cleanup import normalize_categories
from agent_eval.services.maintenance.dispatcher import submit_manual_cleanup
from agent_eval.services.maintenance.log_cleanup import (
    LOG_CLEANUP_LOCK_NAME,
    LogCleanupService,
)
from agent_eval.services.maintenance.retention import RetentionPolicy
from agent_eval.services.storage.trace_store import TraceStorageError, trace_store

router = APIRouter(prefix="/ops", tags=["运维"])


class DrainOldRequest(BaseModel):
    keep_version: str


class DrainResponse(BaseModel):
    worker_id: str
    status: str


class DrainOldResponse(BaseModel):
    keep_version: str
    drained: list[str]


class LogCleanupRequest(BaseModel):
    dry_run: bool = False
    retention_days: int | None = Field(default=None, ge=1)
    compress_after_days: int | None = Field(default=None, ge=0)
    max_total_mb: int | None = Field(default=None, ge=0)


def _worker_out(raw: dict[str, str]) -> dict:
    def _int(value: object) -> int:
        try:
            return int(value)  # type: ignore[arg-type]
        except (TypeError, ValueError):
            return 0

    def _float(value: object) -> float:
        try:
            return float(value)  # type: ignore[arg-type]
        except (TypeError, ValueError):
            return 0.0

    return {
        "worker_id": raw.get("worker_id"),
        "status": raw.get("status", "UNKNOWN"),
        "stage": raw.get("stage"),
        "version": raw.get("version"),
        "in_flight": _int(raw.get("in_flight")),
        "started_at": raw.get("started_at"),
        "heartbeat_at": raw.get("heartbeat_at"),
        "status_changed_at": raw.get("status_changed_at"),
        # ARCH-005 §7.2：队列健康度观测（写放大收敛 / 故障接管 / 槽位丢失）
        "claim_success_total": _int(raw.get("claim_success_total")),
        "claim_rollback_total": _int(raw.get("claim_rollback_total")),
        "reclaim_takeover_total": _int(raw.get("reclaim_takeover_total")),
        "slot_loss_events": _int(raw.get("slot_loss_events")),
        # ARCH-008 §4.6：容量推导来源与 Trace 写入观测。
        "max_concurrency": _int(raw.get("max_concurrency")),
        "effective_capacity": _int(raw.get("effective_capacity")),
        "capacity_source": raw.get("capacity_source") or "unknown",
        "memory_limit_mb": _int(raw.get("memory_limit_mb")),
        "per_case_memory_mb": _int(raw.get("per_case_memory_mb")),
        "db_pool_size": _int(raw.get("db_pool_size")),
        "trace_write_concurrency": _int(raw.get("trace_write_concurrency")),
        "trace_write_inflight": _int(raw.get("trace_write_inflight")),
        "trace_write_wait_ms_avg": _float(raw.get("trace_write_wait_ms_avg")),
        "trace_write_total": _int(raw.get("trace_write_total")),
    }


@router.get("/workers", summary="Worker 算力池实时状态")
async def list_workers(
    user: CurrentUser = Depends(require_platform_permission("ops:workers:read")),
) -> dict:
    workers = [_worker_out(item) for item in await control_store.list_workers()]
    workers.sort(key=lambda item: (str(item.get("stage") or ""), item["worker_id"] or ""))
    active = [item for item in workers if item["status"] == "ACTIVE"]
    return {
        "items": workers,
        "online": len(active),
        "draining": sum(1 for item in workers if item["status"] == "DRAINING"),
        # ARCH-008：按在线 ACTIVE Worker 统计平台总容量与总在途。
        "total_capacity": sum(int(item.get("effective_capacity") or 0) for item in active),
        "total_in_flight": sum(int(item.get("in_flight") or 0) for item in active),
        "app_version": settings.app_version,
    }


@router.get("/storage-summary", summary="按业务域 + 团队统计 Trace 磁盘占用")
async def storage_summary(
    user: CurrentUser = Depends(require_platform_permission("ops:platform:read")),
) -> dict:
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
    user: CurrentUser = Depends(require_platform_permission("ops:workers:drain")),
) -> DrainResponse:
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
    user: CurrentUser = Depends(require_platform_permission("ops:workers:drain")),
) -> DrainOldResponse:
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
    summary="全平台数据清理（仅平台级 ops:cleanup 权限）",
    status_code=status.HTTP_202_ACCEPTED,
)
async def run_platform_cleanup(
    payload: CleanupRunRequest | None = None,
    user: CurrentUser = Depends(require_platform_permission("ops:cleanup")),
) -> dict:
    """全平台批量清理入口：覆盖已停用项目，防止磁盘孤儿。

    P2-07：写入 PENDING 运行记录后立即返回 202，由后台协程异步执行。
    ARCH-001 §5.2：项目成员即使持 maintenance:write 并携带 X-Project-Id 也无法穿透。
    """
    policy = RetentionPolicy.from_settings()
    policy.validate()
    run_id = await submit_manual_cleanup(
        dry_run=payload.dry_run if payload is not None else None,
        categories=payload.categories if payload is not None else None,
        operator=user.username,
        trigger="OPS",
        project_id=None,
    )
    # R2 FINAL-28：全平台清理写详尽审计（scope=platform）
    await record_cleanup_audit(
        actor_id=user.id,
        actor_username=user.username,
        project_id=None,
        scope="platform",
        run_id=run_id,
        dry_run=(
            settings.cleanup_dry_run
            if payload is None or payload.dry_run is None
            else bool(payload.dry_run)
        ),
        categories=normalize_categories(payload.categories if payload is not None else None),
        trigger="OPS",
        # 与实际路由一致（审计中间件规则同样匹配 /ops/maintenance/cleanup/run）
        path="/ops/maintenance/cleanup/run",
    )
    return {
        "run_id": run_id,
        "status": "PENDING",
        "message": "清理请求已受理，正在后台执行，请稍后通过 /maintenance/runs 查看结果",
    }


@router.get("/health", summary="平台组件健康详情（需鉴权）")
async def platform_health(
    user: CurrentUser = Depends(require_platform_permission("ops:platform:read")),
) -> dict:
    """P3-07：公开 /health 仅返回 status，内部组件详情移到此处。"""
    import logging

    from sqlalchemy import text

    from agent_eval.core.cache import read_cache
    from agent_eval.core.config import settings as app_settings
    from agent_eval.core.event_bus import event_bus
    from agent_eval.core.logging import get_logger
    from agent_eval.db.session import SessionLocal

    db_ok = True
    db_error: str | None = None
    try:
        async with SessionLocal() as db:
            await db.execute(text("SELECT 1"))
    except Exception as exc:
        db_ok = False
        db_error = f"{type(exc).__name__}"
    redis_ok = await control_store.ping()
    log_paths = active_log_paths()
    return {
        "status": "ok" if db_ok else "degraded",
        "app": app_settings.app_name,
        "version": app_settings.app_version,
        "env": app_settings.app_env,
        "role": app_settings.app_role,
        "db": "up" if db_ok else "down",
        "db_error": db_error,
        "redis": "up" if redis_ok else "fallback",
        "redis_mode": "redis" if control_store.using_redis else "local",
        "inline_worker": app_settings.inline_worker_enabled,
        "logger": logging.getLevelName(get_logger("agent_eval").level),
        "log_dir": app_settings.log_dir,
        "log_service": resolve_log_service_name(),
        "log_level": app_settings.log_level,
        "log_files": len(log_paths),
        "active_log_paths": log_paths,
        "event_bus": {"remote_enabled": event_bus.remote_enabled},
        "cache": read_cache.stats_snapshot(),
    }


@router.get("/logs/stats", summary="统一日志目录统计（仅平台级 ops:platform:read）")
async def log_stats(
    user: CurrentUser = Depends(require_platform_permission("ops:platform:read")),
) -> dict:
    stats = await asyncio.to_thread(LogCleanupService().collect_stats)
    stats["active_log_paths"] = active_log_paths()
    return stats


@router.post("/logs/cleanup", summary="手动触发日志清理（仅平台级 ops:cleanup）")
async def cleanup_logs(
    payload: LogCleanupRequest | None = None,
    user: CurrentUser = Depends(require_platform_permission("ops:cleanup")),
) -> dict:
    request = payload or LogCleanupRequest()
    service = LogCleanupService()
    token = uuid.uuid4().hex
    acquired = await control_store.acquire_lock(
        LOG_CLEANUP_LOCK_NAME,
        token,
        max(60.0, float(settings.log_cleanup_interval_seconds) * 3),
    )
    if not acquired:
        raise ConflictError("日志清理任务正在执行，请稍后重试")
    try:
        report = await asyncio.to_thread(
            service.run,
            dry_run=request.dry_run,
            retention_days=request.retention_days,
            compress_after_days=request.compress_after_days,
            max_total_mb=request.max_total_mb,
        )
    finally:
        await control_store.release_lock(LOG_CLEANUP_LOCK_NAME, token)
    result = report.to_dict()
    async with open_bypass_session() as db:
        write_audit(
            db,
            project_id=None,
            user=user,
            action="ops.logs.cleanup",
            resource="log",
            resource_id=service.log_dir,
            detail=result,
            method="POST",
            path="/ops/logs/cleanup",
        )
        await db.commit()
    return result


@router.get("/workers/health", summary="Worker 池健康摘要")
async def worker_health(
    user: CurrentUser = Depends(require_platform_permission("ops:workers:read")),
    stage: str | None = Query(default=None),
) -> dict:
    workers = await control_store.list_workers()
    if stage:
        target = stage.strip().upper()
        workers = [
            item for item in workers if str(item.get("stage") or "").upper() == target
        ]
    active = [item for item in workers if str(item.get("status")) == "ACTIVE"]
    in_flight = 0
    total_capacity = 0
    for item in workers:
        try:
            in_flight += int(item.get("in_flight") or 0)
        except (TypeError, ValueError):
            continue
        if str(item.get("status")) == "ACTIVE":
            try:
                total_capacity += int(item.get("effective_capacity") or 0)
            except (TypeError, ValueError):
                continue
    return {
        "online": len(active),
        "draining": sum(
            1 for item in workers if str(item.get("status")) == "DRAINING"
        ),
        "in_flight": in_flight,
        "total_capacity": total_capacity,
        "versions": sorted({str(item.get("version")) for item in workers}),
    }
