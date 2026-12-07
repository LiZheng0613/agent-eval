"""Cron 进程入口：定时派发、数据清理与孤儿租约回收（Redis 分布式锁防重）。"""

from __future__ import annotations

import asyncio
import contextlib
import signal
import uuid
from datetime import datetime, timedelta

from agent_eval.core.config import settings
from agent_eval.core.context import log_context
from agent_eval.core.control_store import control_store
from agent_eval.core.event_bus import event_bus
from agent_eval.core.logging import get_logger, setup_logging
from agent_eval.db.rls import verify_rls_runtime_role
from agent_eval.db.session import dispose_engine, engine
from agent_eval.services.engine.queue import reclaim_orphans, reconcile_stale_retry_requests
from agent_eval.services.engine.schedule import schedule_dispatcher
from agent_eval.services.maintenance.cleanup import reconcile_stale_maintenance_runs
from agent_eval.services.maintenance.dispatcher import cleanup_dispatcher
from agent_eval.services.maintenance.log_cleanup import (
    LOG_CLEANUP_LOCK_NAME,
    LogCleanupService,
)
from agent_eval.services.notifications.dispatcher import (
    dispatch_pending_events,
    notification_lock_ttl_seconds,
    run_outbox_once,
    sweep_realtime_deliveries,
)
from agent_eval.services.storage.trace_store import shutdown_write_executor
from agent_eval.services.telemetry.scheduler import (
    backfill_lock_ttl_seconds,
    run_telemetry_backfill,
)

logger = get_logger(__name__)

ORPHAN_LOCK_NAME = "cron:orphan-reclaim"
ORPHAN_SCAN_INTERVAL_SECONDS = 30.0
TELEMETRY_LOCK_NAME = "cron:telemetry-backfill"
NOTIFICATION_LOCK_NAME = "cron:notification-delivery"
NOTIFICATION_SCAN_INTERVAL_SECONDS = 5.0
APPROVAL_EXPIRY_LOCK_NAME = "cron:approval-expiry"


async def _orphan_loop(stop_event: asyncio.Event) -> None:
    """周期回收过期租约；Redis 锁保证多 cron 实例只有一个真正执行。

    收到停机信号后在当前轮次结束后退出，并在 ``finally`` 中释放 Redis 锁。
    """
    while not stop_event.is_set():
        token = uuid.uuid4().hex
        acquired = False
        with log_context(worker_id="cron", request_id=f"orphan-{token[:8]}"):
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


async def _telemetry_backfill_loop(stop_event: asyncio.Event) -> None:
    """ARCH-006 阶段 B：秒级扫描到期 PENDING/PARTIAL 并退避回填。

    Redis 锁保证多 cron 实例只有一个真正执行；单条异常在调度器内部捕获，
    绝不中断本循环。
    """
    interval = max(1.0, float(settings.telemetry_backfill_interval_seconds))
    # P2-1：锁 TTL 覆盖单批最坏耗时，并把实际处理截止提前 10s，保证释放前收敛。
    lock_ttl = backfill_lock_ttl_seconds()
    while not stop_event.is_set():
        token = uuid.uuid4().hex
        acquired = False
        with log_context(worker_id="cron", request_id=f"telemetry-{token[:8]}"):
            try:
                acquired = await control_store.acquire_lock(
                    TELEMETRY_LOCK_NAME, token, lock_ttl
                )
                if acquired:
                    margin = max(
                        10.0, float(settings.telemetry_async_timeout_seconds) + 5.0
                    )
                    deadline = datetime.now() + timedelta(
                        seconds=max(1.0, lock_ttl - margin)
                    )
                    processed = await run_telemetry_backfill(deadline=deadline)
                    if processed:
                        logger.info("外部调用链异步回填完成 count=%d", processed)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("外部调用链异步回填失败，下个周期重试")
            finally:
                if acquired:
                    with contextlib.suppress(Exception):
                        await control_store.release_lock(TELEMETRY_LOCK_NAME, token)
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(stop_event.wait(), timeout=interval)


