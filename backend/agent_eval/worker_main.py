"""Worker 进程入口：用例级抢占、动态续租与「长耗时用例必达终态」软排空。

启动方式（同一镜像）：

    python -m agent_eval.worker_main

关键行为：
* 只从 ``execution_record.status='QUEUED'`` 中按项目/环境配额抢占；
* ``SIGTERM`` / ``SIGINT``（显式停机）或 ``SIGUSR1`` / Redis 注册表 ``DRAINING``
  （排空重启）时进入软排空；
* 软排空期间**绝不 cancel 在途用例**，等待其自然到达终态后退出。

排空退出码（P3-10，编排器 ``restart: on-failure`` 据此决定是否重新拉起）：
* ``0``：显式停机（SIGTERM / SIGINT）——编排器不再拉起该实例；
* ``75``（``WORKER_DRAIN_RESTART_EXIT_CODE``）：排空重启（SIGUSR1 / 运维 DRAINING）
  ——视为失败退出，编排器会重新拉起一个新实例，避免算力池被永久缩减。
"""

from __future__ import annotations

import asyncio
import signal
import socket
import uuid

from agent_eval.core.config import settings
from agent_eval.core.context import log_context
from agent_eval.core.control_store import control_store
from agent_eval.core.event_bus import event_bus
from agent_eval.core.logging import get_logger, setup_logging
from agent_eval.core.secret_masker import mask_url_credentials
from agent_eval.db.rls import verify_rls_runtime_role
from agent_eval.db.session import dispose_engine, engine
from agent_eval.services.engine.capacity import (
    capacity_pool_warning,
    resolve_worker_capacity,
)
from agent_eval.services.engine.queue import WorkerRunner, standalone_worker_requires_redis
from agent_eval.services.storage.trace_store import shutdown_write_executor

logger = get_logger(__name__)

#: 排空重启退出码（与 WorkerRunner 保持一致）
WORKER_DRAIN_RESTART_EXIT_CODE = 75
#: AUDIT-025：启动期 Redis 控制面不可用的 fail-closed 退出码（编排器 on-failure 重启）
WORKER_CONTROL_PLANE_UNAVAILABLE_EXIT_CODE = 70


def default_worker_id() -> str:
    """计算实例级唯一 Worker ID（ARCH-005 Fix-2）。

    即便显式配置静态 ``WORKER_ID=ae-worker-qa-1``，进程每次启动也附加唯一后缀
    ``#<6位hex>``，从根源杜绝「重启后同名容器冒充前世 Worker」续租旧代际租约。
    已带 ``#`` 的显式 ID 视为调用方自管启动标识，原样保留。
    """
    base = settings.worker_id.strip() or socket.gethostname()
    if "#" in base:
        return base
    return f"{base}#{uuid.uuid4().hex[:6]}"


async def ensure_control_plane(worker_id: str) -> int | None:
    """AUDIT-025：连接控制面并校验独立 Worker 的 fail-closed 前置条件。

    返回 ``None`` 表示可以继续启动；返回非零退出码表示应以该码退出交由编排器重启
    （独立 Worker 模式下 Redis 不可达时严禁降级为进程内槽位）。
    """
    await control_store.connect()
    if standalone_worker_requires_redis() and not control_store.using_redis:
        logger.error(
            "Worker 启动失败：Redis 控制面不可用（独立 Worker 模式不允许进程内降级）"
            " id=%s redis_url=%s",
            worker_id,
            mask_url_credentials(settings.redis_url),
        )
        return WORKER_CONTROL_PLANE_UNAVAILABLE_EXIT_CODE
    return None


async def main() -> int:
    setup_logging()
    worker_id = default_worker_id()
    capacity = resolve_worker_capacity()
    runner = WorkerRunner(
        worker_id=worker_id,
        stage_filter=settings.worker_stage_filter,
        max_concurrency=capacity.effective_capacity,
        effective_capacity=capacity.effective_capacity,
        capacity_source=capacity.capacity_source,
        memory_limit_mb=capacity.memory_limit_mb,
        per_case_memory_mb=capacity.per_case_memory_mb,
        db_pool_size=capacity.db_pool_size,
    )
    logger.info(
        "Worker 启动 id=%s stage=%s concurrency=%d version=%s "
        "effective_capacity=%d capacity_source=%s memory_limit_mb=%d "
        "headroom_mb=%d per_case_memory_mb=%d fd_limit=%d "
        "db_pool_size=%d db_max_overflow=%d trace_write_concurrency=%d "
        "llm_judge_max_concurrency=%d",
        worker_id,
        runner.stage_filter,
        runner.max_concurrency,
        settings.app_version,
        capacity.effective_capacity,
        capacity.capacity_source,
        capacity.memory_limit_mb,
        settings.worker_memory_headroom_mb,
        capacity.per_case_memory_mb,
        capacity.fd_limit,
        capacity.db_pool_size,
        capacity.db_max_overflow,
        settings.trace_write_concurrency,
        settings.llm_judge_max_concurrency,
    )
    pool_warning = capacity_pool_warning(capacity)
    if pool_warning:
        logger.warning(pool_warning)

    loop = asyncio.get_running_loop()

    def _request_drain(signame: str) -> None:
        # SIGUSR1 = 排空重启（退出码 75，on-failure 重新拉起）；其余为显式停机（退出码 0）
        reason = "restart" if signame == "SIGUSR1" else "stop"
        logger.info("Worker 收到 %s，进入并存软排空（%s）", signame, reason)
        runner.request_drain(reason)

    for signame in ("SIGTERM", "SIGINT", "SIGUSR1"):
        sig = getattr(signal, signame, None)
        if sig is None:
            continue
        try:
            loop.add_signal_handler(sig, _request_drain, signame)
        except (NotImplementedError, RuntimeError):
            # Windows / 非主线程：退化为默认信号行为。
            continue

    try:
        await verify_rls_runtime_role(engine)
        unavailable_exit = await ensure_control_plane(worker_id)
        if unavailable_exit is not None:
            return unavailable_exit
        await event_bus.start()
        with log_context(worker_id=worker_id):
            await runner.run()
        exit_code = int(runner.exit_code or 0)
        logger.info(
            "Worker %s 已排空并以 %d 退出（reason=%s）",
            worker_id,
            exit_code,
            runner.drain_reason,
        )
        return exit_code
    finally:
        await event_bus.stop()
        await control_store.close()
        shutdown_write_executor()
        await dispose_engine()


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
