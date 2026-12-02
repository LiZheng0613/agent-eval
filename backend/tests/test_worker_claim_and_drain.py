"""Phase 3 硬验收：用例级抢占、软排空与「长耗时用例必达终态」。

场景（对应 Checkpoint 3）：
1. Worker A 抢占第 1 条用例（模拟耗时 5s），执行到第 1 秒时向 A 触发 DRAINING；
2. A 不再抢占第 2 条，且**绝不 cancel** 在途用例，第 1 条最终 PASS；
3. Worker B 秒级抢占第 2 条并跑完；
4. 最后一条用例完成后，BatchTask 原子收口为 COMPLETED。
"""

from __future__ import annotations

import asyncio
import time
import uuid
from datetime import timedelta
from typing import Any

import pytest
from sqlalchemy import delete, select, text

from billing_qa.core.config import settings
from billing_qa.core.control_store import control_store
from billing_qa.db.base import now
from billing_qa.db.session import SessionLocal, open_bypass_session
from billing_qa.models.enums import ExecutionStatus
from billing_qa.models.execution import ExecutionRecord
from billing_qa.models.task import BatchTask
from billing_qa.models.task_retry import CaseRetryRequest
from billing_qa.models.test_case import TestCase
from billing_qa.services.engine import queue as queue_module
from billing_qa.services.engine import scheduler as scheduler_module
from billing_qa.services.engine.queue import (
    WorkerRunner,
    claim_batch,
    complete_retry_request,
    finalize_task,
    promote_retry_requests,
    reclaim_orphans,
    request_task_start,
)

pytestmark = pytest.mark.asyncio


async def _db_ready() -> bool:
    try:
        async with SessionLocal() as db:
            await db.execute(text("SELECT 1"))
        return True
    except Exception:
        return False


async def _create_case_and_task(case_count: int = 2) -> tuple[int, list[int]]:
    marker = uuid.uuid4().hex[:8]
    async with SessionLocal() as db:
        cases: list[TestCase] = []
        for index in range(case_count):
            case = TestCase(
                code=f"PHASE3-{marker}-{index}",
                name=f"Phase3 软排空用例 {index}",
                case_type="SINGLE",
                status="ACTIVE",
                priority="P1",
                current_version=1,
                dedupe_hash=f"phase3-{marker}-{index}",
            )
            db.add(case)
            cases.append(case)
        await db.flush()
        task = BatchTask(
            code=f"PHASE3-T-{marker}",
            name="Phase3 Worker 抢占与软排空",
            status="PENDING",
            control_state="RUNNING",
            case_ids=[int(case.id) for case in cases],
            total_cases=len(cases),
            concurrency=2,
            qps_limit=50,
            retry_on_env_error=False,
            max_env_retries=0,
            retry_on_error=False,
            max_error_retries=0,
            schedule_type="IMMEDIATE",
            created_by="pytest",
        )
        db.add(task)
        await db.commit()
        return int(task.id), [int(case.id) for case in cases]


async def _cleanup(task_id: int | None, case_ids: list[int] | None) -> None:
    async with SessionLocal() as db:
        if task_id is not None:
            await db.execute(
                delete(ExecutionRecord).where(ExecutionRecord.task_id == task_id)
            )
            await db.execute(
                delete(CaseRetryRequest).where(CaseRetryRequest.task_id == task_id)
            )
            await db.execute(delete(BatchTask).where(BatchTask.id == task_id))
        for case_id in case_ids or []:
            await db.execute(delete(TestCase).where(TestCase.id == case_id))
        await db.commit()


async def _executions(task_id: int) -> list[ExecutionRecord]:
    async with SessionLocal() as db:
        return list(
            (
                await db.execute(
                    select(ExecutionRecord)
                    .where(ExecutionRecord.task_id == task_id)
                    .order_by(ExecutionRecord.id)
                )
            )
            .scalars()
            .all()
        )