async def _notification_delivery_loop(stop_event: asyncio.Event) -> None:
    """ARCH-007：扫描未展开事件与到期 EXTERNAL Outbox，指数退避投递。

    Redis 分布式锁保证多 cron 实例只有一个真正执行；单条失败在 dispatcher
    内部收口为 FAILED / DEAD，绝不让异常中断本循环。
    """
    interval = max(1.0, NOTIFICATION_SCAN_INTERVAL_SECONDS)
    # P1-08：锁 TTL 覆盖单批最坏耗时（50 × 15s），并把处理截止提前 30s，
    # 保证锁释放前单轮收敛，避免第二个 cron 副本在 60s 后重入重复外发。
    lock_ttl = notification_lock_ttl_seconds(50)
    while not stop_event.is_set():
        token = uuid.uuid4().hex
        acquired = False
        with log_context(worker_id="cron", request_id=f"notify-{token[:8]}"):
            try:
                acquired = await control_store.acquire_lock(
                    NOTIFICATION_LOCK_NAME, token, lock_ttl
                )
                if acquired:
                    deadline = datetime.now() + timedelta(
                        seconds=max(1.0, lock_ttl - 30.0)
                    )

                    async def _renew_notification_lock(
                        lock_token: str = token,
                    ) -> bool:
                        return await control_store.renew_lock(
                            NOTIFICATION_LOCK_NAME, lock_token, lock_ttl
                        )

                    expanded = await dispatch_pending_events(
                        limit=100, deadline=deadline
                    )
                    ws_sent = await sweep_realtime_deliveries(
                        limit=50, deadline=deadline
                    )
                    sent = await run_outbox_once(
                        limit=50,
                        deadline=deadline,
                        renew=_renew_notification_lock,
                    )
                    if expanded or ws_sent or sent:
                        logger.info(
                            "通知事件分发完成 expanded=%d ws_sent=%d external_sent=%d",
                            expanded,
                            ws_sent,
                            sent,
                        )
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("通知分发循环失败，下个周期重试")
            finally:
                if acquired:
                    with contextlib.suppress(Exception):
                        await control_store.release_lock(NOTIFICATION_LOCK_NAME, token)
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(stop_event.wait(), timeout=interval)


async def _approval_expiry_loop(stop_event: asyncio.Event) -> None:
    """ARCH-009 §4.3：每 5 分钟批量扫描超时 PENDING 审批单并置 EXPIRED。"""
    from agent_eval.services.approvals import ApprovalService

    interval = max(30.0, float(settings.approval_expiry_interval_seconds))
    while not stop_event.is_set():
        token = uuid.uuid4().hex
        acquired = False
        with log_context(worker_id="cron", request_id=f"approval-{token[:8]}"):
            try:
                acquired = await control_store.acquire_lock(
                    APPROVAL_EXPIRY_LOCK_NAME, token, max(60.0, interval * 3)
                )
                if acquired:
                    expired = await ApprovalService().expire_overdue(limit=200)
                    if expired:
                        logger.info("审批单超时过期完成 count=%d", expired)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("审批单过期扫描失败，下个周期重试")
            finally:
                if acquired:
                    with contextlib.suppress(Exception):
                        await control_store.release_lock(APPROVAL_EXPIRY_LOCK_NAME, token)
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(stop_event.wait(), timeout=interval)


