"""Cron 进程入口：定时派发、数据清理与孤儿租约回收（Redis 分布式锁防重）。"""

from __future__ import annotations

import asyncio
import contextlib
import signal
import uuid

from billing_qa.core.config import settings
from billing_qa.core.control_store import control_store
from billing_qa.core.event_bus import event_bus
from billing_qa.core.logging import get_logger, setup_logging
from billing_qa.db.rls import verify_rls_runtime_role
from billing_qa.db.session import dispose_engine, engine
from billing_qa.services.engine.queue import reclaim_orphans, reconcile_stale_retry_requests
from billing_qa.services.engine.schedule import schedule_dispatcher
from billing_qa.services.maintenance.cleanup import reconcile_stale_maintenance_runs
from billing_qa.services.maintenance.dispatcher import cleanup_dispatcher

logger = get_logger(__name__)

ORPHAN_LOCK_NAME = "cron:orphan-reclaim"
ORPHAN_SCAN_INTERVAL_SECONDS = 30.0


async def _orphan_loop(stop_event: asyncio.Event) -> None:
    """周期回收过期租约；Redis 锁保证多 cron 实例只有一个真正执行。

    收到停机信号后在当前轮次结束后退出，并在 ``finally`` 中释放 Redis 锁。
    """
    while not stop_event.is_set():
        token = uuid.uuid4().hex
        acquired = False
        try:
            acquired = await control_store.acquire_lock(
                ORPHAN_LOCK_NAME, token, max(60.0, ORPHAN_SCAN_INTERVAL_SECONDS * 3)
            )
            if acquired:
                reclaimed = await reclaim_orphans(limit=200)
                if reclaimed:
                    logger.warning("孤儿租约回收完成 count=%d", len(reclaimed))
                # Worker 队列模式下 cron 不再接管单用例重试队列（P0-01），
                # 僵死的 RUNNING 重试请求改由队列侧基于用例租约收口。
                await reconcile_stale_retry_requests()
                # R2 FINAL-27：收口进程异常中断遗留的 PENDING / RUNNING 数据清理记录
                await reconcile_stale_maintenance_runs()
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("孤儿租约回收失败，下个周期重试")
        finally:
            if acquired:
                with contextlib.suppress(Exception):
                    await control_store.release_lock(ORPHAN_LOCK_NAME, token)
        # 可被停机信号打断的休眠
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(stop_event.wait(), timeout=ORPHAN_SCAN_INTERVAL_SECONDS)


def _install_signal_handlers(stop_event: asyncio.Event) -> None:
    """P2-08：SIGTERM / SIGINT 触发优雅停机（容器 stop 默认发送 SIGTERM）。"""

    def _handler(signum: int) -> None:
        logger.info("Cron 进程收到信号 %s，准备优雅停机", signum)
        stop_event.set()

    loop = asyncio.get_running_loop()
    for signum in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(signum, _handler, signum)
        except (NotImplementedError, AttributeError, RuntimeError):
            # Windows ProactorEventLoop 不支持 add_signal_handler：退回标准 signal.signal
            with contextlib.suppress(ValueError, OSError):

                def _sync_handler(received: int, *_: object) -> None:
                    loop.call_soon_threadsafe(_handler, received)

                signal.signal(signum, _sync_handler)


async def main() -> int:
    setup_logging()
    logger.info("Cron 进程启动 version=%s", settings.app_version)
    stop_event = asyncio.Event()
    orphan_task: asyncio.Task[None] | None = None
    exit_code = 0
    _install_signal_handlers(stop_event)
    try:
        await verify_rls_runtime_role(engine)
        await control_store.connect()
        await event_bus.start()
        if settings.schedule_dispatcher_enabled:
            await schedule_dispatcher.start()
        await cleanup_dispatcher.start()
        orphan_task = asyncio.create_task(_orphan_loop(stop_event))
        # 停机信号、后台任务意外退出都会唤醒主循环
        stop_waiter = asyncio.create_task(stop_event.wait())
        # orphan_task 本身已是 Task，直接参与等待；再次 create_task 会抛 TypeError。
        orphan_exit = orphan_task
        try:
            await asyncio.wait({stop_waiter, orphan_exit}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            stop_waiter.cancel()
            orphan_exit.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await asyncio.gather(stop_waiter, orphan_exit, return_exceptions=True)
        if not stop_event.is_set() and orphan_task.done() and orphan_task.exception():
            exit_code = 1
    except asyncio.CancelledError:
        logger.info("Cron 主循环被取消，执行优雅停机")
    except Exception:
        logger.exception("Cron 进程异常退出")
        exit_code = 1
    finally:
        # 等待当前轮次调度/清理完成并释放 Redis 锁后再退出
        if orphan_task is not None and not orphan_task.done():
            orphan_task.cancel()
        if orphan_task is not None:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await orphan_task
        await cleanup_dispatcher.stop()
        await schedule_dispatcher.stop()
        await event_bus.stop()
        await control_store.close()
        await dispose_engine()
        logger.info("Cron 进程已退出 code=%s", exit_code)
    return exit_code


if __name__ == "__main__":
    with contextlib.suppress(KeyboardInterrupt):
        raise SystemExit(asyncio.run(main()))
