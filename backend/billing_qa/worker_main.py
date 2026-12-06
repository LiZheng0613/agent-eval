"""Worker 进程入口：用例级抢占、动态续租与「长耗时用例必达终态」软排空。

启动方式（同一镜像）：

    python -m billing_qa.worker_main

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

from billing_qa.core.config import settings
from billing_qa.core.context import log_context
from billing_qa.core.control_store import control_store
from billing_qa.core.event_bus import event_bus
from billing_qa.core.logging import get_logger, setup_logging
from billing_qa.db.rls import verify_rls_runtime_role
from billing_qa.db.session import dispose_engine, engine
from billing_qa.services.engine.queue import WorkerRunner

logger = get_logger(__name__)

#: 排空重启退出码（与 WorkerRunner 保持一致）
WORKER_DRAIN_RESTART_EXIT_CODE = 75


def default_worker_id() -> str:
    """计算实例级唯一 Worker ID（ARCH-005 Fix-2）。

    即便显式配置静态 ``WORKER_ID=bqb-worker-qa-1``，进程每次启动也附加唯一后缀
    ``#<6位hex>``，从根源杜绝「重启后同名容器冒充前世 Worker」续租旧代际租约。
    已带 ``#`` 的显式 ID 视为调用方自管启动标识，原样保留。
    """
    base = settings.worker_id.strip() or socket.gethostname()
    if "#" in base:
        return base
    return f"{base}#{uuid.uuid4().hex[:6]}"


async def main() -> int:
    setup_logging()
    worker_id = default_worker_id()
    runner = WorkerRunner(
        worker_id=worker_id,
        stage_filter=settings.worker_stage_filter,
        max_concurrency=settings.worker_max_concurrency,
    )
    logger.info(
        "Worker 启动 id=%s stage=%s concurrency=%d version=%s",
        worker_id,
        runner.stage_filter,
        runner.max_concurrency,
        settings.app_version,
    )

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
        await control_store.connect()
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
        await dispose_engine()


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