async def _log_cleanup_loop(stop_event: asyncio.Event) -> None:
    """按 ``LOG_CLEANUP_INTERVAL_SECONDS`` 持 Redis 锁执行日志压缩/过期淘汰。

    每轮使用独立短 ``request_id``（``logclean-xxxx``），便于把一次清理的
    压缩/删除统计与异常堆栈串起来。Redis 锁保证多 cron 实例只有一个执行。
    """
    interval = max(1.0, float(settings.log_cleanup_interval_seconds))
    while not stop_event.is_set():
        token = uuid.uuid4().hex
        acquired = False
        try:
            with log_context(
                worker_id="cron", request_id=f"logclean-{token[:8]}"
            ):
                acquired = await control_store.acquire_lock(
                    LOG_CLEANUP_LOCK_NAME, token, max(60.0, interval * 3)
                )
                if acquired:
                    report = await asyncio.to_thread(LogCleanupService().run)
                    if (
                        report.compressed_files
                        or report.deleted_files
                        or report.rotated_static_files
                    ):
                        logger.info(
                            "日志清理完成 compressed=%d deleted=%d rotated=%d "
                            "freed_bytes=%d",
                            report.compressed_files,
                            report.deleted_files,
                            report.rotated_static_files,
                            report.deleted_bytes,
                        )
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("日志清理失败，下个周期重试")
        finally:
            if acquired:
                with contextlib.suppress(Exception):
                    await control_store.release_lock(LOG_CLEANUP_LOCK_NAME, token)
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(stop_event.wait(), timeout=interval)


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
    """进程入口：绑定 cron worker 上下文后运行主循环。"""
    setup_logging()
    with log_context(worker_id="cron"):
        return await _cron_main()


async def _cron_main() -> int:
    logger.info("Cron 进程启动 version=%s", settings.app_version)
    stop_event = asyncio.Event()
    orphan_task: asyncio.Task[None] | None = None
    telemetry_task: asyncio.Task[None] | None = None
    notification_task: asyncio.Task[None] | None = None
    log_cleanup_task: asyncio.Task[None] | None = None
    approval_task: asyncio.Task[None] | None = None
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
        telemetry_task = asyncio.create_task(_telemetry_backfill_loop(stop_event))
        notification_task = asyncio.create_task(_notification_delivery_loop(stop_event))
        approval_task = asyncio.create_task(_approval_expiry_loop(stop_event))
        if settings.log_cleanup_enabled:
            log_cleanup_task = asyncio.create_task(_log_cleanup_loop(stop_event))
        # 停机信号、后台任务意外退出都会唤醒主循环
        stop_waiter = asyncio.create_task(stop_event.wait())
        # orphan_task 本身已是 Task，直接参与等待；再次 create_task 会抛 TypeError。
        orphan_exit = orphan_task
        telemetry_exit = telemetry_task
        notification_exit = notification_task
        approval_exit = approval_task
        waiters: set[asyncio.Task[None]] = {
            stop_waiter,
            orphan_exit,
            telemetry_exit,
            notification_exit,
            approval_exit,
        }
        if log_cleanup_task is not None:
            waiters.add(log_cleanup_task)
        try:
            await asyncio.wait(waiters, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for task in waiters:
                task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await asyncio.gather(*waiters, return_exceptions=True)
        if not stop_event.is_set() and orphan_task.done() and orphan_task.exception():
            exit_code = 1
        if (
            not stop_event.is_set()
            and telemetry_task.done()
            and telemetry_task.exception()
        ):
            exit_code = 1
        if (
            not stop_event.is_set()
            and notification_task.done()
            and notification_task.exception()
        ):
            exit_code = 1
        if (
            not stop_event.is_set()
            and approval_task.done()
            and approval_task.exception()
        ):
            exit_code = 1
        if (
            not stop_event.is_set()
            and log_cleanup_task is not None
            and log_cleanup_task.done()
            and log_cleanup_task.exception()
        ):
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
        if telemetry_task is not None:
            if not telemetry_task.done():
                telemetry_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await telemetry_task
        if notification_task is not None:
            if not notification_task.done():
                notification_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await notification_task
        if approval_task is not None:
            if not approval_task.done():
                approval_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await approval_task
        if log_cleanup_task is not None:
            if not log_cleanup_task.done():
                log_cleanup_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await log_cleanup_task
        await cleanup_dispatcher.stop()
        await schedule_dispatcher.stop()
        await event_bus.stop()
        await control_store.close()
        shutdown_write_executor()
        await dispose_engine()
        logger.info("Cron 进程已退出 code=%s", exit_code)
    return exit_code


if __name__ == "__main__":
    with contextlib.suppress(KeyboardInterrupt):
        raise SystemExit(asyncio.run(main()))
