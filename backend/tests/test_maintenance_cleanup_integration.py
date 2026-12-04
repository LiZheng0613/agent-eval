"""数据清理定时任务与清理服务的集成测试。

这些测试使用独立的 ``PYTEST-CLEANUP-`` 任务和 4000 天前的数据，避免命中
演示库中的真实数据；每个用例结束后会清理自己创建的记录。
"""

from __future__ import annotations

import os
import uuid
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import delete, func, select, text

from billing_qa.core.config import settings
from billing_qa.core.control_store import control_store
from billing_qa.core.exceptions import ConflictError
from billing_qa.db.base import now
from billing_qa.db.session import SessionLocal, current_project_id, open_bypass_session
from billing_qa.models.environment import Environment
from billing_qa.models.execution import ExecutionRecord, JudgeResult, TurnTrace
from billing_qa.models.gold_query import FactResult
from billing_qa.models.maintenance import MaintenanceRun
from billing_qa.models.task import BatchTask
from billing_qa.models.test_case import TestCase
from billing_qa.models.workspace import Project
from billing_qa.services.maintenance.cleanup import (
    CATEGORY_ENV_ARCHIVE,
    CATEGORY_EXECUTION,
    CATEGORY_TASK,
    CATEGORY_TRACE,
    CLEANUP_LOCK_NAME,
    CleanupService,
)
from billing_qa.services.maintenance.dispatcher import CleanupDispatcher
from billing_qa.services.maintenance.retention import RetentionPolicy
from billing_qa.services.storage.trace_store import trace_store

pytestmark = pytest.mark.asyncio

PREFIX = "PYTEST-CLEANUP-"
OPERATOR = "pytest-cleanup"
OLD = now() - timedelta(days=4000)
# 用 3650 天窗口 + 4000 天前数据，确保只命中测试自己写入的记录。
BASE_POLICY = RetentionPolicy(
    trace_retention_days=3650,
    execution_retention_days=3650,
    task_retention_days=3650,
    batch_size=100,
    max_batches_per_cycle=20,
    sleep_ms=0,
)


async def _db_ready() -> bool:
    try:
        async with SessionLocal() as db:
            await db.execute(text("SELECT 1"))
        return True
    except Exception:
        return False


async def _case_id() -> int:
    async with SessionLocal() as db:
        value = (await db.execute(select(TestCase.id).limit(1))).scalar_one_or_none()
    if value is None:
        pytest.skip("演示库缺少用例数据")
    return int(value)


async def _purge() -> None:
    """只清理本测试创建的记录，绝不碰其他任务。"""
    async with open_bypass_session() as db:
        task_ids = list(
            (
                await db.execute(
                    select(BatchTask.id).where(BatchTask.code.like(f"{PREFIX}%"))
                )
            )
            .scalars()
            .all()
        )
        exec_ids: list[int] = []
        if task_ids:
            exec_ids = list(
                (
                    await db.execute(
                        select(ExecutionRecord.id).where(
                            ExecutionRecord.task_id.in_(task_ids)
                        )
                    )
                )
                .scalars()
                .all()
            )
        if exec_ids:
            await db.execute(
                delete(TurnTrace).where(TurnTrace.execution_id.in_(exec_ids))
            )
            await db.execute(
                delete(JudgeResult).where(JudgeResult.execution_id.in_(exec_ids))
            )
            await db.execute(
                delete(FactResult).where(FactResult.execution_id.in_(exec_ids))
            )
            await db.execute(
                delete(ExecutionRecord).where(ExecutionRecord.id.in_(exec_ids))
            )
        if task_ids:
            await db.execute(delete(BatchTask).where(BatchTask.id.in_(task_ids)))
        await db.execute(
            delete(MaintenanceRun).where(MaintenanceRun.operator == OPERATOR)
        )
        await db.commit()


