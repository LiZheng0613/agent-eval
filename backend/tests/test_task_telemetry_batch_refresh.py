"""批量任务级「重拉调用链」回归。

场景：底座延迟一两个小时才上报调用链，阶段 B 有限退避已收敛后，用户在任务详情页
一键把整个批次的所有执行重新排入回填队列，并以最新轨道覆盖旧数据。

- 已结束执行不论此前 NONE / ENRICHED / FAILED，一律重置 PENDING / attempts=0；
- 在途执行（RUNNING / QUEUED）跳过并计数；
- 仅同步轨道底座走后台协程写入 ``pending_sync_fallback`` 标记，阶段 B 真正重新请求；
- 计划配置行、无可重拉执行的任务被拒绝。
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime
from typing import Any

import pytest
from sqlalchemy import delete, select, update

from agent_eval.core.context import project_context
from agent_eval.core.exceptions import ConflictError
from agent_eval.db.base import now
from agent_eval.db.session import SessionLocal, open_bypass_session
from agent_eval.models.enums import ExecutionStatus
from agent_eval.models.environment import Environment
from agent_eval.models.execution import ExecutionRecord, TurnTrace
from agent_eval.models.task import BatchTask
from agent_eval.models.telemetry_provider import TelemetryProvider
from agent_eval.models.test_case import TestCase
from agent_eval.models.workspace import Project
from agent_eval.services.storage.trace_store import trace_store
from agent_eval.services.telemetry import batch_refresh
from agent_eval.services.telemetry import runner as telemetry_runner
from agent_eval.services.telemetry import scheduler as telemetry_scheduler

pytestmark = pytest.mark.asyncio


async def _db_ready() -> bool:
    try:
        async with SessionLocal() as db:
            await db.execute(select(1))
        return True
    except Exception:
        return False


async def _default_project_id() -> int:
    from agent_eval.core.config import settings

    async with open_bypass_session() as db:
        from sqlalchemy import text

        return int(
            (
                await db.execute(
                    text("SELECT id FROM project WHERE code = :code"),
                    {"code": settings.default_project_code},
                )
            ).scalar_one()
        )


async def _make_case(prefix: str) -> int:
    marker = uuid.uuid4().hex[:8]
    async with SessionLocal() as db:
        case = TestCase(
            code=f"{prefix}-{marker}",
            name="批量重拉调用链回归用例",
            case_type="SINGLE",
            status="ACTIVE",
            priority="P1",
            query="本月账单是多少",
            tags=[],
            request_variables={},
            judge_model_ids=[],
            current_version=1,
            dedupe_hash=f"{prefix.lower()}-{marker}",
        )
        db.add(case)
        await db.commit()
        return int(case.id)


async def _make_provider_env(
    *, collector_config: dict[str, Any] | None = None, async_pipeline: bool = False
) -> dict[str, int]:
    suffix = uuid.uuid4().hex[:8]
    config: dict[str, Any] = dict(collector_config or {})
    if async_pipeline:
        # 开启异步详情管线的底座不是「仅同步轨道」，批量重拉走请求内直接入队。
        config.setdefault("async_detail_pipeline", {"enabled": True})
    async with SessionLocal() as db:
        provider = TelemetryProvider(
            code=f"TELEM-{suffix}",
            name="批量重拉遥测底座",
            provider_type="GENERIC_HTTP",
            base_url="http://127.0.0.1:8003",
            auth_config=None,
            sync_timeout_seconds=2.0,
            async_retry_delays=[0.001, 0.001, 0.001, 0.001],
            collector_config=config,
            max_concurrency=20,
            is_active=True,
        )
        db.add(provider)
        await db.flush()
        env = Environment(
            code=f"TELEM-ENV-{suffix}",
            name="批量重拉遥测环境",
            base_url="http://127.0.0.1:8002",
            health_path="/health",
            api_method="POST",
            api_path="/chat",
            headers_template=None,
            body_template={"query": "{{query}}"},
            is_stream=False,
            extractors={"final_answer": "$.answer", "session_id": "$.sessionId"},
            telemetry_provider_id=provider.id,
            telemetry_binding={
                "agent_code": "bill-qa",
                "sync_enabled": True,
                "async_enabled": True,
            },
            timeout_seconds=5.0,
            verify_ssl=False,
            is_active=True,
        )
        db.add(env)
        await db.commit()
        return {"provider_id": int(provider.id), "env_id": int(env.id)}


async def _make_task(case_ids: list[int], environment_id: int) -> int:
    async with SessionLocal() as db:
        task = BatchTask(
            code=f"BATCH-REFRESH-{uuid.uuid4().hex[:6]}",
            name="批量重拉调用链",
            status="COMPLETED",
            control_state="FINISHED",
            environment_id=environment_id,
            case_ids=case_ids,
            total_cases=len(case_ids),
            concurrency=3,
            qps_limit=50,
            retry_on_env_error=False,
            max_env_retries=0,
            retry_on_error=False,
            max_error_retries=0,
            schedule_type="IMMEDIATE",
            created_by="pytest",
            started_at=now(),
            finished_at=now(),
        )
        db.add(task)
        await db.commit()
        return int(task.id)


async def _make_execution(
    case_id: int,
    *,
    task_id: int,
    environment_id: int,
    status: str,
    **overrides: Any,
) -> int:
    async with SessionLocal() as db:
        record = ExecutionRecord(
            trace_uid=str(uuid.uuid4()),
            task_id=task_id,
            case_id=case_id,
            case_version=1,
            source="BATCH",
            status=status,
            attempt_no=1,
            started_at=now(),
            finished_at=now(),
            reclaim_count=0,
            environment_id=environment_id,
        )
        for key, value in overrides.items():
            setattr(record, key, value)
        db.add(record)
        await db.commit()
        return int(record.id)


async def _telemetry_rows(ids: list[int]) -> dict[int, tuple[str, int, Any]]:
    async with open_bypass_session() as db:
        rows = await db.execute(
            select(
                ExecutionRecord.id,
                ExecutionRecord.telemetry_status,
                ExecutionRecord.telemetry_attempts,
                ExecutionRecord.telemetry_next_retry_at,
            ).where(ExecutionRecord.id.in_(ids))
        )
        return {int(r[0]): (str(r[1]), int(r[2]), r[3]) for r in rows.all()}


async def _cleanup(
    stack: dict[str, int], task_id: int, execution_ids: list[int], case_id: int
) -> None:
    async with open_bypass_session() as db:
        if execution_ids:
            await db.execute(delete(TurnTrace).where(TurnTrace.execution_id.in_(execution_ids)))
            await db.execute(delete(ExecutionRecord).where(ExecutionRecord.id.in_(execution_ids)))
        await db.execute(delete(BatchTask).where(BatchTask.id == task_id))
        await db.execute(delete(Environment).where(Environment.id == stack["env_id"]))
        await db.execute(
            delete(TelemetryProvider).where(TelemetryProvider.id == stack["provider_id"])
        )
        await db.execute(delete(TestCase).where(TestCase.id == case_id))
        await db.commit()


async def test_batch_refresh_resets_every_finished_execution() -> None:
    """ENRICHED / FAILED / NONE 一律重置 PENDING + attempts=0；RUNNING 跳过。"""
    if not await _db_ready():
        pytest.skip("PostgreSQL 不可用")
    from agent_eval.api.v1.tasks import refresh_task_telemetry

    project_id = await _default_project_id()
    stack = await _make_provider_env(async_pipeline=True)
    case_id = await _make_case("BATCH-REFRESH-R1")
    task_id = await _make_task([case_id], stack["env_id"])
    common = {"task_id": task_id, "environment_id": stack["env_id"]}
    enriched = await _make_execution(
        case_id,
        status=ExecutionStatus.PASS.value,
        telemetry_status="ENRICHED",
        telemetry_attempts=1,
        **common,
    )
    failed = await _make_execution(
        case_id,
        status=ExecutionStatus.FAIL.value,
        telemetry_status="FAILED",
        telemetry_attempts=4,
        **common,
    )
    fresh = await _make_execution(
        case_id,
        status=ExecutionStatus.ABORTED.value,
        **common,
    )
    running = await _make_execution(
        case_id,
        status=ExecutionStatus.RUNNING.value,
        telemetry_status="NONE",
        **common,
    )
    try:
        with project_context(project_id, "DEV", False):
            async with SessionLocal() as db:
                result = await refresh_task_telemetry(task_id, db=db)
        assert result.background is False
        assert result.queued == 3
        assert result.skipped_inflight == 1
        assert "3 条执行" in result.message

        rows = await _telemetry_rows([enriched, failed, fresh, running])
        for execution_id in (enriched, failed, fresh):
            status, attempts, next_retry = rows[execution_id]
            assert status == "PENDING", execution_id
            assert attempts == 0, "批量重拉必须重走完整退避序列"
            assert next_retry is not None
            assert next_retry.tzinfo is None or next_retry <= datetime.now(UTC)
        assert rows[running] == ("NONE", 0, None), "在途执行不得被改写"

        # 二次点击命中固定窗口冷却，不会重复入队。
        with project_context(project_id, "DEV", False):
            async with SessionLocal() as db:
                with pytest.raises(ConflictError, match="过于频繁"):
                    await refresh_task_telemetry(task_id, db=db)
    finally:
        await _cleanup(stack, task_id, [enriched, failed, fresh, running], case_id)


async def test_batch_refresh_sync_only_provider_marks_flags_then_stage_b_repulls(
    monkeypatch,
) -> None:
    """仅同步轨道底座：后台协程写入 pending_sync_fallback，阶段 B 真正重新请求同步轨道。"""
    if not await _db_ready():
        pytest.skip("PostgreSQL 不可用")
    from agent_eval.api.v1.tasks import refresh_task_telemetry

    project_id = await _default_project_id()
    stack = await _make_provider_env(
        collector_config={"sync_session_step": {"enabled": True, "method": "GET", "path": "/s"}}
    )
    case_id = await _make_case("BATCH-REFRESH-R2")
    task_id = await _make_task([case_id], stack["env_id"])
    execution_id = await _make_execution(
        case_id,
        task_id=task_id,
        environment_id=stack["env_id"],
        status=ExecutionStatus.PASS.value,
        pass_flag=True,
        telemetry_status="ENRICHED",
        telemetry_attempts=2,
    )
    try:
        async with SessionLocal() as db:
            record = await db.get(ExecutionRecord, execution_id)
            ref = await trace_store.save_execution_trace(
                project_id=project_id,
                execution_id=execution_id,
                task_id=task_id,
                payload={"case_snapshot": {"query": "q"}},
                merge=False,
            )
            record.trace_blob_ref = ref.ref
            db.add(
                TurnTrace(
                    execution_id=execution_id,
                    turn_index=0,
                    query="本月账单",
                    input_source="USER",
                    final_answer="100 元",
                    session_id="sess-batch-refresh",
                )
            )
            await db.commit()

        with project_context(project_id, "DEV", False):
            async with SessionLocal() as db:
                result = await refresh_task_telemetry(task_id, db=db)
        assert result.background is True
        assert result.queued == 1
        if batch_refresh._background_tasks:
            await asyncio.gather(*list(batch_refresh._background_tasks))

        rows = await _telemetry_rows([execution_id])
        assert rows[execution_id][0] == "PENDING"
        assert rows[execution_id][1] == 0
        async with open_bypass_session() as probe:
            record = await probe.get(ExecutionRecord, execution_id)
            data = await trace_store.read_execution_trace(
                project_id=project_id, ref=str(record.trace_blob_ref)
            )
        assert data["telemetry"]["pending_sync_fallback"] is True

        sync_calls = 0

        async def fake_collect_session_sync(
            provider: Any, ctx: Any, *, timeout_seconds: float = 3.0
        ):
            nonlocal sync_calls
            sync_calls += 1
            return telemetry_runner.TelemetryCollectResult.complete()

        monkeypatch.setattr(telemetry_runner, "collect_session_sync", fake_collect_session_sync)
        async with open_bypass_session() as probe:
            project = await probe.get(Project, project_id)
            candidate = {
                "execution_id": execution_id,
                "project_id": project_id,
                "stage": project.stage,
                "reclaim_count": 0,
                "status": "PENDING",
                "attempts": 0,
                "domain_id": project.domain_id,
                "domain_code": None,
                "provider_id": stack["provider_id"],
            }
        assert await telemetry_scheduler.process_execution(candidate) is True
        assert sync_calls == 1, "批量重拉后阶段 B 必须真正重新请求同步轨道"
        rows = await _telemetry_rows([execution_id])
        assert rows[execution_id][0] == "ENRICHED"
        async with open_bypass_session() as probe:
            await probe.execute(
                update(ExecutionRecord)
                .where(ExecutionRecord.id == execution_id)
                .values(trace_blob_ref=None)
            )
            await probe.commit()
    finally:
        await _cleanup(stack, task_id, [execution_id], case_id)


async def test_batch_refresh_rejects_plan_row() -> None:
    """计划配置行没有执行记录，必须引导用户选择具体批次。"""
    from types import SimpleNamespace

    from agent_eval.api.v1.tasks import refresh_task_telemetry

    plan = SimpleNamespace(task_role="PLAN", schedule_source_id=None)

    class _FakeDB:
        async def get(self, *_args: Any, **_kwargs: Any) -> Any:
            return plan

    with pytest.raises(ConflictError, match="历次执行"):
        await refresh_task_telemetry(1, db=_FakeDB())  # type: ignore[arg-type]


async def test_batch_refresh_rejects_task_without_finished_executions() -> None:
    if not await _db_ready():
        pytest.skip("PostgreSQL 不可用")
    from agent_eval.api.v1.tasks import refresh_task_telemetry

    project_id = await _default_project_id()
    stack = await _make_provider_env()
    case_id = await _make_case("BATCH-REFRESH-R4")
    task_id = await _make_task([case_id], stack["env_id"])
    running = await _make_execution(
        case_id,
        task_id=task_id,
        environment_id=stack["env_id"],
        status=ExecutionStatus.RUNNING.value,
    )
    try:
        with project_context(project_id, "DEV", False):
            async with SessionLocal() as db:
                with pytest.raises(ConflictError, match="没有可重拉的执行记录"):
                    await refresh_task_telemetry(task_id, db=db)
        assert (await _telemetry_rows([running]))[running][0] == "NONE"
    finally:
        await _cleanup(stack, task_id, [running], case_id)
