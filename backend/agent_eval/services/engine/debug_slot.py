"""调试入口并发槽位：复用项目 / 环境综合治理配额。

单条用例调试（``/cases/{id}/debug``）与调试发送消息（``/environments/{id}/debug-chat``、
同域代理调试）在 API 进程内直接执行，此前完全绕过 Worker 队列的四维并发治理；
本模块让调试入口借用与批量任务**完全相同**的 ``slot:project:{id}`` /
``slot:environment:{id}`` 槽位，使大量操作人员的调试与批量任务共享被测 Agent 承载力。

* **fail-open**：Valkey 瞬断时记录 warning 后放行，但仍以 DB 侧 ``RUNNING`` 计数封顶
  （与独立 Worker 的 fail-closed 不同：缓存故障不应把调试入口整体打死）；
* **DB 计数兜底**（AUDIT-024）：与 ``claim_batch`` 一致，``min(Redis 余量, limit - DB RUNNING)``
  作为有效余量，Valkey 重启槽位清空后不会按满额放行调试；
* 拿不到槽位时在 ``wait_seconds`` 内带抖动短轮询，仍失败则 yield ``False``，由调用方返回 429；
* ``holder`` 全局唯一，退出时无条件归还；进程崩溃遗留成员由 ZSET score 到期自动剪除。
"""

from __future__ import annotations

import asyncio
import random
import time
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from sqlalchemy import func, select

from agent_eval.core.control_store import ControlStoreError, control_store
from agent_eval.core.logging import get_logger
from agent_eval.db.session import open_bypass_session
from agent_eval.models.enums import ExecutionStatus
from agent_eval.models.execution import ExecutionRecord
from agent_eval.models.workspace import Project

logger = get_logger(__name__)

#: 调试槽位等待的轮询间隔区间（秒），与 ``provider_slot`` 一致带随机抖动避免惊群。
_POLL_MIN_SECONDS = 0.2
_POLL_MAX_SECONDS = 0.5


def build_debug_holder(prefix: str, resource_id: int | None = None) -> str:
    """生成调试侧全局唯一 holder（``debug:{resource}:{hex}``），不与 Worker holder 冲突。"""
    return f"{prefix}:{resource_id if resource_id is not None else 0}:{uuid.uuid4().hex[:8]}"


async def _db_running_count(column, key: int) -> int:
    """跨项目（RLS 旁路）统计某项目 / 环境下 ``RUNNING`` 执行数。"""
    async with open_bypass_session() as db:
        return int(
            await db.scalar(
                select(func.count(ExecutionRecord.id)).where(
                    ExecutionRecord.status == ExecutionStatus.RUNNING.value,
                    column == key,
                )
            )
            or 0
        )


async def _project_limit(project_id: int) -> int:
    async with open_bypass_session() as db:
        value = await db.scalar(select(Project.max_concurrency).where(Project.id == project_id))
    return max(1, int(value or 1))


class _Scope:
    """一个待借出的槽位作用域（项目或环境）。"""

    __slots__ = ("acquired", "column", "key", "limit", "running", "scope")

    def __init__(self, scope: str, key: int, limit: int, column) -> None:
        self.scope = scope
        self.key = int(key)
        self.limit = max(1, int(limit))
        self.column = column
        self.running = 0
        self.acquired = False

    @property
    def db_headroom(self) -> int:
        return max(0, self.limit - int(self.running))