async def _make_task(
    case_id: int,
    *,
    status: str = "COMPLETED",
    control_state: str = "FINISHED",
    schedule_type: str = "IMMEDIATE",
    schedule_active: bool = True,
    next_run_at: datetime | None = None,
    schedule_source_id: int | None = None,
    created_at: datetime = OLD,
    updated_at: datetime = OLD,
    finished_at: datetime | None = OLD,
) -> int:
    async with SessionLocal() as db:
        task = BatchTask(
            code=f"{PREFIX}{uuid.uuid4().hex[:12]}",
            name="pytest cleanup task",
            status=status,
            control_state=control_state,
            case_ids=[case_id],
            total_cases=1,
            finished_cases=1,
            schedule_type=schedule_type,
            schedule_active=schedule_active,
            next_run_at=next_run_at,
            schedule_source_id=schedule_source_id,
            created_at=created_at,
            updated_at=updated_at,
            started_at=created_at,
            finished_at=finished_at,
        )
        db.add(task)
        await db.commit()
        return int(task.id)


async def _make_execution(
    task_id: int,
    case_id: int,
    *,
    status: str = "PASS",
    started_at: datetime = OLD,
    finished_at: datetime | None = OLD,
) -> int:
    async with SessionLocal() as db:
        execution = ExecutionRecord(
            trace_uid=str(uuid.uuid4()),
            task_id=task_id,
            case_id=case_id,
            case_version=1,
            case_snapshot={"id": case_id},
            status=status,
            pass_flag=status == "PASS",
            started_at=started_at,
            finished_at=finished_at,
        )
        db.add(execution)
        await db.commit()
        return int(execution.id)


async def _make_turn(execution_id: int) -> int:
    async with SessionLocal() as db:
        turn = TurnTrace(
            execution_id=execution_id,
            turn_index=1,
            query="旧问题",
            final_answer="旧回复",
            input_source="STATIC",
            request_payload={"body": "request"},
            response_raw={"body": "response"},
            raw_db_data={"rows": [1]},
            tool_calls=[{"kind": "CYPHER"}],
            rendered_prompt="rendered prompt",
            simulator_thought="thought",
            generated_sql="SELECT 1",
            api_params={"user_id": "1"},
        )
        db.add(turn)
        await db.commit()
        return int(turn.id)


async def _make_judge_and_fact(execution_id: int) -> None:
    async with SessionLocal() as db:
        db.add(
            JudgeResult(
                execution_id=execution_id,
                model_name="pytest-judge",
                pass_flag=True,
                total_score=80,
            )
        )
        db.add(
            FactResult(
                execution_id=execution_id,
                fact_id="f1",
                expected={"v": 1},
                actual={"v": 1},
                passed=True,
            )
        )
        await db.commit()


# --------------------------------------------------------------------- 定时触发
async def test_dispatcher_respects_enabled_switch(monkeypatch) -> None:
    monkeypatch.setattr(settings, "cleanup_enabled", False)
    dispatcher = CleanupDispatcher()
    await dispatcher.start()
    assert dispatcher.running is False

    monkeypatch.setattr(settings, "cleanup_enabled", True)
    await dispatcher.start()
    assert dispatcher.running is True
    await dispatcher.stop()
    assert dispatcher.running is False


async def test_dispatcher_tick_invokes_scheduled_cleanup(monkeypatch) -> None:
    calls: list[dict] = []

    async def _fake_run(self, **kwargs):
        calls.append(kwargs)
        return SimpleNamespace(dry_run=True, stats={})

    monkeypatch.setattr(CleanupService, "run", _fake_run)
    await CleanupDispatcher().tick()
    assert calls == [{"trigger": "SCHEDULE"}]


