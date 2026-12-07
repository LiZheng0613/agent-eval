"""Provider 调用层并发槽位（ARCH-008 §4.5）。

槽位只在真正调用外部遥测底座期间持有，且跨环境共享；TTL 按本次调用实际
超时推导，避免长回填在调用尚未结束时槽位提前过期。
"""

from __future__ import annotations

import asyncio
import random
import time
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from agent_eval.core.control_store import ControlStoreError, control_store
from agent_eval.core.logging import get_logger

logger = get_logger(__name__)


def build_holder(prefix: str, execution_id: int | None = None, attempt: int = 0) -> str:
    """生成全局唯一 holder（跨 Worker / Cron 不冲突）。"""
    return (
        f"{prefix}:{execution_id if execution_id is not None else 0}:"
        f"{attempt}:{uuid.uuid4().hex[:8]}"
    )


async def _incr_metric(name: str, amount: float = 1.0) -> None:
    try:
        await control_store.incr_metric(name, amount)
    except Exception:  # 指标失败绝不能影响主流程
        logger.debug("provider_slot 指标写入失败 name=%s", name, exc_info=True)


@asynccontextmanager
async def provider_slot(
    provider_id: int,
    limit: int,
    holder: str,
    *,
    timeout_seconds: float,
    wait_seconds: float = 0.0,
) -> AsyncIterator[bool]:
    """借出 Provider 调用槽位；拿不到时 yield ``False``（不抛异常）。

    ``wait_seconds > 0`` 时带抖动短轮询等待；无论成功与否，退出时都会在
    ``finally`` 中无条件归还原槽位（仅当本次确实借到）。
    """
    if not holder:
        yield True
        return
    if int(limit) <= 0:
        yield True
        return
    ttl = max(60, int(float(timeout_seconds) * 2 + 30))
    started = time.monotonic()
    acquired = False
    try:
        try:
            acquired = await control_store.acquire_concurrency_slot(
                "provider", int(provider_id), int(limit), ttl, holder
            )
        except ControlStoreError:
            acquired = False
        if not acquired and float(wait_seconds) > 0:
            deadline = started + float(wait_seconds)
            while time.monotonic() < deadline:
                await asyncio.sleep(random.uniform(0.05, 0.2))
                try:
                    acquired = await control_store.acquire_concurrency_slot(
                        "provider", int(provider_id), int(limit), ttl, holder
                    )
                except ControlStoreError:
                    acquired = False
                if acquired:
                    break
        waited_ms = max(0.0, (time.monotonic() - started) * 1000.0)
        if acquired:
            await _incr_metric("provider_slot_acquire_total", 1)
        else:
            await _incr_metric("provider_slot_timeout_total", 1)
        if waited_ms > 0:
            await _incr_metric("provider_slot_wait_ms_sum", waited_ms)
            await _incr_metric("provider_slot_wait_ms_count", 1)
        yield acquired
    finally:
        if acquired:
            try:
                await control_store.release_concurrency_slot(
                    "provider", int(provider_id), holder
                )
            except Exception:
                logger.warning(
                    "归还 Provider 并发槽位失败 provider=%s holder=%s（等待 TTL 释放）",
                    provider_id,
                    holder,
                    exc_info=True,
                )


__all__ = ["build_holder", "provider_slot"]