@asynccontextmanager
async def debug_concurrency_slots(
    *,
    project_id: int | None,
    environment_id: int | None,
    environment_limit: int,
    holder: str,
    ttl_seconds: float,
    wait_seconds: float = 0.0,
) -> AsyncIterator[bool]:
    """借出调试所需的项目 + 环境槽位；拿不到时 yield ``False``（不抛异常）。

    * ``project_id`` 为空且 ``environment_id`` 为空时无可治理作用域，直接放行；
    * 任一作用域 Valkey 不可用 → 整体降级：仅以 DB ``RUNNING`` 计数判断，有余量即放行；
    * 否则 ``min(Redis 余量, DB 余量) > 0`` 时才尝试借出，项目先于环境，借到一半失败即回滚。
    """
    scopes: list[_Scope] = []
    if project_id is not None:
        try:
            scopes.append(
                _Scope(
                    "project",
                    int(project_id),
                    await _project_limit(int(project_id)),
                    ExecutionRecord.project_id,
                )
            )
        except Exception:
            logger.warning(
                "读取项目并发上限失败，跳过项目槽位 project_id=%s",
                project_id,
                exc_info=True,
            )
    if environment_id is not None and int(environment_limit or 0) > 0:
        scopes.append(
            _Scope(
                "environment",
                int(environment_id),
                int(environment_limit),
                ExecutionRecord.environment_id,
            )
        )
    if not scopes or not holder:
        yield True
        return

    ttl = max(1.0, float(ttl_seconds))
    wait = max(0.0, float(wait_seconds))
    deadline = time.monotonic() + wait
    degraded = False
    acquired_any = False
    # DB RUNNING 计数是 Valkey 重启窗口的慢变硬上限，只需读一次；重试轮询以 Redis 余量为准。
    for item in scopes:
        try:
            item.running = await _db_running_count(item.column, item.key)
        except Exception:
            logger.warning(
                "统计调试槽位 DB RUNNING 失败，按 0 处理 scope=%s key=%s",
                item.scope,
                item.key,
                exc_info=True,
            )
            item.running = 0
    try:
        saturated = False
        while True:
            degraded = False
            acquired_any = False
            saturated = False
            for item in scopes:
                if item.db_headroom <= 0:
                    saturated = True
                    break
                try:
                    redis_avail = await control_store.available_concurrency_slots(
                        item.scope, item.key, item.limit
                    )
                except Exception:  # 预检本身不应抛错，兜底防御
                    redis_avail = None
                if redis_avail is None:
                    # Valkey 瞬断：fail-open，仅受 DB 余量约束
                    degraded = True
                    continue
                if min(int(redis_avail), item.db_headroom) <= 0:
                    saturated = True
                    break
                try:
                    item.acquired = await control_store.acquire_concurrency_slot(
                        item.scope,
                        item.key,
                        item.limit,
                        ttl,
                        holder,
                        raise_on_error=True,
                    )
                except ControlStoreError:
                    degraded = True
                    continue
                if not item.acquired:
                    saturated = True
                    break
                acquired_any = True

            if saturated:
                # 本轮借到一半的槽位立即归还，避免等待期间占坑
                for item in scopes:
                    if item.acquired:
                        await _release(item, holder)
                acquired_any = False
            if not saturated or time.monotonic() >= deadline:
                break
            await asyncio.sleep(random.uniform(_POLL_MIN_SECONDS, _POLL_MAX_SECONDS))

        if degraded:
            logger.warning(
                "DEBUG_SLOT_DEGRADED Valkey 不可用，调试并发治理降级为 DB 计数兜底 holder=%s",
                holder,
            )
        granted = (not saturated) and (acquired_any or degraded)
        await _incr_metric("debug_slot_acquire_total" if granted else "debug_slot_timeout_total")
        yield granted
    finally:
        for item in scopes:
            if item.acquired:
                await _release(item, holder)


async def _release(item: _Scope, holder: str) -> None:
    try:
        await control_store.release_concurrency_slot(item.scope, item.key, holder)
    except Exception:
        logger.warning(
            "归还调试并发槽位失败 scope=%s key=%s holder=%s（等待 TTL 释放）",
            item.scope,
            item.key,
            holder,
            exc_info=True,
        )
    finally:
        item.acquired = False


async def _incr_metric(name: str, amount: float = 1.0) -> None:
    try:
        await control_store.incr_metric(name, amount, namespace="debug_slot")
    except Exception:  # 指标失败绝不能影响主流程
        logger.debug("debug_slot 指标写入失败 name=%s", name, exc_info=True)


__all__ = ["build_debug_holder", "debug_concurrency_slots"]