# --------------------------------------------------------------------- 调用链瘦身
async def test_trace_compaction_keeps_dialogue_and_execution() -> None:
    if not await _db_ready():
        pytest.skip("PostgreSQL 不可用")
    case_id = await _case_id()
    try:
        task_id = await _make_task(case_id)
        execution_id = await _make_execution(task_id, case_id)
        turn_id = await _make_turn(execution_id)

        result = await CleanupService(BASE_POLICY).run(
            dry_run=False, categories=[CATEGORY_TRACE], operator=OPERATOR
        )
        assert result.stats[CATEGORY_TRACE] >= 1

        async with SessionLocal() as db:
            turn = await db.get(TurnTrace, turn_id)
            execution = await db.get(ExecutionRecord, execution_id)
            assert turn is not None
            assert execution is not None
            assert turn.query == "旧问题"
            assert turn.final_answer == "旧回复"
            assert turn.request_payload is None
            assert turn.response_raw is None
            assert turn.raw_db_data is None
            assert turn.tool_calls is None
            assert turn.rendered_prompt is None
            assert turn.simulator_thought is None
            assert turn.generated_sql is None
            assert turn.api_params is None
    finally:
        await _purge()


# --------------------------------------------------------------------- 到期删除
async def test_execution_and_task_deleted_when_old() -> None:
    if not await _db_ready():
        pytest.skip("PostgreSQL 不可用")
    case_id = await _case_id()
    try:
        task_id = await _make_task(case_id)
        execution_id = await _make_execution(task_id, case_id)
        await _make_judge_and_fact(execution_id)

        await CleanupService(BASE_POLICY).run(
            dry_run=False,
            categories=[CATEGORY_EXECUTION, CATEGORY_TASK],
            operator=OPERATOR,
        )
        async with SessionLocal() as db:
            assert await db.get(ExecutionRecord, execution_id) is None
            assert await db.get(BatchTask, task_id) is None
            assert (
                await db.execute(
                    select(JudgeResult.id).where(
                        JudgeResult.execution_id == execution_id
                    )
                )
            ).first() is None
            assert (
                await db.execute(
                    select(FactResult.id).where(FactResult.execution_id == execution_id)
                )
            ).first() is None
    finally:
        await _purge()


async def test_recent_execution_and_task_survive() -> None:
    if not await _db_ready():
        pytest.skip("PostgreSQL 不可用")
    case_id = await _case_id()
    try:
        recent_task = await _make_task(case_id, created_at=now(), updated_at=now())
        recent_exec = await _make_execution(recent_task, case_id, started_at=now(), finished_at=now())

        await CleanupService(BASE_POLICY).run(
            dry_run=False,
            categories=[CATEGORY_EXECUTION, CATEGORY_TASK],
            operator=OPERATOR,
        )
        async with SessionLocal() as db:
            assert await db.get(ExecutionRecord, recent_exec) is not None
            assert await db.get(BatchTask, recent_task) is not None
    finally:
        await _purge()


# --------------------------------------------------------------------- 安全保护
async def test_active_plan_future_task_and_running_task_protected() -> None:
    if not await _db_ready():
        pytest.skip("PostgreSQL 不可用")
    case_id = await _case_id()
    try:
        future = now() + timedelta(days=30)
        active_plan = await _make_task(
            case_id,
            status="COMPLETED",
            schedule_type="DAILY",
            schedule_active=True,
            next_run_at=future,
        )
        future_task = await _make_task(
            case_id,
            status="SCHEDULED",
            schedule_type="SCHEDULED",
            schedule_active=True,
            next_run_at=future,
        )
        running_task = await _make_task(
            case_id, status="RUNNING", control_state="RUNNING"
        )

        await CleanupService(BASE_POLICY).run(
            dry_run=False, categories=[CATEGORY_TASK], operator=OPERATOR
        )
        async with SessionLocal() as db:
            assert await db.get(BatchTask, active_plan) is not None
            assert await db.get(BatchTask, future_task) is not None
            assert await db.get(BatchTask, running_task) is not None
    finally:
        await _purge()


async def test_task_with_recent_execution_protected() -> None:
    if not await _db_ready():
        pytest.skip("PostgreSQL 不可用")
    case_id = await _case_id()
    try:
        task_id = await _make_task(case_id)
        recent_exec = await _make_execution(
            task_id, case_id, started_at=now(), finished_at=now()
        )

        await CleanupService(BASE_POLICY).run(
            dry_run=False, categories=[CATEGORY_TASK], operator=OPERATOR
        )
        async with SessionLocal() as db:
            assert await db.get(BatchTask, task_id) is not None
            assert await db.get(ExecutionRecord, recent_exec) is not None
    finally:
        await _purge()


