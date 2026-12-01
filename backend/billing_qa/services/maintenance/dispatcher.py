"""数据清理后台定时任务。"""

from __future__ import annotations

import asyncio
from datetime import datetime

from billing_qa.core.config import settings
from billing_qa.core.logging import get_logger
from billing_qa.core.schedule_time import compute_next_run
from billing_qa.services.maintenance.cleanup import CleanupService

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
    """

    def __init__(self) -> None:
        self._worker: asyncio.Task[None] | None = None

    @property
    def running(self) -> bool:
        return self._worker is not None and not self._worker.done()

    async def start(self) -> None:
        if self.running or not settings.cleanup_enabled:
            return
        self._worker = asyncio.create_task(self._loop())
        mode = "dry-run" if settings.cleanup_dry_run else "真实清理"
        logger.info(
            "数据清理定时任务已启动：每天 %s 执行（%s）",
            settings.cleanup_run_at,
            mode,
        )

    async def stop(self) -> None:
        worker = self._worker
        self._worker = None
        if worker is None:
            return
        worker.cancel()
        await asyncio.gather(worker, return_exceptions=True)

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
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("数据清理定时任务异常，60 秒后重试")
                await asyncio.sleep(60)


cleanup_dispatcher = CleanupDispatcher()
