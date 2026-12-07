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
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy import delete, func, select, text, update

from agent_eval.core.config import settings
from agent_eval.core.control_store import control_store
from agent_eval.db.base import now
from agent_eval.db.session import SessionLocal, open_bypass_session
from agent_eval.models.enums import ExecutionStatus
from agent_eval.models.execution import ExecutionRecord, JudgeResult
from agent_eval.models.task import BatchTask
from agent_eval.models.task_retry import CaseRetryRequest
from agent_eval.models.test_case import TestCase
from agent_eval.services.engine import queue as queue_module
from agent_eval.services.engine import scheduler as scheduler_module
from agent_eval.services.engine.executor import (
    CaseExecutor,
    LeaseLostError,
    RunOutcome,
    _ExecutionFence,
    _RunProgress,
)
from agent_eval.services.engine.judge import JudgeOutcome
from agent_eval.services.engine.queue import (
    WorkerRunner,
    claim_batch,
    complete_retry_request,
    finalize_task,
    promote_retry_requests,
    reclaim_orphans,
    release_slots,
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
            from agent_eval.models.workspace import Project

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
                from agent_eval.models.workspace import Project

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


async def test_fair_claim_skips_saturated_project_head_of_line(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """项目 A 占满并发且排队大量用例时，项目 B 仍能在同批次被抢占。"""
    if not await _db_ready():
        pytest.skip("PostgreSQL 不可用")
    from agent_eval.models.workspace import Project

    monkeypatch.setattr(control_store, "_redis", None)
    monkeypatch.setattr(control_store, "_connected", False)
    project_a_id: int | None = None
    project_b_id: int | None = None
    case_id: int | None = None
    task_ids: list[int] = []
    original_limit: int | None = None
    execution_ids: list[int] = []
    holders = ["other-worker:1", "other-worker:2"]
    try:
        async with open_bypass_session() as db:
            project_a = (
                await db.execute(select(Project).where(Project.code == "ask-cause-dev"))
            ).scalar_one()
            project_b = (
                await db.execute(select(Project).where(Project.code == "ask-cause-qa"))
            ).scalar_one()
            project_a_id, project_b_id = int(project_a.id), int(project_b.id)
            case = TestCase(
                project_id=project_a_id,
                code=f"FAIR-{uuid.uuid4().hex[:8]}",
                name="公平抢占用例",
                case_type="SINGLE",
                status="ACTIVE",
                current_version=1,
            )
            db.add(case)
            await db.flush()
            case_id = int(case.id)
            task_a = BatchTask(
                project_id=project_a_id,
                code=f"FAIR-A-{uuid.uuid4().hex[:8]}",
                name="公平抢占任务 A",
                status="RUNNING",
                control_state="RUNNING",
                case_ids=[case_id],
                total_cases=12,
                concurrency=20,
            )
            task_b = BatchTask(
                project_id=project_b_id,
                code=f"FAIR-B-{uuid.uuid4().hex[:8]}",
                name="公平抢占任务 B",
                status="RUNNING",
                control_state="RUNNING",
                case_ids=[case_id],
                total_cases=1,
                concurrency=20,
            )
            db.add_all([task_a, task_b])
            await db.flush()
            task_ids = [int(task_a.id), int(task_b.id)]
            for _ in range(12):
                record = ExecutionRecord(
                    project_id=project_a_id,
                    project_stage="DEV",
                    trace_uid=str(uuid.uuid4()),
                    task_id=int(task_a.id),
                    case_id=case_id,
                    case_version=1,
                    source="BATCH",
                    status="QUEUED",
                    attempt_no=1,
                    started_at=now(),
                )
                db.add(record)
                execution_ids.append(record)
            b_record = ExecutionRecord(
                project_id=project_b_id,
                project_stage="QA",
                trace_uid=str(uuid.uuid4()),
                task_id=int(task_b.id),
                case_id=case_id,
                case_version=1,
                source="BATCH",
                status="QUEUED",
                attempt_no=1,
                started_at=now(),
            )
            db.add(b_record)
            execution_ids.append(b_record)
            original_limit = int(project_a.max_concurrency)
            project_a.max_concurrency = 2
            await db.commit()
            b_execution_id = int(b_record.id)

        # 模拟项目 A 的两个并发槽位已被其他 Worker 占满。
        for holder in holders:
            assert await control_store.acquire_concurrency_slot(
                "project", project_a_id, 2, 60, holder
            )
        claims = await claim_batch(
            "fair-worker", stage_filter="ALL", limit=1, task_ids=task_ids
        )
        assert [item.id for item in claims] == [b_execution_id]
    finally:
        for holder in holders:
            if project_a_id is not None:
                await control_store.release_concurrency_slot(
                    "project", project_a_id, holder
                )
        async with open_bypass_session() as db:
            if original_limit is not None and project_a_id is not None:
                project = await db.get(Project, project_a_id)
                if project is not None:
                    project.max_concurrency = original_limit
            if execution_ids:
                await db.execute(
                    delete(ExecutionRecord).where(
                        ExecutionRecord.id.in_(
                            [int(item.id) for item in execution_ids]
                        )
                    )
                )
            if task_ids:
                await db.execute(
                    delete(BatchTask).where(BatchTask.id.in_(task_ids))
                )
            if case_id is not None:
                await db.execute(delete(TestCase).where(TestCase.id == case_id))
            await db.commit()


async def test_claim_batch_commit_error_releases_redis_slots(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """DB 提交异常时必须归还已借出的 Redis 并发槽位，避免永久泄漏。"""
    if not await _db_ready():
        pytest.skip("PostgreSQL 不可用")
    from sqlalchemy.ext.asyncio import AsyncSession

    from agent_eval.models.workspace import Project

    monkeypatch.setattr(control_store, "_redis", None)
    monkeypatch.setattr(control_store, "_connected", False)
    project_id: int | None = None
    execution_id: int | None = None
    case_id: int | None = None
    task_id: int | None = None
    original_commit = AsyncSession.commit
    try:
        async with open_bypass_session() as db:
            project = (
                await db.execute(select(Project).where(Project.code == "ask-cause-dev"))
            ).scalar_one()
            project_id = int(project.id)
            case = TestCase(
                project_id=project_id,
                code=f"LEAK-{uuid.uuid4().hex[:8]}",
                name="槽位泄漏用例",
                case_type="SINGLE",
                status="ACTIVE",
                current_version=1,
            )
            db.add(case)
            await db.flush()
            case_id = int(case.id)
            task = BatchTask(
                project_id=project_id,
                code=f"LEAK-T-{uuid.uuid4().hex[:8]}",
                name="槽位泄漏任务",
                status="RUNNING",
                control_state="RUNNING",
                case_ids=[case_id],
                total_cases=1,
                concurrency=10,
            )
            db.add(task)
            await db.flush()
            task_id = int(task.id)
            record = ExecutionRecord(
                project_id=project_id,
                project_stage="DEV",
                trace_uid=str(uuid.uuid4()),
                task_id=task_id,
                case_id=case_id,
                case_version=1,
                source="BATCH",
                status="QUEUED",
                attempt_no=1,
                started_at=now(),
            )
            db.add(record)
            await db.commit()
            execution_id = int(record.id)

        async def _boom(self: AsyncSession) -> None:
            raise RuntimeError("simulated commit failure")

        monkeypatch.setattr(AsyncSession, "commit", _boom)
        with pytest.raises(RuntimeError):
            await claim_batch(
                "leak-worker",
                stage_filter="DEV",
                limit=1,
                task_ids=[task_id] if task_id is not None else None,
            )
        monkeypatch.setattr(AsyncSession, "commit", original_commit)

        # 只校验本 Worker 借出的槽位已归还；项目可能还有其它测试遗留的 holder。
        slot_key = control_store._slot_key("project", project_id)
        holders = control_store._local_slots.get(slot_key, {})
        assert not any(holder.startswith("leak-worker:") for holder in holders)
    finally:
        monkeypatch.setattr(AsyncSession, "commit", original_commit)
        async with open_bypass_session() as db:
            if execution_id is not None:
                await db.execute(
                    delete(ExecutionRecord).where(ExecutionRecord.id == execution_id)
                )
            if task_id is not None:
                await db.execute(delete(BatchTask).where(BatchTask.id == task_id))
            if case_id is not None:
                await db.execute(delete(TestCase).where(TestCase.id == case_id))
            await db.commit()


async def test_dispatch_plan_enqueues_instead_of_inline_execution(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """INLINE=false 时到期计划只写 QUEUED，不在 cron 进程内直接执行。"""
    if not await _db_ready():
        pytest.skip("PostgreSQL 不可用")
    from agent_eval.models.workspace import Project
    from agent_eval.services.engine.schedule import _dispatch_plan

    monkeypatch.setattr(settings, "inline_worker_enabled", False)
    plan_id: int | None = None
    case_id: int | None = None
    try:
        async with open_bypass_session() as db:
            project = (
                await db.execute(select(Project).where(Project.code == "ask-bill-dev"))
            ).scalar_one()
            project_id = int(project.id)
            case = TestCase(
                project_id=project_id,
                code=f"SCHED-{uuid.uuid4().hex[:8]}",
                name="定时派发用例",
                case_type="SINGLE",
                status="ACTIVE",
                current_version=1,
            )
            db.add(case)
            await db.flush()
            case_id = int(case.id)
            now_value = now()
            plan = BatchTask(
                project_id=project_id,
                code=f"SCHED-T-{uuid.uuid4().hex[:8]}",
                name="定时派发计划",
                status="SCHEDULED",
                task_role="PLAN",
                control_state="RUNNING",
                case_ids=[int(case.id)],
                total_cases=1,
                concurrency=1,
                schedule_type="SCHEDULED",
                schedule_active=True,
                scheduled_at=now_value,
                next_run_at=now_value,
            )
            db.add(plan)
            await db.commit()
            plan_id = int(plan.id)
            moment = plan.next_run_at
            started: list[int] = []
            await _dispatch_plan(db, plan, now_value, started, moment=moment)
            assert started, "应派生出可入队的执行批次"

        async with open_bypass_session() as db:
            runs = (
                await db.execute(
                    select(BatchTask).where(BatchTask.schedule_source_id == plan_id)
                )
            ).scalars().all()
            assert runs
            run_ids = [int(item.id) for item in runs]
            statuses = list(
                (
                    await db.execute(
                        select(ExecutionRecord.status).where(
                            ExecutionRecord.task_id.in_(run_ids)
                        )
                    )
                ).scalars()
            )
            assert statuses == ["QUEUED"]
    finally:
        async with open_bypass_session() as db:
            if plan_id is not None:
                run_ids = list(
                    (
                        await db.execute(
                            select(BatchTask.id).where(
                                BatchTask.schedule_source_id == plan_id
                            )
                        )
                    ).scalars()
                )
                if run_ids:
                    await db.execute(
                        delete(ExecutionRecord).where(
                            ExecutionRecord.task_id.in_(run_ids)
                        )
                    )
                    await db.execute(
                        delete(BatchTask).where(BatchTask.id.in_(run_ids))
                    )
                await db.execute(delete(BatchTask).where(BatchTask.id == plan_id))
                if case_id is not None:
                    await db.execute(delete(TestCase).where(TestCase.id == case_id))
                await db.commit()

# ---------------------------------------------------------------------- #
# WP-01：生产角色隔离与队列防重复（P0-01 / P1-04 / P1-02）
# ---------------------------------------------------------------------- #


async def _seed_execution(
    task_id: int,
    case_id: int,
    *,
    status: str,
    source: str = "BATCH",
    attempt_no: int = 1,
    claimed_by: str | None = None,
    lease_delta: timedelta | None = None,
    started_delta: timedelta | None = None,
) -> int:
    # SessionLocal 会按默认项目自动注入 project_id（bypass 会话不会）。
    async with SessionLocal() as db:
        record = ExecutionRecord(
            trace_uid=str(uuid.uuid4()),
            task_id=task_id,
            case_id=case_id,
            case_version=1,
            source=source,
            status=status,
            attempt_no=attempt_no,
            claimed_by_worker_id=claimed_by,
            lease_until=(now() + lease_delta) if lease_delta is not None else None,
            started_at=now() + (started_delta or timedelta(0)),
            finished_at=None
            if status in {"QUEUED", "RUNNING", "PENDING"}
            else now(),
        )
        db.add(record)
        await db.commit()
        return int(record.id)


async def _retry_requests(task_id: int) -> list[CaseRetryRequest]:
    async with open_bypass_session() as db:
        return list(
            (
                await db.execute(
                    select(CaseRetryRequest)
                    .where(CaseRetryRequest.task_id == task_id)
                    .order_by(CaseRetryRequest.id)
                )
            )
            .scalars()
            .all()
        )


async def _set_task(task_id: int, **values: Any) -> None:
    async with open_bypass_session() as db:
        task = await db.get(BatchTask, task_id)
        assert task is not None
        for key, value in values.items():
            setattr(task, key, value)
        await db.commit()


async def _bump_project_concurrency(task_id: int, limit: int = 20) -> int:
    """临时抬高项目并发上限并返回原值。

    同文件中部分存量用例会留下 90s TTL 的并发槽位成员；多 Worker 并行的围栏用例
    需要足够槽位，避免被前序用例的残留槽位误伤。
    """
    from agent_eval.models.workspace import Project

    async with open_bypass_session() as db:
        task = await db.get(BatchTask, task_id)
        assert task is not None
        project = await db.get(Project, task.project_id)
        assert project is not None
        original = int(project.max_concurrency or 1)
        project.max_concurrency = max(original, limit)
        await db.commit()
        return original


async def _restore_project_concurrency(task_id: int, original: int) -> None:
    from agent_eval.models.workspace import Project

    async with open_bypass_session() as db:
        task = await db.get(BatchTask, task_id)
        if task is None:
            return
        project = await db.get(Project, task.project_id)
        if project is not None:
            project.max_concurrency = original
            await db.commit()


async def test_p0_01_resume_case_retries_is_noop_in_worker_queue_mode(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """INLINE=false 时 cron 的 resume_case_retries 不得重置请求、收口在途执行或内联重跑。"""
    if not await _db_ready():
        pytest.skip("PostgreSQL 不可用")

    task_id: int | None = None
    case_ids: list[int] | None = None
    inline_runs = 0

    async def _spy_run(self: Any, *_args: Any, **_kwargs: Any) -> None:
        nonlocal inline_runs
        inline_runs += 1

    monkeypatch.setattr(scheduler_module.BatchScheduler, "_run", _spy_run)
    monkeypatch.setattr(scheduler_module.BatchScheduler, "_run_case_retries", _spy_run)
    try:
        task_id, case_ids = await _create_case_and_task(3)
        running_case, queued_case, other_case = case_ids
        await _set_task(task_id, status="RUNNING", control_state="RUNNING")
        # Worker 在途：请求 RUNNING + 对应执行 RUNNING（租约未过期）
        await _seed_execution(
            task_id,
            running_case,
            status="RUNNING",
            source="RETRY",
            claimed_by="live-worker",
            lease_delta=timedelta(seconds=60),
        )
        await _seed_execution(task_id, other_case, status="PASS")
        async with SessionLocal() as db:
            db.add_all(
                [
                    CaseRetryRequest(
                        task_id=task_id,
                        case_id=running_case,
                        status="RUNNING",
                        started_at=now() - timedelta(seconds=5),
                        origin_task_status="ABORTED",
                    ),
                    CaseRetryRequest(
                        task_id=task_id,
                        case_id=queued_case,
                        status="QUEUED",
                        origin_task_status="ABORTED",
                    ),
                ]
            )
            await db.commit()

        monkeypatch.setattr(settings, "inline_worker_enabled", False)
        # 生产模式下任务级锁 / DB run_token 均无人持有：这正是缺陷触发条件。
        assert await scheduler_module.scheduler.resume_case_retries() == []

        requests = await _retry_requests(task_id)
        assert [(item.case_id, item.status) for item in requests] == [
            (running_case, "RUNNING"),
            (queued_case, "QUEUED"),
        ]
        executions = {record.case_id: record for record in await _executions(task_id)}
        assert executions[running_case].status == ExecutionStatus.RUNNING.value
        assert executions[running_case].claimed_by_worker_id == "live-worker"
        assert executions[other_case].status == ExecutionStatus.PASS.value
        assert not scheduler_module.scheduler._workers
        assert scheduler_module.scheduler.is_running(task_id) is False
        assert inline_runs == 0
        async with SessionLocal() as db:
            task = await db.get(BatchTask, task_id)
            assert task is not None and task.status == "RUNNING"
    finally:
        await scheduler_module.scheduler.shutdown()
        await _cleanup(task_id, case_ids)


async def test_p1_04_reconcile_stale_retry_requests_uses_execution_lease_not_task_lock(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """队列侧按用例级事实收口僵死 RUNNING 重试请求，而不是靠任务锁判定。"""
    if not await _db_ready():
        pytest.skip("PostgreSQL 不可用")

    task_id: int | None = None
    case_ids: list[int] | None = None
    try:
        task_id, case_ids = await _create_case_and_task(3)
        done_case, requeue_case, active_case = case_ids
        await _set_task(task_id, status="RUNNING", control_state="RUNNING")
        # 1) Worker 已跑完但 complete_retry_request 未执行（崩溃窗口）
        await _seed_execution(
            task_id, done_case, status="PASS", source="RETRY", attempt_no=2
        )
        # 2) 从未产生执行记录且已超过宽限期
        # 3) 仍有活跃执行：必须保持不动
        await _seed_execution(
            task_id,
            active_case,
            status="RUNNING",
            source="RETRY",
            claimed_by="live-worker",
            lease_delta=timedelta(seconds=60),
        )
        async with SessionLocal() as db:
            db.add_all(
                [
                    CaseRetryRequest(
                        task_id=task_id,
                        case_id=done_case,
                        status="RUNNING",
                        started_at=now() - timedelta(minutes=30),
                    ),
                    CaseRetryRequest(
                        task_id=task_id,
                        case_id=requeue_case,
                        status="RUNNING",
                        started_at=now() - timedelta(minutes=30),
                    ),
                    CaseRetryRequest(
                        task_id=task_id,
                        case_id=active_case,
                        status="RUNNING",
                        started_at=now() - timedelta(minutes=30),
                    ),
                ]
            )
            await db.commit()

        monkeypatch.setattr(settings, "inline_worker_enabled", False)
        reconciled = await queue_module.reconcile_stale_retry_requests()
        assert reconciled == 2

        requests = {item.case_id: item for item in await _retry_requests(task_id)}
        assert requests[done_case].status == "DONE"
        assert requests[done_case].finished_at is not None
        assert requests[requeue_case].status == "QUEUED"
        assert requests[requeue_case].started_at is None
        assert requests[active_case].status == "RUNNING"
        executions = {record.case_id: record for record in await _executions(task_id)}
        assert executions[active_case].status == ExecutionStatus.RUNNING.value
        assert executions[active_case].claimed_by_worker_id == "live-worker"
    finally:
        await _cleanup(task_id, case_ids)


async def test_p1_04_reclaim_orphans_covers_leaseless_leftover_in_queue_mode(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """队列模式回收 lease_until IS NULL 且超过硬超时的遗留 RUNNING 记录。"""
    if not await _db_ready():
        pytest.skip("PostgreSQL 不可用")

    task_id: int | None = None
    case_ids: list[int] | None = None
    original_timeout = settings.case_hard_timeout_seconds
    try:
        task_id, case_ids = await _create_case_and_task(2)
        stale_case, fresh_case = case_ids
        await _set_task(task_id, status="RUNNING", control_state="RUNNING")
        stale_id = await _seed_execution(
            task_id,
            stale_case,
            status="RUNNING",
            started_delta=timedelta(hours=-2),
        )
        fresh_id = await _seed_execution(
            task_id, fresh_case, status="RUNNING", started_delta=timedelta(seconds=-1)
        )
        monkeypatch.setattr(settings, "inline_worker_enabled", False)
        monkeypatch.setattr(settings, "case_hard_timeout_seconds", 60)

        assert await reclaim_orphans(limit=10, max_reclaims=2) == [stale_id]

        async with open_bypass_session() as db:
            stale = await db.get(ExecutionRecord, stale_id)
            fresh = await db.get(ExecutionRecord, fresh_id)
            assert stale is not None and stale.status == ExecutionStatus.QUEUED.value
            assert stale.reclaim_count == 1
            assert fresh is not None and fresh.status == ExecutionStatus.RUNNING.value
    finally:
        monkeypatch.setattr(settings, "case_hard_timeout_seconds", original_timeout)
        await _cleanup(task_id, case_ids)


async def test_p1_04_continue_failed_round_enqueues_instead_of_inline_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """INLINE=false 时「跳过失败轮」只入队，不在 API 进程内联跑下一轮。"""
    if not await _db_ready():
        pytest.skip("PostgreSQL 不可用")

    task_id: int | None = None
    case_ids: list[int] | None = None
    inline_runs = 0

    async def _spy_run(self: Any, *_args: Any, **_kwargs: Any) -> None:
        nonlocal inline_runs
        inline_runs += 1

    monkeypatch.setattr(scheduler_module.BatchScheduler, "_run", _spy_run)
    monkeypatch.setattr(settings, "inline_worker_enabled", False)
    try:
        task_id, case_ids = await _create_case_and_task(1)
        await _seed_execution(task_id, case_ids[0], status="ERROR", attempt_no=1)
        await _set_task(
            task_id,
            status="FAILED",
            control_state="FAILED",
            repeat_rounds=2,
            round_index=1,
            schedule_active=True,
            finished_at=now(),
        )

        next_id = await scheduler_module.scheduler.continue_failed_round(task_id)
        assert next_id is not None and next_id != task_id

        async with SessionLocal() as db:
            nxt = await db.get(BatchTask, next_id)
            assert nxt is not None and nxt.round_prev_id == task_id
            assert str(nxt.status) == "RUNNING"
            statuses = list(
                (
                    await db.execute(
                        select(ExecutionRecord.status).where(
                            ExecutionRecord.task_id == next_id
                        )
                    )
                ).scalars()
            )
            assert statuses == ["QUEUED"]
        assert inline_runs == 0
        assert not scheduler_module.scheduler._workers
        assert scheduler_module.scheduler.is_running(next_id) is False
    finally:
        await scheduler_module.scheduler.shutdown()
        if task_id is not None:
            async with open_bypass_session() as db:
                await db.execute(
                    delete(ExecutionRecord).where(
                        ExecutionRecord.task_id.in_(
                            select(BatchTask.id).where(
                                BatchTask.schedule_source_id == task_id
                            )
                        )
                    )
                )
                await db.execute(
                    delete(BatchTask).where(
                        BatchTask.schedule_source_id == task_id
                    )
                )
                await db.commit()
        await _cleanup(task_id, case_ids)


async def test_p1_04_adopt_running_task_without_active_execution_enqueues_only(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """INLINE=false 时无活跃执行的 RUNNING 任务：只生成 QUEUED，不内联 _run。"""
    if not await _db_ready():
        pytest.skip("PostgreSQL 不可用")

    task_id: int | None = None
    case_ids: list[int] | None = None
    inline_runs = 0

    async def _spy_run(self: Any, *_args: Any, **_kwargs: Any) -> None:
        nonlocal inline_runs
        inline_runs += 1

    monkeypatch.setattr(scheduler_module.BatchScheduler, "_run", _spy_run)
    monkeypatch.setattr(settings, "inline_worker_enabled", False)
    try:
        task_id, case_ids = await _create_case_and_task(2)
        passed_case, aborted_case = case_ids
        await _seed_execution(task_id, passed_case, status="PASS")
        await _seed_execution(task_id, aborted_case, status="ABORTED")
        await _set_task(task_id, status="RUNNING", control_state="RUNNING")
        await control_store.set_state(task_id, "RUNNING")

        adopted = await scheduler_module.scheduler.adopt_interrupted_tasks()
        assert adopted == [task_id]

        executions = {record.case_id: record for record in await _executions(task_id)}
        # 已通过的用例保持原结果；未完成用例被重新入队交由 Worker 执行。
        assert executions[passed_case].status == ExecutionStatus.PASS.value
        requeued = [r for r in executions.values() if r.source == "RESUME"]
        assert len(requeued) == 1 and requeued[0].case_id == aborted_case
        assert requeued[0].status == ExecutionStatus.QUEUED.value
        assert inline_runs == 0
        assert not scheduler_module.scheduler._workers
        assert scheduler_module.scheduler.is_running(task_id) is False
        async with SessionLocal() as db:
            task = await db.get(BatchTask, task_id)
            assert task is not None and task.status == "RUNNING"
            # 接管后任务级锁与 DB 运行租约必须已释放，否则后续无法启动。
            assert task.run_token is None
    finally:
        await scheduler_module.scheduler.shutdown()
        await _cleanup(task_id, case_ids)


async def test_p1_04_adopt_running_task_all_finished_closes_without_inline_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """INLINE=false 时全部用例已有终态的 RUNNING 任务：finalize 收口，不内联。"""
    if not await _db_ready():
        pytest.skip("PostgreSQL 不可用")

    task_id: int | None = None
    case_ids: list[int] | None = None
    inline_runs = 0

    async def _spy_run(self: Any, *_args: Any, **_kwargs: Any) -> None:
        nonlocal inline_runs
        inline_runs += 1

    monkeypatch.setattr(scheduler_module.BatchScheduler, "_run", _spy_run)
    monkeypatch.setattr(settings, "inline_worker_enabled", False)
    try:
        task_id, case_ids = await _create_case_and_task(2)
        for case_id in case_ids:
            await _seed_execution(task_id, case_id, status="PASS")
        await _set_task(task_id, status="RUNNING", control_state="RUNNING", finished_at=None)
        await control_store.set_state(task_id, "RUNNING")

        adopted = await scheduler_module.scheduler.adopt_interrupted_tasks()
        assert adopted == [task_id]
        assert inline_runs == 0
        assert not scheduler_module.scheduler._workers
        async with SessionLocal() as db:
            task = await db.get(BatchTask, task_id)
            assert task is not None and task.status == "COMPLETED"
            assert task.control_state == "FINISHED"
            assert task.run_token is None
        assert await control_store.get_state(task_id) == "FINISHED"
    finally:
        await scheduler_module.scheduler.shutdown()
        await _cleanup(task_id, case_ids)


async def test_p1_02_partial_case_retry_on_aborted_task_keeps_aborted_and_no_next_round(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """ABORTED 任务有 2 条 ABORTED 用例、仅重试 1 条：收口后仍 ABORTED、不派生下一轮、可续做。"""
    if not await _db_ready():
        pytest.skip("PostgreSQL 不可用")

    task_id: int | None = None
    case_ids: list[int] | None = None
    try:
        task_id, case_ids = await _create_case_and_task(3)
        passed_case, retry_case, still_aborted_case = case_ids
        await _seed_execution(task_id, passed_case, status="PASS")
        await _seed_execution(task_id, retry_case, status="ABORTED")
        await _seed_execution(task_id, still_aborted_case, status="ABORTED")
        await _set_task(
            task_id,
            status="ABORTED",
            control_state="ABORTED",
            repeat_rounds=2,
            round_index=1,
            schedule_active=True,
            finished_at=now(),
        )
        await control_store.set_state(task_id, "ABORTED")

        monkeypatch.setattr(settings, "inline_worker_enabled", False)
        accepted = await scheduler_module.scheduler.retry_cases(
            task_id, [retry_case], requested_by="pytest"
        )
        assert accepted == [retry_case]
        requests = await _retry_requests(task_id)
        assert len(requests) == 1 and requests[0].origin_task_status == "ABORTED"

        assert await promote_retry_requests(stage_filter="DEV", task_ids=[task_id]) == 1
        claims = await claim_batch("retry-p1-02", stage_filter="DEV", limit=5, task_ids=[task_id])
        claim = next(item for item in claims if item.case_id == retry_case)
        async with open_bypass_session() as db:
            record = await db.get(ExecutionRecord, claim.id)
            assert record is not None
            record.status = "PASS"
            record.pass_flag = True
            record.finished_at = now()
            await db.commit()
        await complete_retry_request(task_id, retry_case, claim.id)
        await release_slots(claim, "retry-p1-02")
        final_status = await finalize_task(task_id)

        assert final_status == "ABORTED"
        async with SessionLocal() as db:
            task = await db.get(BatchTask, task_id)
            assert task is not None
            assert task.status == "ABORTED"
            assert task.control_state == "ABORTED"
            assert task.finished_at is not None
            nxt = await db.scalar(
                select(BatchTask.id).where(BatchTask.round_prev_id == task_id)
            )
            assert nxt is None, "未完成任务不得派生下一轮"
        assert await control_store.get_state(task_id) == "ABORTED"
        assert (await _retry_requests(task_id))[0].status == "DONE"
        # 任务保持可续做：resume 入队仍未完成的 1 条 ABORTED 用例，已判定的保持不变。
        assert await request_task_start(task_id, resume=True) is True
        async with SessionLocal() as db:
            task = await db.get(BatchTask, task_id)
            assert task is not None and task.status == "RUNNING"
            queued = list(
                (
                    await db.execute(
                        select(ExecutionRecord.case_id).where(
                            ExecutionRecord.task_id == task_id,
                            ExecutionRecord.status == "QUEUED",
                        )
                    )
                ).scalars()
            )
            assert queued == [still_aborted_case]
    finally:
        await _cleanup(task_id, case_ids)

# ---------------------------------------------------------------------- #
# WP-02：用例级 Fencing 与远端 Abort（P0-03 / P1-01）
# ---------------------------------------------------------------------- #


def _outcome(status: str, *, score: float, judge_name: str) -> RunOutcome:
    return RunOutcome(
        status=status,
        pass_flag=status == "PASS",
        total_score=score,
        termination_status="COMPLETED",
        turns_used=1,
        latency_ms=10.0,
        ttft_ms=5.0,
        simulator_tokens=1,
        judge_tokens=1,
        rule_result={"ok": True},
        judge_result={"passed": status == "PASS"},
        judges=[
            JudgeOutcome(
                model_id=None,
                model_name=judge_name,
                pass_flag=status == "PASS",
                total_score=score,
                dimension_scores={"accuracy": score},
                error_tags=[],
                reason=f"{judge_name} verdict",
                raw_response={"score": score},
                judge_prompt="prompt",
            )
        ],
        fact_results=[
            {
                "fact_id": "amount",
                "kind": "scalar",
                "label": "金额",
                "expected": 100,
                "actual": 100,
                "passed": True,
                "is_gate": True,
            }
        ],
    )


async def _child_counts(execution_id: int) -> dict[str, int]:
    from agent_eval.models.execution import JudgeResult, TurnTrace
    from agent_eval.models.gold_query import FactResult

    async with open_bypass_session() as db:
        return {
            "judge": int(
                await db.scalar(
                    select(func.count(JudgeResult.id)).where(
                        JudgeResult.execution_id == execution_id
                    )
                )
                or 0
            ),
            "fact": int(
                await db.scalar(
                    select(func.count(FactResult.id)).where(
                        FactResult.execution_id == execution_id
                    )
                )
                or 0
            ),
            "turn": int(
                await db.scalar(
                    select(func.count(TurnTrace.id)).where(
                        TurnTrace.execution_id == execution_id
                    )
                )
                or 0
            ),
        }


async def _expire_lease(execution_id: int) -> None:
    async with open_bypass_session() as db:
        await db.execute(
            update(ExecutionRecord)
            .where(ExecutionRecord.id == execution_id)
            .values(lease_until=now() - timedelta(seconds=1))
        )
        await db.commit()


async def test_p0_03_late_writes_from_reclaimed_worker_are_discarded(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """租约过期被回收并由 Worker B 接管完成后，Worker A 晚到的回写必须被围栏丢弃。"""
    if not await _db_ready():
        pytest.skip("PostgreSQL 不可用")

    task_id: int | None = None
    case_ids: list[int] | None = None
    original_limit: int | None = None
    monkeypatch.setattr(settings, "inline_worker_enabled", False)
    try:
        task_id, case_ids = await _create_case_and_task(1)
        original_limit = await _bump_project_concurrency(task_id)
        assert await request_task_start(task_id) is True
        (claim_a,) = await claim_batch("worker-A", stage_filter="DEV", limit=1, task_ids=[task_id])
        assert claim_a.reclaim_count == 0
        execution_id = claim_a.id

        # A 卡顿超过租约 → cron/Worker 回收重排 → B 抢占（reclaim_count 递增为新 token）。
        await _expire_lease(execution_id)
        # A 的 Redis 槽位由 TTL 过期；这里模拟其已释放，避免占用项目配额。
        await release_slots(claim_a, "worker-A")
        assert await reclaim_orphans(limit=10) == [execution_id]
        (claim_b,) = await claim_batch("worker-B", stage_filter="DEV", limit=1, task_ids=[task_id])
        assert claim_b.reclaim_count == 1

        ctx = SimpleNamespace(simulator_prompt_version=1, judge_prompt_version=1)
        progress_b = _RunProgress(
            task_id=task_id, fence=_ExecutionFence(worker_id="worker-B", reclaim_count=1)
        )
        progress_a = _RunProgress(
            task_id=task_id, fence=_ExecutionFence(worker_id="worker-A", reclaim_count=0)
        )
        executor = CaseExecutor()
        assert (
            await executor._finalize(
                execution_id, _outcome("PASS", score=95, judge_name="judge-B"), ctx, progress=progress_b
            )
            is True
        )
        assert await _child_counts(execution_id) == {"judge": 1, "fact": 1, "turn": 0}

        # Worker A 晚到：终态回写、错误回写、轮次写入全部被拒绝。
        assert (
            await executor._finalize(
                execution_id, _outcome("FAIL", score=10, judge_name="judge-A"), ctx, progress=progress_a
            )
            is False
        )
        await executor._mark_error(
            execution_id, RuntimeError("A late failure"), progress=progress_a
        )
        with pytest.raises(LeaseLostError):
            await executor._save_turn(
                execution_id,
                {"turn_index": 0, "query": "q", "input_source": "STATIC", "final_answer": "a"},
                progress=progress_a,
            )

        async with open_bypass_session() as db:
            record = await db.get(ExecutionRecord, execution_id)
            assert record is not None
            assert record.status == ExecutionStatus.PASS.value
            assert record.pass_flag is True
            assert record.total_score == 95
            assert record.claimed_by_worker_id == "worker-B"
            assert record.error_message is None
        assert await _child_counts(execution_id) == {"judge": 1, "fact": 1, "turn": 0}
        async with open_bypass_session() as db:
            judge_rows = (
                await db.execute(
                    select(JudgeResult.model_name).where(
                        JudgeResult.execution_id == execution_id
                    )
                )
            ).scalars().all()
        assert judge_rows == ["judge-B"]
        await release_slots(claim_b, "worker-B")
    finally:
        if task_id is not None and original_limit is not None:
            await _restore_project_concurrency(task_id, original_limit)
        await _cleanup(task_id, case_ids)


async def test_p0_03_aborted_execution_is_final_and_cannot_be_overwritten(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """ABORTED 为不可逆终态：队列围栏与内联围栏下 _finalize / _mark_error 均无法覆写。"""
    if not await _db_ready():
        pytest.skip("PostgreSQL 不可用")

    task_id: int | None = None
    case_ids: list[int] | None = None
    original_limit: int | None = None
    monkeypatch.setattr(settings, "inline_worker_enabled", False)
    try:
        task_id, case_ids = await _create_case_and_task(1)
        original_limit = await _bump_project_concurrency(task_id)
        assert await request_task_start(task_id) is True
        (claim,) = await claim_batch("worker-A", stage_filter="DEV", limit=1, task_ids=[task_id])
        execution_id = claim.id
        await scheduler_module.scheduler.abort(task_id)
        async with open_bypass_session() as db:
            record = await db.get(ExecutionRecord, execution_id)
            assert record is not None and record.status == ExecutionStatus.ABORTED.value

        ctx = SimpleNamespace(simulator_prompt_version=1, judge_prompt_version=1)
        executor = CaseExecutor()
        fenced = _RunProgress(
            task_id=task_id, fence=_ExecutionFence(worker_id="worker-A", reclaim_count=0)
        )
        assert (
            await executor._finalize(
                execution_id, _outcome("PASS", score=100, judge_name="judge-A"), ctx, progress=fenced
            )
            is False
        )
        # 内联路径（无围栏）同样不得把 ABORTED 覆写回 PASS。
        assert (
            await executor._finalize(
                execution_id, _outcome("PASS", score=100, judge_name="judge-inline"), ctx
            )
            is False
        )
        await executor._mark_error(execution_id, RuntimeError("boom"), progress=fenced)
        async with open_bypass_session() as db:
            record = await db.get(ExecutionRecord, execution_id)
            assert record is not None
            assert record.status == ExecutionStatus.ABORTED.value
            assert record.pass_flag is not True
        assert await _child_counts(execution_id) == {"judge": 0, "fact": 0, "turn": 0}
        await release_slots(claim, "worker-A")
    finally:
        if task_id is not None and original_limit is not None:
            await _restore_project_concurrency(task_id, original_limit)
        await _cleanup(task_id, case_ids)


async def _run_with_fake_execute(
    monkeypatch: pytest.MonkeyPatch,
    task_id: int,
    *,
    worker_id: str,
    sleep_seconds: float = 30.0,
) -> tuple[WorkerRunner, asyncio.Task[None], dict[str, float]]:
    """启动一个 Worker 抢占并「长时间执行」用例，记录执行协程被取消的时刻。"""
    async def _fake_snapshot(case_id: int) -> tuple[dict[str, Any], int]:
        return {"case_type": "SINGLE", "query": f"wp02-{case_id}", "case_id": case_id}, 1

    monkeypatch.setattr(scheduler_module.scheduler, "_load_case_snapshot", _fake_snapshot)
    timeline: dict[str, float] = {}

    async def fake_execute(self: Any, **kwargs: Any) -> int:
        timeline["started"] = time.monotonic()
        try:
            await asyncio.sleep(sleep_seconds)
        except asyncio.CancelledError:
            timeline["cancelled_at"] = time.monotonic()
            raise
        return int(kwargs["execution_id"])

    monkeypatch.setattr(queue_module.CaseExecutor, "execute", fake_execute)
    runner = WorkerRunner(worker_id=worker_id, stage_filter="DEV", max_concurrency=1, register=False)
    wait = asyncio.create_task(runner.run())
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline and "started" not in timeline:
        await asyncio.sleep(0.05)
    assert "started" in timeline, "Worker 未在 10s 内开始执行用例"
    return runner, wait, timeline


async def test_p1_01_abort_cancels_inflight_execution_within_3s(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """生产模式 abort 后 3s 内取消在途执行协程，执行终态保持 ABORTED，汇总与明细一致。"""
    if not await _db_ready():
        pytest.skip("PostgreSQL 不可用")

    task_id: int | None = None
    case_ids: list[int] | None = None
    original_limit: int | None = None
    runner: WorkerRunner | None = None
    wait: asyncio.Task[None] | None = None
    monkeypatch.setattr(settings, "inline_worker_enabled", False)
    try:
        task_id, case_ids = await _create_case_and_task(1)
        original_limit = await _bump_project_concurrency(task_id)
        assert await request_task_start(task_id) is True
        runner, wait, timeline = await _run_with_fake_execute(
            monkeypatch, task_id, worker_id="slow-worker"
        )
        records = await _executions(task_id)
        assert records[0].status == ExecutionStatus.RUNNING.value
        assert records[0].claimed_by_worker_id == "slow-worker"

        abort_at = time.monotonic()
        await scheduler_module.scheduler.abort(task_id)

        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline and "cancelled_at" not in timeline:
            await asyncio.sleep(0.05)
        assert "cancelled_at" in timeline, "abort 后 3s 内未取消在途执行协程"
        assert timeline["cancelled_at"] - abort_at < 3.0

        # Worker 收口：执行终态保持 ABORTED，不被晚到的 _mark_* 覆盖。
        task = await _wait_task_status(task_id, "ABORTED", timeout=10)
        assert task.control_state == "ABORTED"
        assert await control_store.get_state(task_id) == "ABORTED"
        async with SessionLocal() as db:
            fresh = await db.get(BatchTask, task_id)
            assert fresh is not None
            assert fresh.finished_at is not None
            assert int(fresh.pass_count or 0) == 0
            assert int(fresh.fail_count or 0) == 0
            assert int(fresh.total_cases or 0) == 1
        records = await _executions(task_id)
        assert [record.status for record in records] == [ExecutionStatus.ABORTED.value]
        assert records[0].pass_flag is not True
    finally:
        if runner is not None:
            await runner.stop()
        if wait is not None:
            await asyncio.wait_for(asyncio.shield(wait), timeout=15)
        if task_id is not None and original_limit is not None:
            await _restore_project_concurrency(task_id, original_limit)
        await _cleanup(task_id, case_ids)


async def test_p0_03_lease_renew_failure_cancels_inflight_execution(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """续租失败（租约已被回收）时立即取消在途执行，而非仅打 warning 后继续跑。"""
    if not await _db_ready():
        pytest.skip("PostgreSQL 不可用")

    task_id: int | None = None
    case_ids: list[int] | None = None
    original_limit: int | None = None
    runner: WorkerRunner | None = None
    wait: asyncio.Task[None] | None = None
    monkeypatch.setattr(settings, "inline_worker_enabled", False)
    monkeypatch.setattr(settings, "case_lease_renew_seconds", 1.0)

    async def fake_renew_batch(
        _worker_id: str, _items: list[tuple[int, int]], **_kwargs: Any
    ) -> set[int]:
        # ARCH-008：租约续期已上移为 Worker 级批量续租；返回空集合模拟租约已易主。
        # AUDIT-006：真实实现额外接受 ``busy`` 出参集合（SKIP LOCKED 跳过的行），此处兼容。
        return set()

    monkeypatch.setattr(queue_module, "renew_leases_batch", fake_renew_batch)
    try:
        task_id, case_ids = await _create_case_and_task(1)
        original_limit = await _bump_project_concurrency(task_id)
        assert await request_task_start(task_id) is True
        runner, wait, timeline = await _run_with_fake_execute(
            monkeypatch, task_id, worker_id="lost-worker"
        )
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline and "cancelled_at" not in timeline:
            await asyncio.sleep(0.05)
        assert "cancelled_at" in timeline, "续租失败后未取消在途执行协程"
        # 被取消的执行不得被 Worker 改写为 ERROR/ABORTED：仍由租约回收方决定其去向。
        await asyncio.sleep(0.3)
        records = await _executions(task_id)
        assert records[0].status == ExecutionStatus.RUNNING.value
        assert records[0].claimed_by_worker_id == "lost-worker"
    finally:
        if runner is not None:
            await runner.stop()
        if wait is not None:
            await asyncio.wait_for(asyncio.shield(wait), timeout=15)
        if task_id is not None and original_limit is not None:
            await _restore_project_concurrency(task_id, original_limit)
        await _cleanup(task_id, case_ids)


async def test_p1_01_claim_batch_skips_tasks_with_abort_intent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """claim_batch 不再抢占已 ABORTING / ABORTED 任务的 QUEUED 用例。"""
    if not await _db_ready():
        pytest.skip("PostgreSQL 不可用")

    task_id: int | None = None
    case_ids: list[int] | None = None
    monkeypatch.setattr(settings, "inline_worker_enabled", False)
    try:
        task_id, case_ids = await _create_case_and_task(2)
        assert await request_task_start(task_id) is True

        # DB 控制位 ABORTING
        await _set_task(task_id, control_state="ABORTING")
        assert await claim_batch("abort-skim", stage_filter="DEV", limit=5, task_ids=[task_id]) == []
        # DB 仍 RUNNING，但控制位（Redis）已带终止意图
        await _set_task(task_id, control_state="RUNNING")
        await control_store.set_state(task_id, "ABORTING")
        assert await claim_batch("abort-skim", stage_filter="DEV", limit=5, task_ids=[task_id]) == []
        # 任务已终止
        await control_store.set_state(task_id, "RUNNING")
        await _set_task(task_id, status="ABORTED", control_state="ABORTED")
        assert await claim_batch("abort-skim", stage_filter="DEV", limit=5, task_ids=[task_id]) == []

        statuses = [record.status for record in await _executions(task_id)]
        assert statuses == ["QUEUED", "QUEUED"]
    finally:
        await _cleanup(task_id, case_ids)

# ---------------------------------------------------------------------- #
# WP-05：生产 Worker 队列模式下 self_check / retry_backoff / qps_limit 生效（P1-03）
# ---------------------------------------------------------------------- #


async def _claim_all(task_id: int, worker_id: str, limit: int = 5) -> list[Any]:
    return await claim_batch(worker_id, stage_filter="DEV", limit=limit, task_ids=[task_id])


async def test_p1_03_enable_self_check_is_forwarded_from_task(monkeypatch: pytest.MonkeyPatch) -> None:
    """任务开启自检时，队列路径调用 executor.execute 必须传 enable_self_check=True。"""
    if not await _db_ready():
        pytest.skip("PostgreSQL 不可用")

    task_id: int | None = None
    case_ids: list[int] | None = None
    original_limit: int | None = None
    captured: list[bool] = []

    async def _fake_snapshot(case_id: int) -> tuple[dict[str, Any], int]:
        return {"case_type": "SINGLE", "query": "q", "case_id": case_id}, 1

    async def fake_execute(self: Any, **kwargs: Any) -> int:
        captured.append(bool(kwargs.get("enable_self_check")))
        await _mark_pass_record(int(kwargs["execution_id"]))
        return int(kwargs["execution_id"])

    monkeypatch.setattr(settings, "inline_worker_enabled", False)
    monkeypatch.setattr(scheduler_module.scheduler, "_load_case_snapshot", _fake_snapshot)
    monkeypatch.setattr(queue_module.CaseExecutor, "execute", fake_execute)
    restored: list[tuple[int, int]] = []
    created: list[tuple[int, list[int]]] = []
    try:
        for flag, worker in ((True, "selfcheck-on"), (False, "selfcheck-off")):
            task_id, case_ids = await _create_case_and_task(1)
            created.append((task_id, case_ids))
            original_limit = await _bump_project_concurrency(task_id)
            restored.append((task_id, original_limit))
            await _set_task(task_id, enable_self_check=flag, retry_on_error=False, max_error_retries=0)
            assert await request_task_start(task_id) is True
            (claim,) = await _claim_all(task_id, worker)
            assert claim.enable_self_check is flag
            await queue_module._run_claimed_case(claim, worker)
        assert captured == [True, False]
    finally:
        for restored_task_id, limit in restored:
            await _restore_project_concurrency(restored_task_id, limit)
        for created_task_id, created_cases in created:
            await _cleanup(created_task_id, created_cases)


async def _mark_pass_record(execution_id: int) -> None:
    async with open_bypass_session() as db:
        record = await db.get(ExecutionRecord, execution_id)
        if record is not None:
            record.status = ExecutionStatus.PASS.value
            record.pass_flag = True
            record.finished_at = now()
            await db.commit()


async def test_p1_03_retry_backoff_delays_claim_via_not_before(monkeypatch: pytest.MonkeyPatch) -> None:
    """设置退避后，自动重试行在 not_before 之前不被认领。"""
    if not await _db_ready():
        pytest.skip("PostgreSQL 不可用")

    task_id: int | None = None
    case_ids: list[int] | None = None
    original_limit: int | None = None

    async def _fake_snapshot(case_id: int) -> tuple[dict[str, Any], int]:
        return {"case_type": "SINGLE", "query": "q", "case_id": case_id}, 1

    async def failing_execute(self: Any, **kwargs: Any) -> int:
        execution_id = int(kwargs["execution_id"])
        async with open_bypass_session() as db:
            record = await db.get(ExecutionRecord, execution_id)
            record.status = ExecutionStatus.ERROR.value
            record.error_kind = "LLM"
            record.finished_at = now()
            await db.commit()
        return execution_id

    monkeypatch.setattr(settings, "inline_worker_enabled", False)
    monkeypatch.setattr(scheduler_module.scheduler, "_load_case_snapshot", _fake_snapshot)
    monkeypatch.setattr(queue_module.CaseExecutor, "execute", failing_execute)
    try:
        task_id, case_ids = await _create_case_and_task(1)
        original_limit = await _bump_project_concurrency(task_id)
        await _set_task(
            task_id,
            retry_on_error=True,
            max_error_retries=2,
            retry_backoff_seconds=600,
            qps_limit=0,
        )
        assert await request_task_start(task_id) is True
        (claim,) = await _claim_all(task_id, "backoff-worker")
        await queue_module._run_claimed_case(claim, "backoff-worker")

        async with open_bypass_session() as db:
            retry_rows = (
                await db.execute(
                    select(ExecutionRecord).where(
                        ExecutionRecord.task_id == task_id,
                        ExecutionRecord.status == ExecutionStatus.QUEUED.value,
                    )
                )
            ).scalars().all()
            assert len(retry_rows) == 1
            assert retry_rows[0].attempt_no == 2
            assert retry_rows[0].not_before is not None
            assert retry_rows[0].not_before > now() + timedelta(seconds=500)

        # 退避未到期：不可认领
        assert await _claim_all(task_id, "backoff-worker-2") == []
        # 到期后可认领
        async with open_bypass_session() as db:
            await db.execute(
                update(ExecutionRecord)
                .where(ExecutionRecord.id == retry_rows[0].id)
                .values(not_before=now() - timedelta(seconds=1))
            )
            await db.commit()
        (retry_claim,) = await _claim_all(task_id, "backoff-worker-2")
        assert retry_claim.id == retry_rows[0].id
        await release_slots(retry_claim, "backoff-worker-2")
    finally:
        if task_id is not None and original_limit is not None:
            await _restore_project_concurrency(task_id, original_limit)
        await _cleanup(task_id, case_ids)


async def test_p1_03_qps_limit_throttles_execution_start_rate(monkeypatch: pytest.MonkeyPatch) -> None:
    """qps_limit=4 时，同一 Worker 并发执行 3 条用例的启动间隔受令牌桶控制。"""
    if not await _db_ready():
        pytest.skip("PostgreSQL 不可用")

    task_id: int | None = None
    case_ids: list[int] | None = None
    original_limit: int | None = None
    starts: list[float] = []

    async def _fake_snapshot(case_id: int) -> tuple[dict[str, Any], int]:
        return {"case_type": "SINGLE", "query": "q", "case_id": case_id}, 1

    async def fake_execute(self: Any, **kwargs: Any) -> int:
        starts.append(time.monotonic())
        await _mark_pass_record(int(kwargs["execution_id"]))
        return int(kwargs["execution_id"])

    monkeypatch.setattr(settings, "inline_worker_enabled", False)
    monkeypatch.setattr(scheduler_module.scheduler, "_load_case_snapshot", _fake_snapshot)
    monkeypatch.setattr(queue_module.CaseExecutor, "execute", fake_execute)
    try:
        task_id, case_ids = await _create_case_and_task(3)
        original_limit = await _bump_project_concurrency(task_id)
        await _set_task(task_id, qps_limit=4, concurrency=3)
        assert await request_task_start(task_id) is True
        claims = await _claim_all(task_id, "qps-worker", limit=3)
        assert len(claims) == 3
        # 令牌桶按任务维度共享：第一次放行后需间隔 1/qps 才有下一个令牌
        await control_store.acquire_qps_token(task_id, 4)
        await asyncio.gather(
            *(queue_module._run_claimed_case(claim, "qps-worker") for claim in claims)
        )
        assert len(starts) == 3
        ordered = sorted(starts)
        gaps = [round(ordered[i + 1] - ordered[i], 2) for i in range(len(ordered) - 1)]
        # 至少存在一个 >= 1/qps（0.25s）量级的间隔
        assert max(gaps) >= 0.2, gaps
    finally:
        if task_id is not None and original_limit is not None:
            await _restore_project_concurrency(task_id, original_limit)
        await _cleanup(task_id, case_ids)


async def test_qps_token_bucket_rejects_burst_above_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    """令牌桶：首个令牌立即放行，第二个需等待 1/qps。"""
    task_id = 987654321
    await control_store.set_state(task_id, "RUNNING")  # 确保控制面可用
    first = await control_store.acquire_qps_token(task_id, 2.0)
    assert first is True
    if control_store.using_redis:
        assert await control_store.acquire_qps_token(task_id, 2.0) is False
        await asyncio.sleep(0.55)
        assert await control_store.acquire_qps_token(task_id, 2.0) is True
    else:
        started = time.monotonic()
        await control_store.acquire_qps_token(task_id, 2.0)  # 进程内降级：阻塞等待令牌
        assert time.monotonic() - started >= 0.3
    assert await control_store.acquire_qps_token(task_id, 0) is True
    assert await control_store.acquire_qps_token(task_id, None) is True  # type: ignore[arg-type]