async def test_stopped_plan_with_active_child_protected() -> None:
    if not await _db_ready():
        pytest.skip("PostgreSQL 不可用")
    case_id = await _case_id()
    try:
        plan_id = await _make_task(
            case_id,
            schedule_type="DAILY",
            schedule_active=False,
            next_run_at=None,
        )
        child_id = await _make_task(
            case_id,
            status="RUNNING",
            control_state="RUNNING",
            schedule_type="IMMEDIATE",
            schedule_active=False,
            schedule_source_id=plan_id,
        )

        await CleanupService(BASE_POLICY).run(
            dry_run=False, categories=[CATEGORY_TASK], operator=OPERATOR
        )
        async with SessionLocal() as db:
            assert await db.get(BatchTask, plan_id) is not None
            assert await db.get(BatchTask, child_id) is not None
    finally:
        await _purge()


# --------------------------------------------------------------------- 干跑/锁/批处理
async def test_dry_run_does_not_mutate_data() -> None:
    if not await _db_ready():
        pytest.skip("PostgreSQL 不可用")
    case_id = await _case_id()
    try:
        task_id = await _make_task(case_id)
        execution_id = await _make_execution(task_id, case_id)
        turn_id = await _make_turn(execution_id)

        result = await CleanupService(BASE_POLICY).run(
            dry_run=True,
            categories=[CATEGORY_EXECUTION, CATEGORY_TASK],
            operator=OPERATOR,
        )
        assert result.dry_run is True
        assert result.stats[CATEGORY_EXECUTION] >= 1
        async with SessionLocal() as db:
            assert await db.get(ExecutionRecord, execution_id) is not None
            assert await db.get(BatchTask, task_id) is not None
            turn = await db.get(TurnTrace, turn_id)
            assert turn is not None and turn.request_payload is not None
    finally:
        await _purge()


async def test_cleanup_lock_prevents_concurrent_run() -> None:
    if not await _db_ready():
        pytest.skip("PostgreSQL 不可用")
    token = uuid.uuid4().hex
    acquired = await control_store.acquire_lock(
        CLEANUP_LOCK_NAME, token, settings.cleanup_lock_ttl_seconds
    )
    assert acquired is True
    try:
        with pytest.raises(ConflictError):
            await CleanupService(BASE_POLICY).run(dry_run=True, operator=OPERATOR)
    finally:
        await control_store.release_lock(CLEANUP_LOCK_NAME, token)
    # 锁释放后可以正常进入流程。
    result = await CleanupService(BASE_POLICY).run(dry_run=True, operator=OPERATOR)
    assert result.status == "COMPLETED"
    await _purge()


async def test_batch_limit_only_processes_one_batch() -> None:
    if not await _db_ready():
        pytest.skip("PostgreSQL 不可用")
    case_id = await _case_id()
    policy = RetentionPolicy(
        trace_retention_days=3650,
        execution_retention_days=3650,
        task_retention_days=3650,
        batch_size=1,
        max_batches_per_cycle=1,
        sleep_ms=0,
    )
    try:
        task_id = await _make_task(case_id)
        exec_ids = [
            await _make_execution(task_id, case_id),
            await _make_execution(task_id, case_id),
            await _make_execution(task_id, case_id),
        ]
        await CleanupService(policy).run(
            dry_run=False, categories=[CATEGORY_EXECUTION], operator=OPERATOR
        )
        async with SessionLocal() as db:
            remaining = int(
                (
                    await db.execute(
                        select(func.count())
                        .select_from(ExecutionRecord)
                        .where(ExecutionRecord.id.in_(exec_ids))
                    )
                ).scalar_one()
            )
        assert remaining == 2
    finally:
        await _purge()


