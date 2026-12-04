"""Phase 3 运维接口：Worker 算力池状态与并存软排空。"""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel
from sqlalchemy import select

from billing_qa.core.authz import is_platform_admin
from billing_qa.core.audit import record_cleanup_audit
from billing_qa.core.config import settings
from billing_qa.core.context import CurrentUser
from billing_qa.core.permissions import PermissionCode
from billing_qa.core.control_store import control_store
from billing_qa.core.security import get_current_user
from billing_qa.db.session import open_bypass_session
from billing_qa.models.workspace import AgentDomain, Project
from billing_qa.schemas.maintenance import CleanupRunRequest
from billing_qa.services.maintenance.cleanup import normalize_categories
from billing_qa.services.maintenance.dispatcher import submit_manual_cleanup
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


def _require_ops_permission(user: CurrentUser, code: PermissionCode) -> None:
    """P3-06：Worker 运维接口改用已定义的 ops:* / maintenance:* 权限码，平台管理员直通。

    旧实现一律要求平台管理员，导致平台审计员等具备 OPS_WORKERS_READ 的角色访问 403。
    """
    if is_platform_admin(user):
        return
    if code.value not in user.permissions:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN, detail=f"需要权限 {code.value}"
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
    _require_ops_permission(user, PermissionCode.OPS_WORKERS_READ)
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
    _require_ops_permission(user, PermissionCode.MAINTENANCE_READ)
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
    _require_ops_permission(user, PermissionCode.OPS_WORKERS_DRAIN)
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
    _require_ops_permission(user, PermissionCode.OPS_WORKERS_DRAIN)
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
    status_code=status.HTTP_202_ACCEPTED,
)
async def run_platform_cleanup(
    payload: CleanupRunRequest | None = None,
    user: CurrentUser = Depends(get_current_user),
) -> dict:
    """全平台批量清理入口：覆盖已停用项目，防止磁盘孤儿。

    P2-07：写入 PENDING 运行记录后立即返回 202，由后台协程异步执行。
    """
    _require_ops_permission(user, PermissionCode.MAINTENANCE_WRITE)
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
        path="/ops/cleanup/run",
    )
    return {
        "run_id": run_id,
        "status": "PENDING",
        "message": "清理请求已受理，正在后台执行，请稍后通过 /maintenance/runs 查看结果",
    }


@router.get("/health", summary="平台组件健康详情（需鉴权）")
async def platform_health(
    user: CurrentUser = Depends(get_current_user),
) -> dict:
    """P3-07：公开 /health 仅返回 status，内部组件详情移到此处。"""
    _require_ops_permission(user, PermissionCode.MAINTENANCE_READ)
    from sqlalchemy import text

    import logging

    from billing_qa.core.config import settings as app_settings
    from billing_qa.core.logging import get_logger
    from billing_qa.db.session import SessionLocal

    db_ok = True
    db_error: str | None = None
    try:
        async with SessionLocal() as db:
            await db.execute(text("SELECT 1"))
    except Exception as exc:
        db_ok = False
        db_error = f"{type(exc).__name__}"
    redis_ok = await control_store.ping()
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
        "logger": logging.getLevelName(get_logger("billing_qa").level),
    }


@router.get("/workers/health", summary="Worker 池健康摘要")
async def worker_health(
    user: CurrentUser = Depends(get_current_user),
    stage: str | None = Query(default=None),
) -> dict:
    _require_ops_permission(user, PermissionCode.OPS_WORKERS_READ)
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
