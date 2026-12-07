"""ARCH-008 WP-04：Trace 写盘独立线程池与许可限流。"""

from __future__ import annotations

import asyncio
import json
import threading
import time
import uuid
from contextlib import asynccontextmanager
from pathlib import Path

import pytest
from sqlalchemy import delete, text
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from agent_eval.core.config import settings
from agent_eval.core.context import current_secret_values_var, project_context
from agent_eval.db.base import now
from agent_eval.db.session import SessionLocal, open_bypass_session
from agent_eval.models.enums import ExecutionStatus
from agent_eval.models.execution import ExecutionRecord
from agent_eval.models.test_case import TestCase
from agent_eval.services.engine import queue as queue_module
from agent_eval.services.storage import trace_store as trace_module
from agent_eval.services.storage.trace_store import TraceFileStore, trace_store


@pytest.mark.asyncio
async def test_write_permit_limits_concurrency(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "trace_write_concurrency", 3)
    trace_module.reset_trace_metrics_for_tests()
    active = 0
    peak = 0
    lock = asyncio.Lock()

    async def _worker() -> None:
        nonlocal active, peak
        async with trace_store.write_permit():
            async with lock:
                active += 1
                peak = max(peak, active)
            await asyncio.sleep(0.01)
            async with lock:
                active -= 1

    await asyncio.gather(*(_worker() for _ in range(30)))
    assert peak <= 3
    metrics = trace_module.trace_write_metrics()
    assert metrics["total"] >= 30
    assert metrics["inflight"] == 0