async def _wait_status(
    execution_id: int, expected: str, timeout: float = 15.0
) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        async with SessionLocal() as db:
            status = await db.scalar(
                select(ExecutionRecord.status).where(ExecutionRecord.id == execution_id)
            )
        if status == expected:
            return
        await asyncio.sleep(0.05)
    raise TimeoutError(f"execution {execution_id} 未进入 {expected}")


async def _wait_task_status(task_id: int, expected: str, timeout: float = 25.0) -> BatchTask:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        async with SessionLocal() as db:
            task = await db.get(BatchTask, task_id)
        if task is not None and str(task.status) == expected:
            return task
        await asyncio.sleep(0.1)
    raise TimeoutError(f"task {task_id} 未进入 {expected}")


async def test_worker_soft_drain_finishes_inflight_and_new_worker_takes_over(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    if not await _db_ready():
        pytest.skip("PostgreSQL 不可用")

    task_id: int | None = None
    case_ids: list[int] | None = None
    old_runner: WorkerRunner | None = None
    new_runner: WorkerRunner | None = None
    try:
        task_id, case_ids = await _create_case_and_task(2)
        target_case, takeover_case = case_ids

        # 不启动 API 进程内联消费者：本用例显式驱动两个 Worker。
        monkeypatch.setattr(settings, "inline_worker_enabled", False)
        # 跳过真实用例文件读取，聚焦 Worker 抢占/排空状态机。
        async def _fake_snapshot(case_id: int) -> tuple[dict[str, Any], int]:
            return (
                {"case_type": "SINGLE", "query": f"phase3-{case_id}", "case_id": case_id},
                1,
            )

        monkeypatch.setattr(
            scheduler_module.scheduler, "_load_case_snapshot", _fake_snapshot
        )

        async def _mark_pass(execution_id: int) -> None:
            async with open_bypass_session() as db:
                record = await db.get(ExecutionRecord, execution_id)
                if record is None:
                    return
                record.status = ExecutionStatus.PASS.value
                record.pass_flag = True
                record.total_score = 100
                record.finished_at = now()
                await db.commit()

        async def fake_execute(self: Any, **kwargs: Any) -> int:
            case_id = int(kwargs["case_id"])
            execution_id = int(kwargs["execution_id"])
            # 第 1 条模拟 5 秒长耗时；第 2 条快速完成。
            await asyncio.sleep(5.0 if case_id == target_case else 0.2)
            await _mark_pass(execution_id)
            return execution_id

        monkeypatch.setattr(queue_module.CaseExecutor, "execute", fake_execute)

        assert await request_task_start(task_id) is True
        queued = await _executions(task_id)
        assert [record.status for record in queued] == ["QUEUED", "QUEUED"]

        old_runner = WorkerRunner(
            worker_id="old-worker", stage_filter="DEV", max_concurrency=1,
            register=False,
        )
        old_wait = asyncio.create_task(old_runner.run())
        # 等到第 1 条真正进入 RUNNING（旧 Worker 已抢占）。
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            records = await _executions(task_id)
            if records[0].status == ExecutionStatus.RUNNING.value:
                break
            await asyncio.sleep(0.05)
        assert records[0].status == ExecutionStatus.RUNNING.value

        # 执行到第 1 秒触发 DRAINING。
        await asyncio.sleep(1.0)
        old_runner.request_drain()
        assert old_runner.draining is True

        # 软排空后旧 Worker 不再抢占第 2 条。
        new_runner = WorkerRunner(
            worker_id="new-worker", stage_filter="DEV", max_concurrency=2,
            register=False,
        )
        new_wait = asyncio.create_task(new_runner.run())

        task = await _wait_task_status(task_id, "COMPLETED")
        assert task.control_state == "FINISHED"
        assert task.finished_at is not None
        new_runner.request_drain()

        # 旧 Worker 在途用例完整跑完才退出（run() 正常返回，未抛取消异常）。
        await asyncio.wait_for(old_wait, timeout=15)
        await asyncio.wait_for(new_wait, timeout=15)

        records = await _executions(task_id)
        assert len(records) == 2
        by_case = {record.case_id: record for record in records}
        first = by_case[target_case]
        second = by_case[takeover_case]
        # 长耗时用例自然到达 PASS，而不是被 DRAINING 取消成 ABORTED。
        assert first.status == ExecutionStatus.PASS.value
        assert first.claimed_by_worker_id == "old-worker"
        # 第 2 条由新 Worker 抢占并完成。
        assert second.status == ExecutionStatus.PASS.value
        assert second.claimed_by_worker_id == "new-worker"
        assert old_runner.in_flight == 0
        assert old_runner.exit_code == 0
        assert old_wait.done() and not old_wait.cancelled()
    finally:
        for runner in (old_runner, new_runner):
            if runner is not None:
                await runner.stop()
        await _cleanup(task_id, case_ids)


async def test_reclaim_orphaned_lease_requeues_then_marks_worker_lost(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    if not await _db_ready():
        pytest.skip("PostgreSQL 不可用")

    task_id: int | None = None
    case_ids: list[int] | None = None
    try:
        task_id, case_ids = await _create_case_and_task(1)
        case_id = case_ids[0]
        async with SessionLocal() as db:
            task = await db.get(BatchTask, task_id)
            task.status = "RUNNING"
            task.control_state = "RUNNING"
            record = ExecutionRecord(
                trace_uid=str(uuid.uuid4()),
                task_id=task_id,
                case_id=case_id,
                case_version=1,
                source="BATCH",
                status="RUNNING",
                attempt_no=1,
                claimed_by_worker_id="dead-worker",
                lease_until=now() - timedelta(seconds=5),
                reclaim_count=0,
                started_at=now(),
            )
            db.add(record)
            await db.commit()
            execution_id = int(record.id)

        # 第 1 次回收：回到 QUEUED。
        assert execution_id in await reclaim_orphans(limit=10, max_reclaims=2)
        async with SessionLocal() as db:
            row = await db.get(ExecutionRecord, execution_id)
            assert row is not None
            assert row.status == ExecutionStatus.QUEUED.value
            assert row.reclaim_count == 1
            assert row.claimed_by_worker_id is None
            # 再次模拟租约过期，且已到回收上限。
            row.status = ExecutionStatus.RUNNING.value
            row.claimed_by_worker_id = "dead-worker"
            row.lease_until = now() - timedelta(seconds=5)
            row.reclaim_count = 2
            await db.commit()

        assert execution_id in await reclaim_orphans(limit=10, max_reclaims=2)
        async with SessionLocal() as db:
            row = await db.get(ExecutionRecord, execution_id)
            assert row is not None
            assert row.status == ExecutionStatus.ERROR.value
            assert row.error_kind == "WORKER_LOST"
            task = await db.get(BatchTask, task_id)
            # 最后一条终态后原子收口 COMPLETED（无 ABORT 意图）。
            assert task is not None and task.status == "COMPLETED"
    finally:
        await _cleanup(task_id, case_ids)


async def test_heartbeat_reads_remote_draining_before_overwriting(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """先读远端 DRAINING 再写心跳，避免 Worker 用自己的 ACTIVE 覆盖排空指令。"""
    runner = WorkerRunner(
        worker_id="heartbeat-verify", stage_filter="DEV", register=False
    )
    runner._stopped_event = asyncio.Event()  # type: ignore[attr-defined]
    registered: list[str] = []

    async def fake_get_worker(_worker_id: str) -> dict[str, str]:
        return {"status": "DRAINING"}

    async def fake_register(
        _worker_id: str, fields: dict[str, Any], _ttl: float
    ) -> None:
        registered.append(str(fields.get("status")))

    monkeypatch.setattr(control_store, "get_worker", fake_get_worker)
    monkeypatch.setattr(control_store, "register_worker", fake_register)

    heartbeat = asyncio.create_task(runner._heartbeat_loop())
    for _ in range(100):
        if runner.draining:
            break
        await asyncio.sleep(0.01)
    runner._stopped = True
    runner._stopped_event.set()  # type: ignore[attr-defined]
    await asyncio.wait_for(heartbeat, timeout=3)

    assert runner.draining is True
    assert registered and registered[-1] == "DRAINING"


async def test_claim_batch_skips_when_project_quota_is_full(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """项目并发配额已满时，不再抢占新 QUEUED 用例。"""
    if not await _db_ready():
        pytest.skip("PostgreSQL 不可用")

    task_id: int | None = None
    case_ids: list[int] | None = None
    original_limit: int | None = None
    try:
        task_id, case_ids = await _create_case_and_task(2)
        async with SessionLocal() as db:
            task = await db.get(BatchTask, task_id)
            assert task is not None
            task.status = "RUNNING"
            task.control_state = "RUNNING"
            running = ExecutionRecord(
                trace_uid=str(uuid.uuid4()),
                task_id=task_id,
                case_id=case_ids[0],
                case_version=1,
                source="BATCH",
                status="RUNNING",
                attempt_no=1,
                claimed_by_worker_id="busy-worker",
                lease_until=now() + timedelta(seconds=60),
                started_at=now(),
            )
            queued = ExecutionRecord(
                trace_uid=str(uuid.uuid4()),
                task_id=task_id,
                case_id=case_ids[1],
                case_version=1,
                source="BATCH",
                status="QUEUED",
                attempt_no=1,
                started_at=now(),
            )
            db.add_all([running, queued])
            # 把项目并发上限压到 1，已有 1 条 RUNNING → 不应再抢占。
            from billing_qa.models.workspace import Project

            project = await db.get(Project, task.project_id)
            assert project is not None
            original_limit = int(project.max_concurrency)
            project.max_concurrency = 1
            await db.commit()

        assert await claim_batch("quota-worker", stage_filter="DEV", limit=5) == []

        async with SessionLocal() as db:
            status = await db.scalar(
                select(ExecutionRecord.status).where(
                    ExecutionRecord.case_id == case_ids[1],
                    ExecutionRecord.task_id == task_id,
                )
            )
            assert status == ExecutionStatus.QUEUED.value
    finally:
        if original_limit is not None:
            async with SessionLocal() as db:
                from billing_qa.models.workspace import Project

                task = await db.get(BatchTask, task_id) if task_id else None
                if task is not None:
                    project = await db.get(Project, task.project_id)
                    if project is not None:
                        project.max_concurrency = original_limit
                        await db.commit()
        await _cleanup(task_id, case_ids)

async def test_prod_retry_request_is_consumed_by_worker_queue(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """INLINE=false 时单用例重试只落 case_retry_request，由 Worker 队列消费。"""
    if not await _db_ready():
        pytest.skip("PostgreSQL 不可用")

    task_id: int | None = None
    case_ids: list[int] | None = None
    try:
        task_id, case_ids = await _create_case_and_task(1)
        case_id = case_ids[0]
        async with SessionLocal() as db:
            task = await db.get(BatchTask, task_id)
            assert task is not None
            task.status = "COMPLETED"
            task.control_state = "FINISHED"
            task.finished_at = now()
            db.add(
                ExecutionRecord(
                    trace_uid=str(uuid.uuid4()),
                    task_id=task_id,
                    case_id=case_id,
                    case_version=1,
                    source="BATCH",
                    status="PASS",
                    attempt_no=1,
                    pass_flag=True,
                    started_at=now(),
                    finished_at=now(),
                )
            )
            await db.commit()

        monkeypatch.setattr(settings, "inline_worker_enabled", False)
        accepted = await scheduler_module.scheduler.retry_cases(
            task_id, [case_id], requested_by="pytest"
        )
        assert accepted == [case_id]
        # 生产 API 不启动进程内 worker。
        assert scheduler_module.scheduler.is_running(task_id) is False

        async with SessionLocal() as db:
            request = await db.scalar(
                select(CaseRetryRequest).where(
                    CaseRetryRequest.task_id == task_id,
                    CaseRetryRequest.case_id == case_id,
                )
            )
            assert request is not None and request.status == "QUEUED"
            task = await db.get(BatchTask, task_id)
            assert task is not None and task.status == "RUNNING"

        assert (
            await promote_retry_requests(stage_filter="DEV", task_ids=[task_id]) == 1
        )
        claims = await claim_batch(
            "retry-verify", stage_filter="DEV", limit=5, task_ids=[task_id]
        )
        claim = next(item for item in claims if item.case_id == case_id)
        assert claim.source == "RETRY" and claim.attempt_no == 2

        async with open_bypass_session() as db:
            record = await db.get(ExecutionRecord, claim.id)
            assert record is not None
            record.status = "PASS"
            record.pass_flag = True
            record.finished_at = now()
            await db.commit()
        await complete_retry_request(task_id, case_id, claim.id)
        await finalize_task(task_id)

        async with SessionLocal() as db:
            request = await db.scalar(
                select(CaseRetryRequest).where(
                    CaseRetryRequest.task_id == task_id,
                    CaseRetryRequest.case_id == case_id,
                )
            )
            assert request is not None and request.status == "DONE"
            task = await db.get(BatchTask, task_id)
            assert task is not None and task.status == "COMPLETED"
    finally:
        await _cleanup(task_id, case_ids)


async def test_prod_abort_all_queued_closes_atomically(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """生产模式下任务全为 QUEUED 时，abort 直接原子收口 ABORTED。"""
    if not await _db_ready():
        pytest.skip("PostgreSQL 不可用")

    task_id: int | None = None
    case_ids: list[int] | None = None
    try:
        task_id, case_ids = await _create_case_and_task(2)
        monkeypatch.setattr(settings, "inline_worker_enabled", False)
        assert await request_task_start(task_id) is True
        async with SessionLocal() as db:
            task = await db.get(BatchTask, task_id)
            assert task is not None and task.status == "RUNNING"
            statuses = list(
                (
                    await db.execute(
                        select(ExecutionRecord.status).where(
                            ExecutionRecord.task_id == task_id
                        )
                    )
                ).scalars()
            )
            assert statuses == ["QUEUED", "QUEUED"]

        await scheduler_module.scheduler.abort(task_id)

        async with SessionLocal() as db:
            task = await db.get(BatchTask, task_id)
            assert task is not None
            assert task.status == "ABORTED"
            assert task.control_state == "ABORTED"
            statuses = list(
                (
                    await db.execute(
                        select(ExecutionRecord.status).where(
                            ExecutionRecord.task_id == task_id
                        )
                    )
                ).scalars()
            )
            assert statuses and all(item == "ABORTED" for item in statuses)
    finally:
        await _cleanup(task_id, case_ids)


async def test_concurrency_slot_renews_and_prunes_expired_members(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """槽位可续期；崩溃/过期成员在下一次抢占时被剪除。"""
    monkeypatch.setattr(control_store, "_redis", None)
    monkeypatch.setattr(control_store, "_connected", False)
    key = f"slot-{uuid.uuid4().hex[:8]}"
    holder_a, holder_b = "worker-a:1", "worker-b:2"
    try:
        assert await control_store.acquire_concurrency_slot(
            "verify", key, 1, 0.2, holder_a
        )
        assert not await control_store.acquire_concurrency_slot(
            "verify", key, 1, 0.2, holder_b
        )
        assert await control_store.renew_concurrency_slot(
            "verify", key, 0.2, holder_a
        )
        await asyncio.sleep(0.05)
        assert not await control_store.acquire_concurrency_slot(
            "verify", key, 1, 0.2, holder_b
        )
        await control_store.release_concurrency_slot("verify", key, holder_a)
        assert await control_store.acquire_concurrency_slot(
            "verify", key, 1, 0.2, holder_b
        )
        await control_store.release_concurrency_slot("verify", key, holder_b)

        # 不续期时，过期成员在下一个抢占者到来时被自动清理。
        assert await control_store.acquire_concurrency_slot(
            "verify", key, 1, 0.05, holder_a
        )
        await asyncio.sleep(0.08)
        assert await control_store.acquire_concurrency_slot(
            "verify", key, 1, 0.2, holder_b
        )
        await control_store.release_concurrency_slot("verify", key, holder_b)
    finally:
        await control_store.release_concurrency_slot("verify", key, holder_a)
        await control_store.release_concurrency_slot("verify", key, holder_b)