# --------------------------------------------------------------------- 失败/幂等
async def test_failed_run_is_recorded(monkeypatch) -> None:
    if not await _db_ready():
        pytest.skip("PostgreSQL 不可用")
    try:
        async def _boom(self, db, execution_cutoff, batch_size=None):
            raise RuntimeError("pytest injected failure")

        monkeypatch.setattr(CleanupService, "_delete_execution_batch", _boom)
        with pytest.raises(RuntimeError):
            await CleanupService(BASE_POLICY).run(
                dry_run=False, categories=[CATEGORY_EXECUTION], operator=OPERATOR
            )
        async with open_bypass_session() as db:
            row = (
                await db.execute(
                    select(MaintenanceRun)
                    .where(MaintenanceRun.operator == OPERATOR)
                    .order_by(MaintenanceRun.id.desc())
                    .limit(1)
                )
            ).scalar_one()
            assert row.status == "FAILED"
            assert "pytest injected failure" in (row.error_message or "")
    finally:
        await _purge()


async def test_second_run_is_idempotent() -> None:
    if not await _db_ready():
        pytest.skip("PostgreSQL 不可用")
    case_id = await _case_id()
    try:
        task_id = await _make_task(case_id)
        await _make_execution(task_id, case_id)
        service = CleanupService(BASE_POLICY)
        await service.run(
            dry_run=False,
            categories=[CATEGORY_EXECUTION, CATEGORY_TASK],
            operator=OPERATOR,
        )
        second = await service.run(
            dry_run=False,
            categories=[CATEGORY_EXECUTION, CATEGORY_TASK],
            operator=OPERATOR,
        )
        assert second.stats[CATEGORY_EXECUTION] == 0
        assert second.stats[CATEGORY_TASK] == 0
    finally:
        await _purge()



# --------------------------------------------------------------------- Phase 2 冷热剥离 / 环境归档
async def test_trace_file_cleanup_removes_expired_zstd_files() -> None:
    if not await _db_ready():
        pytest.skip("PostgreSQL 不可用")
    project_id = current_project_id()
    assert project_id is not None
    ref = await trace_store.write_turn_payload(
        project_id=int(project_id),
        execution_id=999_999,
        task_id=None,
        turn_index=1,
        payload={"query": "old trace"},
    )
    trace_path = trace_store.root / ref.ref
    assert trace_path.exists()
    old_ts = (now() - timedelta(days=4000)).timestamp()
    os.utime(trace_path, (old_ts, old_ts))
    try:
        result = await CleanupService(BASE_POLICY).run(
            dry_run=False, categories=[CATEGORY_TRACE], operator=OPERATOR
        )
        assert result.stats[CATEGORY_TRACE] >= 1
        assert not trace_path.exists()
    finally:
        await _purge()


async def test_dev_personal_environment_is_auto_archived() -> None:
    if not await _db_ready():
        pytest.skip("PostgreSQL 不可用")
    project_id = current_project_id()
    assert project_id is not None
    async with open_bypass_session() as db:
        stage = await db.scalar(select(Project.stage).where(Project.id == int(project_id)))
    if stage != "DEV":
        pytest.skip("默认项目不是 DEV，跳过开发环境归档用例")

    env_id: int | None = None
    async with SessionLocal() as db:
        env = Environment(
            code=f"{PREFIX}ENV-{uuid.uuid4().hex[:8]}",
            name="pytest personal env",
            base_url="http://127.0.0.1:9",
            visibility="PERSONAL",
            last_used_at=now() - timedelta(days=30),
            is_archived=False,
            is_active=True,
        )
        db.add(env)
        await db.commit()
        env_id = int(env.id)
    assert env_id is not None
    try:
        result = await CleanupService(BASE_POLICY).run(
            dry_run=False, categories=[CATEGORY_ENV_ARCHIVE], operator=OPERATOR
        )
        assert result.stats[CATEGORY_ENV_ARCHIVE] >= 1
        async with SessionLocal() as db:
            refreshed = await db.get(Environment, env_id)
            assert refreshed is not None
            assert refreshed.is_archived is True
    finally:
        async with SessionLocal() as db:
            await db.execute(delete(Environment).where(Environment.id == env_id))
            await db.commit()
        await _purge()
