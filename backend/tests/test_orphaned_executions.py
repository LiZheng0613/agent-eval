"""重启兜底：任务已结束但执行记录仍停在 RUNNING/PENDING 时必须自动收口。"""

from __future__ import annotations

import uuid

import pytest
from sqlalchemy import delete, select, text

from billing_qa.db.base import now
from billing_qa.db.session import SessionLocal
from billing_qa.models.execution import ExecutionRecord
from billing_qa.models.task import BatchTask
from billing_qa.models.test_case import TestCase
from billing_qa.services.engine.scheduler import scheduler

pytestmark = pytest.mark.asyncio


async def _db_ready() -> bool:
    try:
        async with SessionLocal() as db:
            await db.execute(text("SELECT 1"))
        return True
    except Exception:
        return False


async def test_completed_task_running_execution_is_closed() -> None:
    if not await _db_ready():
        pytest.skip("PostgreSQL 不可用")

    marker = uuid.uuid4().hex[:8]
    case_id = task_id = execution_id = None
    try:
        async with SessionLocal() as db:
            case = TestCase(
                code=f"ORPHAN-{marker}",
                name=f"pytest 孤儿执行 {marker}",
                case_type="SINGLE",
                status="ACTIVE",
                priority="P1",
                current_version=1,
                dedupe_hash=f"orphan-{marker}",
            )
            db.add(case)
            await db.flush()
            task = BatchTask(
                code=f"ORPHAN-T-{marker}",
                name=f"pytest 孤儿任务 {marker}",
                status="COMPLETED",
                control_state="FINISHED",
                case_ids=[case.id],
                total_cases=1,
                finished_cases=1,
                concurrency=1,
                qps_limit=5.0,
                schedule_type="IMMEDIATE",
                schedule_active=False,
                created_by="pytest",
                finished_at=now(),
            )
            db.add(task)
            await db.flush()
            record = ExecutionRecord(
                trace_uid=f"orphan-{marker}",
                task_id=task.id,
                case_id=case.id,
                case_version=1,
                case_snapshot={"code": case.code},
                source="BATCH",
                status="RUNNING",
                attempt_no=1,
                started_at=now(),
            )
            db.add(record)
            await db.commit()
            case_id, task_id, execution_id = int(case.id), int(task.id), int(record.id)

        await scheduler.close_orphaned_executions()

        async with SessionLocal() as db:
            status = await db.scalar(
                select(ExecutionRecord.status).where(ExecutionRecord.id == execution_id)
            )
        assert status == "ABORTED"
    finally:
        async with SessionLocal() as db:
            if execution_id is not None:
                await db.execute(
                    delete(ExecutionRecord).where(ExecutionRecord.id == execution_id)
                )
            if task_id is not None:
                await db.execute(delete(BatchTask).where(BatchTask.id == task_id))
            if case_id is not None:
                await db.execute(delete(TestCase).where(TestCase.id == case_id))
            await db.commit()
