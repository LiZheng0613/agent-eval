"""Cron 进程入口：定时派发、数据清理与孤儿租约回收（Redis 分布式锁防重）。"""

from __future__ import annotations

import asyncio
import contextlib
import uuid

from billing_qa.core.config import settings
from billing_qa.core.control_store import control_store
from billing_qa.core.event_bus import event_bus
from billing_qa.core.logging import get_logger, setup_logging
from billing_qa.db.rls import verify_rls_runtime_role
from billing_qa.db.session import dispose_engine, engine
from billing_qa.services.engine.queue import reclaim_orphans, reconcile_stale_retry_requests
from billing_qa.services.engine.schedule import schedule_dispatcher
from billing_qa.services.maintenance.dispatcher import cleanup_dispatcher

logger = get_logger(__name__)

ORPHAN_LOCK_NAME = "cron:orphan-reclaim"
ORPHAN_SCAN_INTERVAL_SECONDS = 30.0


async def _orphan_loop() -> None:
    """周期回收过期租约；Redis 锁保证多 cron 实例只有一个真正执行。"""
    while True:
        try:
            token = uuid.uuid4().hex
            acquired = await control_store.acquire_lock(
                ORPHAN_LOCK_NAME, token, max(60.0, ORPHAN_SCAN_INTERVAL_SECONDS * 3)
            )
            if acquired:
                try:
                    reclaimed = await reclaim_orphans(limit=200)
                    if reclaimed:
                        logger.warning("孤儿租约回收完成 count=%d", len(reclaimed))
                    # Worker 队列模式下 cron 不再接管单用例重试队列（P0-01），
                    # 僵死的 RUNNING 重试请求改由队列侧基于用例租约收口。
                    await reconcile_stale_retry_requests()
                finally:
                    await control_store.release_lock(ORPHAN_LOCK_NAME, token)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("孤儿租约回收失败，下个周期重试")
        await asyncio.sleep(ORPHAN_SCAN_INTERVAL_SECONDS)


async def main() -> int:
    setup_logging()
    logger.info("Cron 进程启动 version=%s", settings.app_version)
    orphan_task: asyncio.Task[None] | None = None
    try:
        await verify_rls_runtime_role(engine)
        await control_store.connect()
        await event_bus.start()
        if settings.schedule_dispatcher_enabled:
            await schedule_dispatcher.start()
        await cleanup_dispatcher.start()
        orphan_task = asyncio.create_task(_orphan_loop())
        while True:
            await asyncio.sleep(3600)
    except asyncio.CancelledError:
        return 0
    finally:
        if orphan_task is not None:
            orphan_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await orphan_task
        await cleanup_dispatcher.stop()
        await schedule_dispatcher.stop()
        await event_bus.stop()
        await control_store.close()
        await dispose_engine()
        logger.info("Cron 进程已退出")


if __name__ == "__main__":
    with contextlib.suppress(KeyboardInterrupt):
        raise SystemExit(asyncio.run(main()))
