"""P2-07 / P2-08：手动清理异步化（202 + run_id）与 cron 优雅停机。"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy import delete, select

from billing_qa.core.control_store import control_store
from billing_qa.core.exceptions import AppError
from billing_qa.db.base import now
from billing_qa.db.session import open_bypass_session
from billing_qa.models.maintenance import MaintenanceRun
from billing_qa.services.maintenance import cleanup as cleanup_module
from billing_qa.services.maintenance import dispatcher as dispatcher_module
from billing_qa.services.maintenance.cleanup import CleanupResult
from billing_qa.services.maintenance.dispatcher import (
    cleanup_dispatcher,
    submit_manual_cleanup,
)

pytestmark = pytest.mark.asyncio


def _fake_result(stats: dict[str, int] | None = None) -> CleanupResult:
    stamp = now()
    return CleanupResult(
        run_id=None,
        dry_run=True,
        categories=sorted(stats or {}),
        stats=stats or {"trace_compaction": 3},
        status="SUCCESS",
        started_at=stamp,
        finished_at=stamp,
    )


async def _wait_status(run_id: int, expected: str, timeout: float = 10.0) -> MaintenanceRun:
    deadline = asyncio.get_running_loop().time() + timeout
    while asyncio.get_running_loop().time() < deadline:
        async with open_bypass_session() as db:
            row = await db.get(MaintenanceRun, run_id)
        if row is not None and row.status == expected:
            return row
        await asyncio.sleep(0.05)
    raise AssertionError(f"run {run_id} 未进入 {expected}")


async def test_manual_cleanup_is_accepted_then_completed_in_background(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[dict[str, Any]] = []
    started = asyncio.Event()
    release = asyncio.Event()

    async def fake_run(self: Any, **kwargs: Any) -> CleanupResult:
        calls.append(kwargs)
        started.set()
        await release.wait()
        return _fake_result({"trace_compaction": 7})

    monkeypatch.setattr(cleanup_module.CleanupService, "run", fake_run)
    run_id = await submit_manual_cleanup(
        dry_run=True,
        categories=["trace"],
        operator="pytest",
        trigger="MANUAL",
        project_id=None,
    )
    # 接口立即返回：记录为 PENDING，后台尚未完成
    async with open_bypass_session() as db:
        row = await db.get(MaintenanceRun, run_id)
        assert row is not None and row.status == "PENDING"
        assert row.trigger_type == "MANUAL" and row.operator == "pytest"
    await asyncio.wait_for(started.wait(), timeout=5)
    assert calls and calls[0]["trigger"] == "MANUAL" and calls[0]["dry_run"] is True
    release.set()
    finished = await _wait_status(run_id, "COMPLETED")
    assert finished.stats == {"trace_compaction": 7}
    assert finished.finished_at is not None
    async with open_bypass_session() as db:
        await db.execute(delete(MaintenanceRun).where(MaintenanceRun.id == run_id))
        await db.commit()


async def test_manual_cleanup_failure_marks_run_failed(monkeypatch: pytest.MonkeyPatch) -> None:
    async def failing_run(self: Any, **kwargs: Any) -> CleanupResult:
        raise RuntimeError("disk on fire")

    monkeypatch.setattr(cleanup_module.CleanupService, "run", failing_run)
    run_id = await submit_manual_cleanup(
        dry_run=True, categories=None, operator="pytest", trigger="OPS", project_id=None
    )
    finished = await _wait_status(run_id, "FAILED")
    assert "disk on fire" in (finished.error_message or "")
    async with open_bypass_session() as db:
        await db.execute(delete(MaintenanceRun).where(MaintenanceRun.id == run_id))
        await db.commit()


async def test_dispatcher_stop_cancels_pending_manual_runs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    blocker = asyncio.Event()

    async def never_finishes(self: Any, **kwargs: Any) -> CleanupResult:
        await blocker.wait()
        return _fake_result()

    monkeypatch.setattr(cleanup_module.CleanupService, "run", never_finishes)
    run_id = await submit_manual_cleanup(
        dry_run=True, categories=None, operator="pytest", trigger="MANUAL", project_id=None
    )
    await asyncio.sleep(0.1)
    assert cleanup_dispatcher._manual_tasks
    await cleanup_dispatcher.stop()
    assert not cleanup_dispatcher._manual_tasks
    finished = await _wait_status(run_id, "FAILED")
    assert "取消" in (finished.error_message or "")
    async with open_bypass_session() as db:
        await db.execute(delete(MaintenanceRun).where(MaintenanceRun.id == run_id))
        await db.commit()


async def test_maintenance_endpoint_returns_202_with_run_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from billing_qa.api.v1 import maintenance as maintenance_api
    from billing_qa.core.context import current_project_var
    from billing_qa.schemas.maintenance import CleanupRunRequest

    async def fake_run(self: Any, **kwargs: Any) -> CleanupResult:
        return _fake_result()

    monkeypatch.setattr(cleanup_module.CleanupService, "run", fake_run)
    token = current_project_var.set(SimpleNamespace(id=1))
    try:
        payload = await maintenance_api.run_cleanup(
            CleanupRunRequest(dry_run=True, categories=["trace"]),
            operator="pytest",
            _=None,
        )
    finally:
        current_project_var.reset(token)
    assert payload["status"] == "PENDING"
    assert isinstance(payload["run_id"], int)
    routes = [
        route
        for route in maintenance_api.router.routes
        if getattr(route, "path", "") == "/maintenance/cleanup/run"
    ]
    assert routes and routes[0].status_code == 202
    await _wait_status(payload["run_id"], "COMPLETED")
    async with open_bypass_session() as db:
        await db.execute(delete(MaintenanceRun).where(MaintenanceRun.id == payload["run_id"]))
        await db.commit()


# ---------------------------------------------------------------------- #
# P2-08 cron 优雅停机
# ---------------------------------------------------------------------- #
async def test_orphan_loop_releases_redis_lock_on_stop(monkeypatch: pytest.MonkeyPatch) -> None:
    from billing_qa import cron_main

    async def noop_reclaim(**_kwargs: Any) -> list[int]:
        await asyncio.sleep(0.05)
        return []

    monkeypatch.setattr(cron_main, "reclaim_orphans", noop_reclaim)
    monkeypatch.setattr(cron_main, "reconcile_stale_retry_requests", noop_reclaim)
    stop_event = asyncio.Event()
    task = asyncio.create_task(cron_main._orphan_loop(stop_event))
    await asyncio.sleep(0.1)
    # 轮次执行中锁被持有
    assert await control_store.acquire_lock(cron_main.ORPHAN_LOCK_NAME, "other", 5) is False
    stop_event.set()
    await asyncio.wait_for(task, timeout=5)
    assert task.done() and task.exception() is None
    # 停机后锁已释放
    assert await control_store.acquire_lock(cron_main.ORPHAN_LOCK_NAME, "other", 5) is True
    await control_store.release_lock(cron_main.ORPHAN_LOCK_NAME, "other")


async def test_signal_handlers_installed_and_set_stop_event() -> None:
    from billing_qa import cron_main

    stop_event = asyncio.Event()
    # Windows ProactorEventLoop 下 add_signal_handler 抛 NotImplementedError，应回退到 signal.signal
    cron_main._install_signal_handlers(stop_event)
    # 直接调用内部 handler 等价于收到信号：事件被置位
    handlers_before = stop_event.is_set()
    assert handlers_before is False

    captured: list[asyncio.Event] = []

    def fake_add_signal_handler(signum: int, callback: Any, *args: Any) -> None:
        captured.append(stop_event)
        callback(*args)

    loop = asyncio.get_running_loop()
    original = loop.add_signal_handler
    loop.add_signal_handler = fake_add_signal_handler  # type: ignore[method-assign]
    try:
        cron_main._install_signal_handlers(stop_event)
    finally:
        loop.add_signal_handler = original  # type: ignore[method-assign]
    assert stop_event.is_set()


async def test_create_pending_run_requires_owner_project() -> None:
    # 平台级清理的请求记录必须归属某个项目（maintenance_run.project_id NOT NULL）
    owner_project_id = await dispatcher_module._fallback_project_id()
    assert owner_project_id > 0
    run_id = await dispatcher_module.create_pending_run(
        project_id=owner_project_id,
        dry_run=True,
        categories={"trace"},
        operator="pytest",
        trigger="MANUAL",
    )
    try:
        async with open_bypass_session() as db:
            row = await db.get(MaintenanceRun, run_id)
            assert row is not None and row.status == "PENDING"
            assert int(row.project_id) == owner_project_id
    finally:
        async with open_bypass_session() as db:
            await db.execute(delete(MaintenanceRun).where(MaintenanceRun.id == run_id))
            await db.commit()
