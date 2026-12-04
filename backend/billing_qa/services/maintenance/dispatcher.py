"""数据清理后台定时任务。"""

from __future__ import annotations

import asyncio
from datetime import datetime

from sqlalchemy import select

from billing_qa.core.config import settings
from billing_qa.core.exceptions import ValidationError
from billing_qa.core.logging import get_logger
from billing_qa.core.schedule_time import compute_next_run
from billing_qa.db.base import now
from billing_qa.models.maintenance import MaintenanceRun
from billing_qa.services.maintenance.cleanup import CleanupService, normalize_categories
from billing_qa.services.maintenance.retention import RetentionPolicy

logger = get_logger(__name__)


def next_cleanup_at(reference: datetime | None = None) -> datetime:
    """计算下一次自动清理时刻（严格晚于当前时间）。"""
    return compute_next_run(
        schedule_type="DAILY",
        schedule_time=settings.cleanup_run_at,
        base=reference,
    )


class CleanupDispatcher:
    """每日定时清理调用链/执行记录/历史任务。

    默认 ``CLEANUP_ENABLED=true``，每天 ``CLEANUP_RUN_AT``（默认 03:00）自动
    触发一次；多实例部署下由 ``CleanupService`` 内的分布式锁保证只有一个
    实例真正执行。``CLEANUP_DRY_RUN`` 只控制首次是否实际删除，确认后可改为
    false，之后无需任何手工操作。

    同时承载手动触发的清理请求（P2-07）：接口写入 ``PENDING`` 运行记录后立即
    返回 202，由本调度器的后台协程异步消费并回写 ``COMPLETED / FAILED``。
    """

    def __init__(self) -> None:
        self._worker: asyncio.Task[None] | None = None
        self._manual_tasks: set[asyncio.Task[None]] = set()

    @property
    def running(self) -> bool:
        return self._worker is not None and not self._worker.done()

    async def start(self) -> None:
        if self.running or not settings.cleanup_enabled:
            return
        self._worker = asyncio.create_task(self._loop())
        # R2 FINAL-27：启动时对账僵死的 PENDING / RUNNING 清理记录（失败不阻塞启动）
        self._manual_tasks.add(asyncio.create_task(self._reconcile_stale()))
        mode = "dry-run" if settings.cleanup_dry_run else "真实清理"
        logger.info(
            "数据清理定时任务已启动：每天 %s 执行（%s）",
            settings.cleanup_run_at,
            mode,
        )

    @staticmethod
    async def _reconcile_stale() -> None:
        from billing_qa.services.maintenance.cleanup import reconcile_stale_maintenance_runs

        try:
            await reconcile_stale_maintenance_runs()
        except Exception:
            logger.exception("启动对账僵死清理记录失败，将在定时巡检中重试")

    async def stop(self) -> None:
        worker = self._worker
        self._worker = None
        if worker is not None:
            worker.cancel()
            await asyncio.gather(worker, return_exceptions=True)
        pending = list(self._manual_tasks)
        for task in pending:
            task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
        self._manual_tasks.clear()

    def submit_manual(
        self,
        run_id: int,
        *,
        project_id: int | None,
        owner_project_id: int,
        dry_run: bool,
        categories: set[str],
        operator: str | None,
        trigger: str,
    ) -> None:
        """把手动清理请求交给后台协程执行（不阻塞 HTTP 请求）。"""
        task = asyncio.create_task(
            self._run_manual(
                run_id,
                project_id=project_id,
                owner_project_id=owner_project_id,
                dry_run=dry_run,
                categories=categories,
                operator=operator,
                trigger=trigger,
            )
        )
        self._manual_tasks.add(task)
        task.add_done_callback(self._manual_tasks.discard)

    async def _run_manual(
        self,
        run_id: int,
        *,
        project_id: int | None,
        owner_project_id: int,
        dry_run: bool,
        categories: set[str],
        operator: str | None,
        trigger: str,
    ) -> None:
        try:
            result = await CleanupService(RetentionPolicy.from_settings()).run(
                dry_run=dry_run,
                categories=categories,
                operator=operator,
                trigger=trigger,
                project_id=project_id,
                # R2 FINAL-27：项目级清理原地接管预创建的 PENDING 记录，消除双记录
                existing_run_id=run_id if project_id is not None else None,
            )
        except asyncio.CancelledError:
            await _finish_pending_run(
                run_id, owner_project_id, status="FAILED", stats={}, error_message="数据清理任务被取消"
            )
            raise
        except Exception as exc:
            logger.exception("手动数据清理失败 run_id=%s", run_id)
            await _finish_pending_run(
                run_id, owner_project_id, status="FAILED", stats={}, error_message=str(exc)[:2000]
            )
            return
        await _finish_pending_run(
            run_id,
            owner_project_id,
            status="COMPLETED",
            stats=dict(result.stats),
            error_message=None,
        )

    async def tick(self) -> None:
        service = CleanupService()
        try:
            result = await service.run(trigger="SCHEDULE")
            logger.info(
                "定时数据清理完成 dry_run=%s stats=%s",
                result.dry_run,
                result.stats,
            )
        except Exception:
            logger.exception("定时数据清理失败")

    async def _loop(self) -> None:
        while True:
            try:
                next_at = next_cleanup_at()
                delay = max(1.0, (next_at - datetime.now()).total_seconds())
                logger.info("下一次数据清理时间：%s", next_at)
                await asyncio.sleep(delay)
                if settings.cleanup_enabled:
                    await self.tick()
                    await self._reconcile_stale()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("数据清理定时任务异常，60 秒后重试")
                await asyncio.sleep(60)


