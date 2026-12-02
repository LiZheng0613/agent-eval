"""Worker 进程入口：用例级抢占、动态续租与「长耗时用例必达终态」软排空。

启动方式（同一镜像）：

    python -m billing_qa.worker_main

关键行为：
* 只从 ``execution_record.status='QUEUED'`` 中按项目/环境配额抢占；
* ``SIGTERM`` / ``SIGUSR1`` 或 Redis 注册表状态被置为 ``DRAINING`` 时进入软排空；
* 软排空期间**绝不 cancel 在途用例**，等待其自然到达终态后以退出码 0 退出。
"""

from __future__ import annotations

import asyncio
import signal
import socket
import uuid

from billing_qa.core.config import settings
from billing_qa.core.control_store import control_store
from billing_qa.core.event_bus import event_bus
from billing_qa.core.logging import get_logger, setup_logging
from billing_qa.db.rls import verify_rls_runtime_role
from billing_qa.db.session import dispose_engine, engine
from billing_qa.services.engine.queue import WorkerRunner

logger = get_logger(__name__)


def default_worker_id() -> str:
    if settings.worker_id.strip():
        return settings.worker_id.strip()
    return f"{socket.gethostname()}-{uuid.uuid4().hex[:8]}"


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
        logger.info("Worker 收到 %s，进入并存软排空", signame)
        runner.request_drain()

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
        await runner.run()
        logger.info("Worker %s 已排空并以 0 退出", worker_id)
        return 0
    finally:
        await event_bus.stop()
        await control_store.close()
        await dispose_engine()


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