@pytest.mark.asyncio
async def test_non_nested_append_delegates_without_deadlock(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    monkeypatch.setattr(settings, "trace_storage_dir", str(tmp_path))
    monkeypatch.setattr(settings, "trace_write_concurrency", 2)
    ref = await trace_store.append_or_save_execution_trace(
        project_id=1,
        execution_id=999,
        task_id=None,
        payload={"case_snapshot": {"query": "delegate"}},
    )
    assert ref.ref.endswith(".json.zst")
    assert TraceFileStore.write_permit is not None


@pytest.mark.asyncio
async def test_dedicated_write_executor_thread_prefix(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    monkeypatch.setattr(settings, "trace_storage_dir", str(tmp_path))
    monkeypatch.setattr(settings, "trace_write_concurrency", 2)
    executor = trace_module._write_executor()
    assert executor._thread_name_prefix == "trace-write"
    ref = await trace_store.write_turn_payload(
        project_id=1,
        execution_id=1000,
        task_id=None,
        turn_index=1,
        payload={"final_answer": "ok"},
    )
    assert ref.ref.endswith(".json.zst")


@pytest.mark.asyncio
async def test_context_secrets_are_visible_in_write_thread(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    """独立线程池必须复制 ContextVar，运行期密钥才能在写盘线程内脱敏。"""
    monkeypatch.setattr(settings, "trace_storage_dir", str(tmp_path))
    secret = "RUNTIME-SECRET-ARCH008"
    token = current_secret_values_var.set(frozenset({secret}))
    try:
        saved = await trace_store.save_execution_trace(
            project_id=1,
            execution_id=1001,
            task_id=None,
            payload={"note": f"echo {secret}"},
            merge=False,
        )
    finally:
        current_secret_values_var.reset(token)
    data = await trace_store.read_execution_trace(
        project_id=1,
        ref=saved.ref,
    )
    dumped = json.dumps(data, ensure_ascii=False)
    assert secret not in dumped


@pytest.mark.asyncio
async def test_write_permit_is_reentrant_within_same_coroutine(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P3-1：同协程嵌套 write_permit 只占一个许可，不二次争抢信号量。"""
    monkeypatch.setattr(settings, "trace_write_concurrency", 1)
    trace_module.reset_trace_metrics_for_tests()
    async with (
        trace_store.write_permit(),
        trace_store.write_permit(),
        trace_store.write_permit(),
    ):
        pass
    metrics = trace_module.trace_write_metrics()
    assert metrics["inflight"] == 0
    # 仅最外层计入观测，嵌套不重复累计。
    assert metrics["total"] == 1


@pytest.mark.asyncio
async def test_write_permit_child_task_does_not_bypass_semaphore(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R2-P3-2：``create_task`` 子任务不得继承父任务许可绕过信号量。"""
    monkeypatch.setattr(settings, "trace_write_concurrency", 1)
    trace_module.reset_trace_metrics_for_tests()
    events: list[str] = []

    async def _child() -> None:
        async with trace_store.write_permit():
            events.append("child-enter")
            await asyncio.sleep(0.01)
            events.append("child-exit")

    async def _parent() -> None:
        async with trace_store.write_permit():
            events.append("parent-enter")
            child = asyncio.create_task(_child())
            # 子任务若继承 depth>0 会立即进入；修复后必须阻塞到父任务退出。
            await asyncio.sleep(0.05)
            events.append("parent-exit")
        await child

    await _parent()
    assert events.index("parent-enter") < events.index("parent-exit")
    assert events.index("parent-exit") < events.index("child-enter")
    metrics = trace_module.trace_write_metrics()
    assert metrics["total"] == 2
    assert metrics["inflight"] == 0


@pytest.mark.asyncio
async def test_direct_save_execution_trace_enforces_limit_and_metrics(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    """R2-P3-2：不显式持有许可、直接调用写盘也必须受限。"""
    monkeypatch.setattr(settings, "trace_storage_dir", str(tmp_path))
    monkeypatch.setattr(settings, "trace_write_concurrency", 2)
    monkeypatch.setattr(
        trace_store,
        "_resolve",
        lambda ref, project_id, **_kwargs: Path(settings.trace_storage_dir)
        / str(ref),
    )
    trace_module.reset_trace_metrics_for_tests()

    original_save_sync = TraceFileStore._save_sync
    lock = threading.Lock()
    active = 0
    peak = 0

    def _instrumented(self, *args, **kwargs):
        nonlocal active, peak
        with lock:
            active += 1
            peak = max(peak, active)
        try:
            time.sleep(0.01)
            return original_save_sync(self, *args, **kwargs)
        finally:
            with lock:
                active -= 1

    monkeypatch.setattr(TraceFileStore, "_save_sync", _instrumented)

    async def _direct(index: int) -> None:
        await trace_store.save_execution_trace(
            project_id=1,
            execution_id=900_000 + index,
            task_id=None,
            payload={"index": index},
            merge=False,
        )

    await asyncio.gather(*(_direct(index) for index in range(20)))
    assert peak == 2
    metrics = trace_module.trace_write_metrics()
    assert metrics["total"] >= 20
    assert metrics["inflight"] == 0


@pytest.mark.asyncio
async def test_low_pool_50_trace_writes_with_batch_lease_renew(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    """P2-3 / CG-01：低连接池下 50 并发写盘 + 批量续租均不超时。"""
    try:
        async with SessionLocal() as db:
            await db.execute(text("SELECT 1"))
    except Exception:
        pytest.skip("PostgreSQL 不可用")

    monkeypatch.setattr(settings, "trace_storage_dir", str(tmp_path))
    monkeypatch.setattr(settings, "trace_write_concurrency", 2)
    # Windows 上 Path.resolve() 可能返回 \\?\ 扩展前缀，导致与 root 的
    # relative_to 比较不一致；本用例关注连接池与许可限流，路径解析逻辑
    # 由其它 trace_storage 用例覆盖。
    monkeypatch.setattr(
        trace_store,
        "_resolve",
        lambda ref, project_id, **_kwargs: Path(settings.trace_storage_dir)
        / str(ref),
    )
    trace_module.reset_trace_metrics_for_tests()

    low_engine = create_async_engine(
        settings.async_database_url,
        pool_size=2,
        max_overflow=1,
        pool_timeout=5,
        pool_pre_ping=False,
    )

    @asynccontextmanager
    async def _low_bypass_session():
        # R2-P2-2：续租与写盘共享同一低连接池，真实复现 CG-01：
        # 写盘许可持有者占满 pool_size + max_overflow 后，续租必须在
        # pool_timeout 内拿到连接，否则测试失败。
        with project_context(None, None, bypass_rls=True):
            async with AsyncSession(low_engine) as session:
                try:
                    yield session
                except Exception:
                    await session.rollback()
                    raise

    monkeypatch.setattr(
        queue_module, "open_bypass_session", _low_bypass_session
    )
    marker = uuid.uuid4().hex[:8]
    worker_id = f"trace-scale-{marker}"
    case_id: int | None = None
    record_id: int | None = None
    try:
        async with open_bypass_session() as db:
            case = TestCase(
                project_id=1,
                code=f"ARCH008-TRACE-{marker}",
                name="ARCH-008 trace scale case",
                case_type="SINGLE",
                status="ACTIVE",
                priority="P1",
                current_version=1,
                dedupe_hash=f"arch008-trace-{marker}",
            )
            db.add(case)
            await db.flush()
            record = ExecutionRecord(
                project_id=1,
                project_stage="DEV",
                trace_uid=str(uuid.uuid4()),
                case_id=int(case.id),
                case_version=1,
                source="DEBUG",
                status=ExecutionStatus.RUNNING.value,
                attempt_no=1,
                claimed_by_worker_id=worker_id,
                lease_until=now(),
                reclaim_count=0,
                started_at=now(),
            )
            db.add(record)
            await db.commit()
            case_id = int(case.id)
            record_id = int(record.id)
        assert record_id is not None

        lock = asyncio.Lock()
        active = 0
        peak = 0

        async def _write(index: int) -> None:
            nonlocal active, peak
            async with trace_store.write_permit():
                async with lock:
                    active += 1
                    peak = max(peak, active)
                try:
                    async with AsyncSession(low_engine) as db:
                        await db.execute(text("SELECT 1"))
                        await asyncio.sleep(0.005)
                    await trace_store.save_execution_trace(
                        project_id=1,
                        execution_id=100_000 + index,
                        task_id=None,
                        payload={"index": index, "note": "arch008"},
                        merge=False,
                    )
                finally:
                    async with lock:
                        active -= 1

        renew_results: list[set[int]] = []

        async def _renew() -> None:
            for _ in range(5):
                renew_results.append(
                    await queue_module.renew_leases_batch(
                        worker_id, [(record_id, 0)]
                    )
                )
                await asyncio.sleep(0.01)

        await asyncio.gather(
            *(_write(index) for index in range(50)), _renew()
        )

        assert peak == 2
        metrics = trace_module.trace_write_metrics()
        assert metrics["total"] >= 50
        assert metrics["inflight"] == 0
        assert len(renew_results) == 5
        assert all(result == {record_id} for result in renew_results)
    finally:
        await low_engine.dispose()
        if record_id is not None or case_id is not None:
            async with open_bypass_session() as db:
                if record_id is not None:
                    await db.execute(
                        delete(ExecutionRecord).where(
                            ExecutionRecord.id == record_id
                        )
                    )
                if case_id is not None:
                    await db.execute(
                        delete(TestCase).where(TestCase.id == case_id)
                    )
                await db.commit()