cleanup_dispatcher = CleanupDispatcher()


# ---------------------------------------------------------------------- #
# 手动触发清理：先落 PENDING 记录并立即返回，再由后台协程异步执行
# ---------------------------------------------------------------------- #
async def _fallback_project_id() -> int:
    """平台级清理（project_id=None）的请求记录需要一个归属项目：取第一个启用项目。"""
    from sqlalchemy import select

    from billing_qa.db.session import open_bypass_session
    from billing_qa.models.workspace import Project

    async with open_bypass_session() as db:
        project_id = await db.scalar(
            select(Project.id).where(Project.is_active.is_(True)).order_by(Project.id).limit(1)
        )
        if project_id is None:
            project_id = await db.scalar(select(Project.id).order_by(Project.id).limit(1))
    if project_id is None:
        raise ValidationError("没有任何项目可用于记录清理运行记录")
    return int(project_id)


async def create_pending_run(
    *,
    project_id: int | None,
    dry_run: bool,
    categories: set[str],
    operator: str | None,
    trigger: str,
) -> int:
    from billing_qa.db.session import open_bypass_session, open_scoped_session

    session_factory = (
        open_scoped_session(project_id) if project_id is not None else open_bypass_session()
    )
    async with session_factory as db:
        row = MaintenanceRun(
            project_id=project_id,
            job_name="data_cleanup",
            trigger_type=trigger,
            operator=operator,
            dry_run=dry_run,
            status="PENDING",
            categories=sorted(categories),
            stats={},
            started_at=now(),
        )
        db.add(row)
        await db.commit()
        return int(row.id)


async def _finish_pending_run(
    run_id: int,
    project_id: int | None,
    *,
    status: str,
    stats: dict[str, int],
    error_message: str | None,
) -> None:
    from billing_qa.db.session import open_bypass_session, open_scoped_session

    session_factory = (
        open_scoped_session(project_id) if project_id is not None else open_bypass_session()
    )
    try:
        async with session_factory as db:
            row = await db.get(MaintenanceRun, run_id)
            if row is None:
                return
            # R3 m-09：项目级手动清理已由 CleanupService 通过 existing_run_id 原地写入
            # 终态与真实 stats；dispatcher 只在记录仍处于 PENDING/RUNNING 时兜底收口，
            # 不得用聚合结果覆盖已落盘的明细统计。
            if str(row.status) not in {"PENDING", "RUNNING"}:
                return
            row.status = status
            row.stats = dict(stats)
            row.error_message = error_message
            row.finished_at = now()
            await db.commit()
    except Exception:
        logger.exception("回写清理请求状态失败 run_id=%s", run_id)


async def submit_manual_cleanup(
    *,
    dry_run: bool,
    categories: list[str] | set[str] | tuple[str, ...] | None,
    operator: str | None,
    trigger: str,
    project_id: int | None,
) -> int:
    """创建 PENDING 运行记录并交给后台协程执行；返回 run_id 供接口以 202 立即响应。"""
    selected = normalize_categories(categories)
    effective_dry_run = settings.cleanup_dry_run if dry_run is None else bool(dry_run)
    # maintenance_run 以项目为归属（NOT NULL）：平台级清理的请求记录挂到第一个启用项目
    owner_project_id = project_id if project_id is not None else await _fallback_project_id()
    run_id = await create_pending_run(
        project_id=owner_project_id,
        dry_run=effective_dry_run,
        categories=selected,
        operator=operator,
        trigger=trigger,
    )
    cleanup_dispatcher.submit_manual(
        run_id,
        project_id=project_id,
        owner_project_id=owner_project_id,
        dry_run=effective_dry_run,
        categories=selected,
        operator=operator,
        trigger=trigger,
    )
    return run_id
