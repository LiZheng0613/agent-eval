"""批量任务运行态配置：热更新、动态并发与刷新。"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import Any, Self

from agent_eval.models.task import BatchTask

#: 任务并发上限（与 ``schemas.task`` 的 ``concurrency: le=`` 共用同一常量，D1-05）。
#: 运行态钳制与入参校验必须同口径，否则 Schema 合法的 50 在内联模式会被静默压到 20。
MAX_TASK_CONCURRENCY = 200


def _clamp_int(value: Any, *, default: int, lower: int, upper: int) -> int:
    try:
        number = int(value)
    except (TypeError, ValueError):
        return default
    return max(lower, min(number, upper))


def _clamp_float(value: Any, *, default: float, lower: float, upper: float) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return default
    return max(lower, min(number, upper))


@dataclass(slots=True)
class TaskRuntimeConfig:
    """调度器当前生效的运行态配置。

    由后台刷新任务周期从 ``batch_task`` 读取，worker 每次尝试都读取最新值，
    因此运行中修改并发、QPS、重试次数和自检开关无需重启任务。
    """

    concurrency: int
    qps_limit: float
    retry_on_error: bool
    max_error_retries: int
    retry_on_env_error: bool
    max_env_retries: int
    retry_backoff_seconds: float
    enable_self_check: bool

    @classmethod
    def from_values(
        cls,
        concurrency: Any,
        qps_limit: Any,
        retry_on_error: Any,
        max_error_retries: Any,
        retry_on_env_error: Any,
        max_env_retries: Any,
        retry_backoff_seconds: Any,
        enable_self_check: Any,
    ) -> TaskRuntimeConfig:
        if retry_on_error is None:
            retry_on_error = retry_on_env_error
        if max_error_retries is None:
            max_error_retries = max_env_retries
        return cls(
            concurrency=_clamp_int(
                concurrency, default=3, lower=1, upper=MAX_TASK_CONCURRENCY
            ),
            qps_limit=_clamp_float(qps_limit, default=5.0, lower=0.1, upper=100.0),
            retry_on_error=bool(retry_on_error),
            max_error_retries=_clamp_int(
                max_error_retries, default=0, lower=0, upper=10
            ),
            retry_on_env_error=bool(retry_on_env_error),
            max_env_retries=_clamp_int(
                max_env_retries, default=0, lower=0, upper=10
            ),
            retry_backoff_seconds=_clamp_float(
                retry_backoff_seconds, default=0.0, lower=0.0, upper=60.0
            ),
            enable_self_check=bool(enable_self_check),
        )

    @classmethod
    def from_task(cls, task: BatchTask) -> TaskRuntimeConfig:
        return cls.from_values(
            concurrency=task.concurrency,
            qps_limit=task.qps_limit,
            retry_on_error=task.retry_on_error,
            max_error_retries=task.max_error_retries,
            retry_on_env_error=task.retry_on_env_error,
            max_env_retries=task.max_env_retries,
            retry_backoff_seconds=task.retry_backoff_seconds,
            enable_self_check=task.enable_self_check,
        )

    def _apply(self, latest: TaskRuntimeConfig) -> bool:
        if latest == self:
            return False
        self.concurrency = latest.concurrency
        self.qps_limit = latest.qps_limit
        self.retry_on_error = latest.retry_on_error
        self.max_error_retries = latest.max_error_retries
        self.retry_on_env_error = latest.retry_on_env_error
        self.max_env_retries = latest.max_env_retries
        self.retry_backoff_seconds = latest.retry_backoff_seconds
        self.enable_self_check = latest.enable_self_check
        return True

    def update_from_task(self, task: BatchTask) -> bool:
        """从任务行刷新配置，返回是否发生变化。"""
        return self._apply(self.from_task(task))

    def update_from_values(self, values: tuple[Any, ...]) -> bool:
        """从轻量列查询结果刷新配置，避免刷新时加载整行 ORM。"""
        return self._apply(self.from_values(*values))


class DynamicSemaphore:
    """可动态增减上限的异步信号量。

    降低上限时不会中断正在执行的 worker，只是在新 worker 获取令牌前等待
    当前活跃数降到新上限以下；提高上限会立即唤醒等待者。
    """

    def __init__(self, limit: int) -> None:
        self._limit = max(1, int(limit))
        self._active = 0
        self._condition = asyncio.Condition()

    @property
    def limit(self) -> int:
        return self._limit

    @property
    def active(self) -> int:
        return self._active

    async def set_limit(self, limit: int) -> None:
        async with self._condition:
            self._limit = max(1, int(limit))
            self._condition.notify_all()

    async def acquire(self) -> None:
        async with self._condition:
            await self._condition.wait_for(lambda: self._active < self._limit)
            self._active += 1

    async def release(self) -> None:
        async with self._condition:
            self._active = max(0, self._active - 1)
            self._condition.notify()

    async def __aenter__(self) -> Self:
        await self.acquire()
        return self

    async def __aexit__(self, exc_type, exc, tb) -> None:
        await self.release()
