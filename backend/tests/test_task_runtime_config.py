"""运行态配置热更新与动态并发单元测试。"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from agent_eval.core.rate_limiter import QpsLimiter
from agent_eval.services.engine import scheduler as scheduler_module
from agent_eval.services.engine.runtime_config import (
    DynamicSemaphore,
    TaskRuntimeConfig,
)
from agent_eval.services.engine.scheduler import BatchScheduler


def _task(**overrides):
    values = {
        "concurrency": 3,
        "qps_limit": 5.0,
        "retry_on_error": True,
        "max_error_retries": 2,
        "retry_on_env_error": True,
        "max_env_retries": 2,
        "retry_backoff_seconds": 3.0,
        "enable_self_check": False,
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def test_runtime_config_clamps_and_falls_back() -> None:
    runtime = TaskRuntimeConfig.from_task(
        _task(
            concurrency=999,
            qps_limit=0,
            retry_on_error=None,
            max_error_retries=None,
            retry_on_env_error=True,
            max_env_retries=4,
            retry_backoff_seconds=999,
        )
    )
    # D1-05：钳制上限与 Schema（MAX_TASK_CONCURRENCY=200）同口径，999 仍被压到上限。
    assert runtime.concurrency == 200
    assert runtime.qps_limit == 0.1
    assert runtime.retry_on_error is True
    assert runtime.max_error_retries == 4
    assert runtime.retry_backoff_seconds == 60.0


def test_runtime_config_update_reports_changes() -> None:
    runtime = TaskRuntimeConfig.from_task(_task())
    changed = runtime.update_from_task(
        _task(concurrency=8, qps_limit=12.5, max_error_retries=5, enable_self_check=True)
    )
    assert changed is True
    assert runtime.concurrency == 8
    assert runtime.qps_limit == 12.5
    assert runtime.max_error_retries == 5
    assert runtime.enable_self_check is True

    assert runtime.update_from_task(_task()) is True
    assert runtime.update_from_task(_task()) is False


async def test_dynamic_semaphore_can_increase_and_decrease_limit() -> None:
    semaphore = DynamicSemaphore(1)
    await semaphore.acquire()
    waiting = asyncio.create_task(semaphore.acquire())
    await asyncio.sleep(0.01)
    assert waiting.done() is False

    await semaphore.set_limit(2)
    await asyncio.wait_for(waiting, timeout=1)
    assert semaphore.active == 2

    await semaphore.release()
    await semaphore.release()
    assert semaphore.active == 0

    # 降低上限不会打断活跃任务，只阻止新的获取。
    await semaphore.set_limit(1)
    await semaphore.acquire()
    blocked = asyncio.create_task(semaphore.acquire())
    await asyncio.sleep(0.01)
    assert blocked.done() is False
    await semaphore.release()
    await asyncio.wait_for(blocked, timeout=1)
    await semaphore.release()


def test_qps_limiter_can_change_rate() -> None:
    limiter = QpsLimiter(1.0)
    assert limiter.interval == pytest.approx(1.0)
    limiter.set_qps(10.0)
    assert limiter.interval == pytest.approx(0.1)


async def test_refresh_runtime_config_applies_changes(monkeypatch) -> None:
    updated = _task(
        concurrency=7,
        qps_limit=20.0,
        retry_on_error=False,
        max_error_retries=4,
        retry_on_env_error=False,
        max_env_retries=1,
        retry_backoff_seconds=1.0,
        enable_self_check=True,
    )

    values = (
        updated.concurrency,
        updated.qps_limit,
        updated.retry_on_error,
        updated.max_error_retries,
        updated.retry_on_env_error,
        updated.max_env_retries,
        updated.retry_backoff_seconds,
        updated.enable_self_check,
    )

    class _FakeResult:
        def one_or_none(self):
            return values

    class _FakeSession:
        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return False

        async def execute(self, statement):
            return _FakeResult()

    monkeypatch.setattr(scheduler_module, "SessionLocal", lambda: _FakeSession())
    monkeypatch.setattr(scheduler_module.settings, "task_runtime_refresh_seconds", 0.01)

    runtime = TaskRuntimeConfig.from_task(_task())
    semaphore = DynamicSemaphore(1)
    limiter = QpsLimiter(1.0)
    refresher = asyncio.create_task(
        BatchScheduler()._refresh_runtime_config(1, runtime, semaphore, limiter)
    )
    try:
        await asyncio.sleep(0.6)
    finally:
        refresher.cancel()
        await asyncio.gather(refresher, return_exceptions=True)

    assert runtime.concurrency == 7
    assert runtime.qps_limit == 20.0
    assert runtime.retry_on_error is False
    assert runtime.max_error_retries == 4
    assert runtime.enable_self_check is True
    assert semaphore.limit == 7
    assert limiter.interval == pytest.approx(0.05)

async def test_control_store_transition_guard() -> None:
    """ABORTING 一旦写入，不能被陈旧 RUNNING 覆盖。"""
    from agent_eval.core.control_store import control_store

    task_id = 987654321
    await control_store.clear(task_id)
    try:
        assert await control_store.transition(
            task_id, "RUNNING", expected={None}
        ) is True
        assert await control_store.transition(
            task_id, "ABORTING", expected={"RUNNING"}
        ) is True
        assert await control_store.transition(
            task_id, "RUNNING", expected={"RUNNING"}
        ) is False
        assert await control_store.get_state(task_id) == "ABORTING"
        assert await control_store.transition(
            task_id, "ABORTED", expected={"ABORTING"}
        ) is True
    finally:
        await control_store.clear(task_id)
