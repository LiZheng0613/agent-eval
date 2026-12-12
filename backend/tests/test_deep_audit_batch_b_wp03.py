"""深度审计 Batch B · WP-03 回归（AUDIT-006 / 016 / 019~027）。

- AUDIT-006：硬超时先取消执行协程释放行锁再落 ERROR；Trace 写盘移出 FOR UPDATE 临界区并
  在围栏失效时清理孤儿轮次；批量续租 SKIP LOCKED 防单行拖死整批；控制面轮询与续租拆分；
  运行时事务级 lock_timeout（不影响迁移连接）。
- AUDIT-016：pre_hook 流式有界读取（200 / 500 两种状态）。
- AUDIT-019：手工重拉仅同步轨道底座时标记 pending_sync_fallback，阶段 B 真正补跑同步轨道。
- AUDIT-020：阶段 B 候选按底座公平分桶，拥塞底座不再饿死其他底座；顺延退避随记录时长拉长。
- AUDIT-021：用例历史导出回填冷盘 Trace 重型字段。
- AUDIT-022：ABORTED 的 pass_flag 为 NULL，各通过率入口分母一致排除 ABORTED。
- AUDIT-023：评审失效字段补齐；回滚合并校验不留下 HIGH + NOT_REQUIRED。
- AUDIT-024：项目 / 环境 / 任务三维并发认领以 DB RUNNING 计数兜底，Valkey 清空不超卖。
- AUDIT-025：独立 Worker Redis 不可达 fail-closed。
- AUDIT-026：留存策略跨字段校验 422；清理任务 / 预览对单项目非法配置容错。
- AUDIT-027：任务终态通知确定性 event_uid 幂等；finalize_task 不重复全表重算。
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import timedelta
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from pydantic import ValidationError as PydanticValidationError
from sqlalchemy import delete, select, text, update

from agent_eval.core.config import settings
from agent_eval.core.context import CurrentUser, project_context
from agent_eval.core.control_store import control_store
from agent_eval.db.base import now
from agent_eval.db.session import SessionLocal, open_bypass_session
from agent_eval.models.enums import ExecutionStatus
from agent_eval.models.environment import Environment
from agent_eval.models.execution import ExecutionRecord, TurnTrace
from agent_eval.models.notification import NotificationEvent
from agent_eval.models.task import BatchTask
from agent_eval.models.telemetry_provider import TelemetryProvider
from agent_eval.models.test_case import TestCase
from agent_eval.models.workspace import AgentDomain, Project
from agent_eval.services.engine import queue as queue_module
from agent_eval.services.engine import scheduler as scheduler_module
from agent_eval.services.engine.executor import CaseExecutor, LeaseLostError
from agent_eval.services.engine.metrics import compute_task_metrics
from agent_eval.services.engine.queue import ClaimedCase, WorkerRunner
from agent_eval.services.storage import trace_store as trace_store_module
from agent_eval.services.storage.trace_store import trace_store
from agent_eval.services.telemetry import runner as telemetry_runner
from agent_eval.services.telemetry import scheduler as telemetry_scheduler

pytestmark = pytest.mark.asyncio


# --------------------------------------------------------------------------- #
# 基础设施
# --------------------------------------------------------------------------- #
async def _db_ready() -> bool:
    try:
        async with SessionLocal() as db:
            await db.execute(text("SELECT 1"))
        return True
    except Exception:
        return False


async def _default_project_id() -> int:
    async with open_bypass_session() as db:
        return int(
            (
                await db.execute(
                    text("SELECT id FROM project WHERE code = :code"),
                    {"code": settings.default_project_code},
                )
            ).scalar_one()
        )


async def _make_case(prefix: str = "AUDIT-B") -> int:
    marker = uuid.uuid4().hex[:8]
    async with SessionLocal() as db:
        case = TestCase(
            code=f"{prefix}-{marker}",
            name="Batch B 审计回归用例",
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


async def _make_execution(
    case_id: int,
    *,
    status: str = ExecutionStatus.RUNNING.value,
    worker_id: str | None = None,
    environment_id: int | None = None,
    task_id: int | None = None,
    **overrides: Any,
) -> int:
    async with SessionLocal() as db:
        record = ExecutionRecord(
            trace_uid=str(uuid.uuid4()),
            task_id=task_id,
            case_id=case_id,
            case_version=1,
            source="DEBUG",
            status=status,
            attempt_no=1,
            started_at=now(),
            claimed_by_worker_id=worker_id,
            lease_until=now() + timedelta(seconds=120) if worker_id else None,
            reclaim_count=0,
            environment_id=environment_id,
        )
        for key, value in overrides.items():
            setattr(record, key, value)
        db.add(record)
        await db.commit()
        return int(record.id)


async def _get_record(execution_id: int) -> ExecutionRecord:
    async with open_bypass_session() as db:
        record = await db.get(ExecutionRecord, execution_id)
        assert record is not None
        return record


async def _drop_cases(case_ids: list[int]) -> None:
    async with open_bypass_session() as db:
        if case_ids:
            await db.execute(delete(TestCase).where(TestCase.id.in_(case_ids)))
        await db.commit()


async def _drop_executions(ids: list[int]) -> None:
    async with open_bypass_session() as db:
        if ids:
            await db.execute(delete(TurnTrace).where(TurnTrace.execution_id.in_(ids)))
            await db.execute(delete(ExecutionRecord).where(ExecutionRecord.id.in_(ids)))
        await db.commit()


def _claim(execution_id: int, case_id: int, project_id: int, **overrides: Any) -> ClaimedCase:
    base: dict[str, Any] = dict(
        id=execution_id,
        project_id=project_id,
        task_id=None,
        case_id=case_id,
        case_version=1,
        environment_id=None,
        attempt_no=1,
        source="DEBUG",
        project_stage="DEV",
        reclaim_count=0,
    )
    base.update(overrides)
    return ClaimedCase(**base)


async def _row_locked_by_other_tx(execution_id: int) -> bool:
    """以独立连接 NOWAIT 探测目标行是否正被其他事务持有 FOR UPDATE。"""
    try:
        async with open_bypass_session() as probe:
            await probe.execute(
                text("SELECT id FROM execution_record WHERE id = :id FOR UPDATE NOWAIT"),
                {"id": execution_id},
            )
            await probe.rollback()
        return False
    except Exception as exc:
        orig = getattr(exc, "orig", exc)
        return getattr(orig, "sqlstate", None) == "55P03" or "lock not available" in str(orig).lower()


def _admin(*permissions: str) -> CurrentUser:
    perms = frozenset(permissions or {"case:update", "case:rollback", "case:import", "case:create"})
    return CurrentUser(
        id=1,
        username="admin",
        display_name="admin",
        roles=frozenset({"SYSTEM_ADMIN"}),
        permissions=perms,
        platform_permissions=perms,
        is_admin=True,
    )


# --------------------------------------------------------------------------- #
# AUDIT-006
# --------------------------------------------------------------------------- #
async def test_audit006_hard_timeout_cancels_exec_first_releasing_row_lock(monkeypatch) -> None:
    """硬超时分支先 cancel exec_task（释放行锁）再落 ERROR(HARD_TIMEOUT)，不再被行锁拖死。"""
    if not await _db_ready():
        pytest.skip("PostgreSQL 不可用")
    project_id = await _default_project_id()
    case_id = await _make_case("AUDIT-B-HT")
    worker_id = f"audit-b-{uuid.uuid4().hex[:6]}"
    execution_id = await _make_execution(case_id, worker_id=worker_id)
    try:
        # 旧顺序「先 UPDATE 再 cancel」会在 lock_timeout 后抛 55P03；新顺序应在宽限期内完成。
        monkeypatch.setattr(settings, "case_hard_timeout_seconds", 1)
        monkeypatch.setattr(settings, "postgres_lock_timeout_ms", 1500)
        monkeypatch.setattr(settings, "case_lease_renew_seconds", 30.0)

        events: list[str] = []

        async def fake_snapshot(_case_id: int) -> tuple[dict[str, Any], int]:
            return {"case_type": "SINGLE", "query": "q", "case_id": _case_id}, 1

        monkeypatch.setattr(scheduler_module.scheduler, "_load_case_snapshot", fake_snapshot)

        async def lock_holding_execute(self: Any, **kwargs: Any) -> int:
            timeout_event: asyncio.Event | None = kwargs.get("timeout_event")
            async with SessionLocal() as db:
                await db.execute(
                    select(ExecutionRecord.id)
                    .where(ExecutionRecord.id == execution_id)
                    .with_for_update()
                )
                events.append("locked")
                try:
                    await asyncio.sleep(60)
                except asyncio.CancelledError:
                    # 模拟真实执行器：session 退出触发 rollback 释放行锁；硬超时标记已置位
                    events.append(
                        f"cancelled timeout_event={bool(timeout_event and timeout_event.is_set())}"
                    )
                    raise
            return execution_id

        monkeypatch.setattr(queue_module.CaseExecutor, "execute", lock_holding_execute)

        started = asyncio.get_running_loop().time()
        await queue_module._run_claimed_case_inner(
            _claim(execution_id, case_id, project_id),
            worker_id,
            cancel_event=asyncio.Event(),
        )
        elapsed = asyncio.get_running_loop().time() - started

        assert events[:2] == ["locked", "cancelled timeout_event=True"], events
        assert elapsed < 10, f"硬超时收口耗时 {elapsed:.1f}s，仍被行锁阻塞"
        record = await _get_record(execution_id)
        assert record.status == ExecutionStatus.ERROR.value
        assert record.error_kind == "HARD_TIMEOUT"
    finally:
        await _drop_executions([execution_id])
        await _drop_cases([case_id])


async def test_audit006_renew_leases_batch_skips_locked_row_and_renews_rest() -> None:
    """某条在途行被其他事务 FOR UPDATE 锁定时，批量续租跳过该行并成功续租其余在途行。"""
    if not await _db_ready():
        pytest.skip("PostgreSQL 不可用")
    worker_id = f"audit-b-{uuid.uuid4().hex[:6]}"
    case_id = await _make_case("AUDIT-B-RL")
    locked_id = await _make_execution(case_id, worker_id=worker_id)
    free_id = await _make_execution(case_id, worker_id=worker_id)
    try:
        async with open_bypass_session() as holder:
            await holder.execute(
                select(ExecutionRecord.id)
                .where(ExecutionRecord.id == locked_id)
                .with_for_update()
            )
            busy: set[int] = set()
            renewed = await queue_module.renew_leases_batch(
                worker_id, [(locked_id, 0), (free_id, 0)], busy=busy
            )
            assert renewed == {free_id}, "被锁行不得拖死整批：其余在途行必须续租成功"
            assert busy == {locked_id}, "被锁行应标记为 busy（租约未丢失），而非围栏失配"
            await holder.rollback()

        renewed_again = await queue_module.renew_leases_batch(
            worker_id, [(locked_id, 0), (free_id, 0)]
        )
        assert renewed_again == {locked_id, free_id}
    finally:
        await _drop_executions([locked_id, free_id])
        await _drop_cases([case_id])


async def test_audit006_renew_claims_batch_does_not_cancel_busy_row(monkeypatch) -> None:
    """行锁被占用时 renew 返回 busy，Worker 不得对 busy 行误发 lease_renew_failed 取消信号。"""
    exec_id = 987654
    runner = WorkerRunner(worker_id="audit-b-busy", register=False)
    runner._claims[exec_id] = _claim(exec_id, 1, 1)

    async def fake_renew(_worker_id: str, _items: Any, *, busy: set[int] | None = None) -> set[int]:
        assert busy is not None
        busy.add(exec_id)
        return set()

    monkeypatch.setattr(queue_module, "renew_leases_batch", fake_renew)
    await runner._renew_claims_batch()
    assert exec_id not in runner._cancel_reasons


async def test_audit006_save_turn_writes_cold_trace_outside_for_update(monkeypatch) -> None:
    """_save_turn 的压缩写盘不再处于 FOR UPDATE 持锁状态，且落库元数据 / 轨迹完整。"""
    if not await _db_ready():
        pytest.skip("PostgreSQL 不可用")
    project_id = await _default_project_id()
    case_id = await _make_case("AUDIT-B-ST")
    execution_id = await _make_execution(case_id, worker_id="audit-b-save")
    try:
        probes: list[bool] = []
        original_write = trace_store.write_turn_payload

        async def probing_write(**kwargs: Any):
            probes.append(await _row_locked_by_other_tx(execution_id))
            return await original_write(**kwargs)

        monkeypatch.setattr(trace_store_module.trace_store, "write_turn_payload", probing_write)
        progress = SimpleNamespace(fence=None, task_id=None, trace_ref=None, reclaim_count=0)
        with project_context(project_id, "DEV", False):
            await CaseExecutor()._save_turn(
                execution_id,
                {
                    "turn_index": 0,
                    "query": "本月账单",
                    "input_source": "USER",
                    "request_payload": {"q": "本月账单"},
                    "response_raw": {"answer": "100 元"},
                    "tool_calls": [{"name": "query_bill"}],
                    "final_answer": "本月账单 100 元",
                },
                progress=progress,
            )
        assert probes == [False], "写盘期间不得持有执行行锁"
        assert progress.trace_ref, "首轮写盘后应回填 trace_ref"
        async with open_bypass_session() as db:
            row = await db.scalar(select(TurnTrace).where(TurnTrace.execution_id == execution_id))
            assert row is not None
            assert row.trace_blob_ref == progress.trace_ref
            assert row.final_answer == "本月账单 100 元"
        data = await trace_store.read_execution_trace(
            project_id=project_id, ref=progress.trace_ref
        )
        assert data["turns"]["0"]["request_payload"] == {"q": "本月账单"}
        assert data["turns"]["0"]["final_answer"] == "本月账单 100 元"
    finally:
        await _drop_executions([execution_id])
        await _drop_cases([case_id])


async def test_audit006_save_turn_cleans_orphan_turn_when_fence_lost_before_commit(monkeypatch) -> None:
    """锁外预检通过、持锁复核发现围栏已易主：刚写出的轮次文件被清理，不污染新租约轨迹。"""
    if not await _db_ready():
        pytest.skip("PostgreSQL 不可用")
    project_id = await _default_project_id()
    case_id = await _make_case("AUDIT-B-ORPHAN")
    execution_id = await _make_execution(case_id, worker_id="audit-b-orphan")
    try:
        original_lock = CaseExecutor._lock_fenced_record

        async def fence_lost_at_lock(db: Any, exec_id: int, fence: Any, *, for_update: bool = True) -> Any:
            record = await original_lock(db, exec_id, fence, for_update=False)
            return None if for_update else record

        monkeypatch.setattr(CaseExecutor, "_lock_fenced_record", staticmethod(fence_lost_at_lock))
        progress = SimpleNamespace(fence=None, task_id=None, trace_ref=None, reclaim_count=0)
        with project_context(project_id, "DEV", False):
            with pytest.raises(LeaseLostError):
                await CaseExecutor()._save_turn(
                    execution_id,
                    {"turn_index": 0, "query": "q", "input_source": "USER", "final_answer": "a"},
                    progress=progress,
                )
            assert progress.trace_ref is None, "围栏失效后不应保留孤儿轨迹引用"
            ref = trace_store.build_ref(project_id, execution_id)
            path = trace_store._resolve(ref, project_id)
            assert not path.exists(), "首轮直写主文件在围栏失效后必须被删除"
            assert not trace_store._journal_path(path).exists()
            async with open_bypass_session() as db:
                assert (
                    await db.scalar(select(TurnTrace.id).where(TurnTrace.execution_id == execution_id))
                ) is None
    finally:
        await _drop_executions([execution_id])
        await _drop_cases([case_id])


async def test_audit006_control_loop_runs_poll_and_renew_independently(monkeypatch) -> None:
    """终止态轮询被阻塞时，批量续租仍按自己的节奏执行（两个独立协程）。"""
    runner = WorkerRunner(worker_id="audit-b-loop", register=False)
    runner._stopped_event = asyncio.Event()
    runner._claims[1] = _claim(1, 1, 1)
    renew_calls = 0
    block = asyncio.Event()

    async def blocked_poll(self: Any) -> None:
        await block.wait()

    async def counting_renew(self: Any) -> None:
        nonlocal renew_calls
        renew_calls += 1

    monkeypatch.setattr(WorkerRunner, "_poll_task_control", blocked_poll)
    monkeypatch.setattr(WorkerRunner, "_renew_claims_batch", counting_renew)
    monkeypatch.setattr(settings, "case_lease_renew_seconds", 0.2)
    monkeypatch.setattr(queue_module, "ABORT_POLL_SECONDS", 0.2)
    task = asyncio.create_task(runner._control_poll_loop())
    try:
        await asyncio.sleep(0.5)
        # 旧实现在同一协程内「先 poll 再 renew」，poll 被阻塞时 renew 永远不会执行；
        # 拆分后 renew 在自己的协程里立即执行，与 poll 是否阻塞无关。
        assert renew_calls >= 1, "轮询协程阻塞不得拖停续租协程"
    finally:
        runner._stopped = True
        runner._stopped_event.set()
        block.set()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


async def test_audit006_lock_timeout_applies_to_runtime_engine_only() -> None:
    """运行时事务带 lock_timeout；迁移连接（DDL）保持服务端默认。"""
    if not await _db_ready():
        pytest.skip("PostgreSQL 不可用")
    async with open_bypass_session() as db:
        assert await db.scalar(text("SHOW lock_timeout")) == "5s"
    from sqlalchemy import create_engine
    from sqlalchemy.orm import Session

    migration_engine = create_engine(settings.sync_migration_database_url)
    try:
        with Session(bind=migration_engine) as session:
            assert session.execute(text("SHOW lock_timeout")).scalar() == "0"
    finally:
        migration_engine.dispose()


# --------------------------------------------------------------------------- #
# AUDIT-016
# --------------------------------------------------------------------------- #
async def _run_pre_hook_with_stream(
    monkeypatch: pytest.MonkeyPatch, status_code: int
) -> tuple[Any, int]:
    from agent_eval.services.adapter import target_api as target_module
    from agent_eval.services.adapter.target_api import EnvContext, TargetApiAdapter

    yielded = 0

    async def body():
        nonlocal yielded
        for _ in range(2000):
            yielded += 1
            yield b"x" * 1024

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            status_code, content=body(), headers={"content-type": "application/json"}
        )

    async def _allow_all(url: str, *, field: str = "URL") -> None:
        return None

    monkeypatch.setattr(target_module, "assert_url_allowed", _allow_all)
    monkeypatch.setattr(target_module, "_MAX_RESPONSE_BYTES", 4 * 1024)
    env = EnvContext(
        id=1,
        base_url="http://127.0.0.1:8002",
        health_path="/health",
        api_method="POST",
        api_path="/api/chat",
        headers_template=None,
        body_template=None,
        is_stream=False,
        extractors=None,
        pre_hook=None,
        pre_hooks=[],
        timeout_seconds=10.0,
        verify_ssl=True,
        basic_username=None,
        basic_password=None,
    )
    adapter = TargetApiAdapter(env)
    adapter._shared_client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    error: Any = None
    try:
        async with adapter._reused_client() as client:
            try:
                await adapter._run_pre_hook_step(
                    client, {"step_id": "big", "path": "/big", "extract": {}}, {}, index=0
                )
            except Exception as exc:
                error = exc
    finally:
        await adapter.aclose()
    return error, yielded


async def test_audit016_pre_hook_200_stream_is_bounded_and_stops_early(monkeypatch) -> None:
    error, yielded = await _run_pre_hook_with_stream(monkeypatch, 200)
    assert error is not None and type(error).__name__ == "TargetApiError"
    assert "超过上限" in str(error) and "流式早停" in str(error)
    # 2MB 的响应体在 4KB 上限处早停：远未读完 2000 个分片，证明没有整包缓冲
    assert yielded < 50, yielded


async def test_audit016_pre_hook_500_stream_is_bounded_and_stops_early(monkeypatch) -> None:
    error, yielded = await _run_pre_hook_with_stream(monkeypatch, 500)
    assert error is not None and type(error).__name__ == "TargetApiError"
    assert "HTTP 500" in str(error)
    assert len(str(error)) < 1024, "错误分支只保留有界截断片段"
    # 错误分支按 64KB 片段上限早停，远未读完 2000 个分片
    assert yielded < 100, yielded


# --------------------------------------------------------------------------- #
# AUDIT-019 / 020（Telemetry 调度）
# --------------------------------------------------------------------------- #
async def _make_provider_env(
    *, collector_config: dict[str, Any] | None = None
) -> dict[str, int]:
    suffix = uuid.uuid4().hex[:8]
    async with SessionLocal() as db:
        provider = TelemetryProvider(
            code=f"TELEM-{suffix}",
            name="Batch B 遥测底座",
            provider_type="GENERIC_HTTP",
            base_url="http://127.0.0.1:8003",
            auth_config=None,
            sync_timeout_seconds=2.0,
            async_retry_delays=[0.001, 0.001, 0.001, 0.001],
            collector_config=collector_config or {},
            max_concurrency=20,
            is_active=True,
        )
        db.add(provider)
        await db.flush()
        env = Environment(
            code=f"TELEM-ENV-{suffix}",
            name="Batch B 遥测环境",
            base_url="http://127.0.0.1:8002",
            health_path="/health",
            api_method="POST",
            api_path="/chat",
            headers_template=None,
            body_template={"query": "{{query}}"},
            is_stream=False,
            extractors={"final_answer": "$.answer", "session_id": "$.sessionId"},
            telemetry_provider_id=provider.id,
            telemetry_binding={"agent_code": "bill-qa", "sync_enabled": True, "async_enabled": True},
            timeout_seconds=5.0,
            verify_ssl=False,
            is_active=True,
        )
        db.add(env)
        await db.commit()
        return {"provider_id": int(provider.id), "env_id": int(env.id)}


async def _drop_provider_env(stack: dict[str, int], execution_ids: list[int]) -> None:
    await _drop_executions(execution_ids)
    async with open_bypass_session() as db:
        await db.execute(delete(Environment).where(Environment.id == stack["env_id"]))
        await db.execute(
            delete(TelemetryProvider).where(TelemetryProvider.id == stack["provider_id"])
        )
        await db.commit()


async def test_audit019_manual_refresh_marks_sync_fallback_and_stage_b_reruns_sync(monkeypatch) -> None:
    """仅配置 sync_session_step 的 GENERIC_HTTP：手工重拉后阶段 B 真正调用同步轨道。"""
    if not await _db_ready():
        pytest.skip("PostgreSQL 不可用")
    from agent_eval.api.v1.executions import refresh_execution_telemetry

    project_id = await _default_project_id()
    stack = await _make_provider_env(
        collector_config={"sync_session_step": {"enabled": True, "method": "GET", "path": "/s"}}
    )
    case_id = await _make_case("AUDIT-B-T19")
    execution_id = await _make_execution(
        case_id,
        status=ExecutionStatus.PASS.value,
        pass_flag=True,
        environment_id=stack["env_id"],
        telemetry_status="ENRICHED",
    )
    try:
        with project_context(project_id, "DEV", False):
            async with SessionLocal() as db:
                record = await db.get(ExecutionRecord, execution_id)
                ref = await trace_store.save_execution_trace(
                    project_id=project_id,
                    execution_id=execution_id,
                    task_id=None,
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
                        session_id="sess-b19",
                    )
                )
                await db.commit()

                result = await refresh_execution_telemetry(execution_id, db=db)
                assert result.telemetry_status == "PENDING"
                record = await db.get(ExecutionRecord, execution_id)
                data = await trace_store.read_execution_trace(
                    project_id=project_id, ref=str(record.trace_blob_ref)
                )
                assert data["telemetry"]["pending_sync_fallback"] is True

                sync_calls = 0

                async def fake_collect_session_sync(provider: Any, ctx: Any, *, timeout_seconds: float = 3.0):
                    nonlocal sync_calls
                    sync_calls += 1
                    return telemetry_runner.TelemetryCollectResult.complete()

                monkeypatch.setattr(telemetry_runner, "collect_session_sync", fake_collect_session_sync)
                record.telemetry_next_retry_at = now()
                await db.commit()

                async with open_bypass_session() as probe:
                    project = await probe.get(Project, project_id)
                    candidate = {
                        "execution_id": execution_id,
                        "project_id": project_id,
                        "stage": project.stage,
                        "reclaim_count": 0,
                        "status": "PENDING",
                        "attempts": 0,
                        "domain_id": int(project.domain_id),
                        "domain_code": None,
                        "provider_id": stack["provider_id"],
                    }
                processed = await telemetry_scheduler.process_execution(candidate)
                assert processed is True
                assert sync_calls == 1, "仅同步轨道底座的手工重拉必须真正请求同步轨道"
                await db.refresh(record)
                assert record.telemetry_status == "ENRICHED"
                assert int(record.telemetry_attempts or 0) == 1
    finally:
        await _drop_provider_env(stack, [execution_id])
        await _drop_cases([case_id])


def test_audit020_defer_backoff_grows_with_record_age() -> None:
    fresh = SimpleNamespace(finished_at=now())
    middle = SimpleNamespace(finished_at=now() - timedelta(minutes=5))
    old = SimpleNamespace(finished_at=now() - timedelta(minutes=30))
    for _ in range(20):
        assert 5.0 <= telemetry_scheduler._defer_delay_seconds(fresh.finished_at) <= 15.0
        assert 15.0 <= telemetry_scheduler._defer_delay_seconds(middle.finished_at) <= 30.0
        assert 30.0 <= telemetry_scheduler._defer_delay_seconds(old.finished_at) <= 60.0
    assert 5.0 <= telemetry_scheduler._defer_delay_seconds(None) <= 15.0


async def test_audit020_candidates_fair_share_per_provider() -> None:
    """底座 A 有 60 条高频顺延候选、底座 B 有 5 条到期候选：单轮候选必含 B 的全部 5 条。"""
    if not await _db_ready():
        pytest.skip("PostgreSQL 不可用")
    stack_a = await _make_provider_env()
    stack_b = await _make_provider_env()
    case_id = await _make_case("AUDIT-B-T20")
    ids_a: list[int] = []
    ids_b: list[int] = []
    try:
        base = now() - timedelta(seconds=30)
        for index in range(60):
            ids_a.append(
                await _make_execution(
                    case_id,
                    status=ExecutionStatus.PASS.value,
                    environment_id=stack_a["env_id"],
                    telemetry_status="PENDING",
                    telemetry_next_retry_at=base + timedelta(milliseconds=index),
                )
            )
        for index in range(5):
            ids_b.append(
                await _make_execution(
                    case_id,
                    status=ExecutionStatus.PASS.value,
                    environment_id=stack_b["env_id"],
                    telemetry_status="PENDING",
                    telemetry_next_retry_at=base + timedelta(seconds=1, milliseconds=index),
                )
            )
        candidates = await telemetry_scheduler._candidates(50)
        returned_ids = {item["execution_id"] for item in candidates}
        assert set(ids_b) <= returned_ids, "拥塞底座不得饿死其他底座的到期候选"
        assert len(candidates) <= 50
        a_count = sum(1 for item in candidates if item["provider_id"] == stack_a["provider_id"])
        # 拥塞底座 A 优先配额 = 50 // 5 = 10；剩余槽位才按到期时间全局补齐
        assert a_count >= 10
        ranked_first = candidates[:15]
        assert sum(1 for item in ranked_first if item["provider_id"] == stack_a["provider_id"]) == 10
    finally:
        await _drop_provider_env(stack_a, ids_a)
        await _drop_provider_env(stack_b, ids_b)
        await _drop_cases([case_id])


# --------------------------------------------------------------------------- #
# AUDIT-021
# --------------------------------------------------------------------------- #
async def test_audit021_case_history_export_hydrates_cold_trace() -> None:
    """冷热分离落盘的执行经用例历史导出行组装后，重型字段非 null 且 final_answer 不被截断。"""
    if not await _db_ready():
        pytest.skip("PostgreSQL 不可用")
    from agent_eval.api.v1.cases import _collect_case_history_rows

    project_id = await _default_project_id()
    case_id = await _make_case("AUDIT-B-T21")
    execution_id = await _make_execution(case_id, status=ExecutionStatus.PASS.value, pass_flag=True)
    long_answer = "本月账单合计 268.50 元，共 4 笔。" * 120
    try:
        with project_context(project_id, "DEV", False):
            async with SessionLocal() as db:
                record = await db.get(ExecutionRecord, execution_id)
                ref = await trace_store.write_turn_payload(
                    project_id=project_id,
                    execution_id=execution_id,
                    task_id=None,
                    turn_index=0,
                    payload={
                        "request_payload": {"message": "q"},
                        "response_raw": {"answer": long_answer},
                        "tool_calls": [{"name": "query_bill"}],
                        "final_answer": long_answer,
                        "telemetry_tracks": {
                            "session_sync": {
                                "track_key": "session_sync",
                                "status": "OK",
                            }
                        },
                    },
                )
                db.add(
                    TurnTrace(
                        execution_id=execution_id,
                        turn_index=0,
                        query="本月账单",
                        input_source="USER",
                        final_answer=long_answer[:1000],
                        trace_blob_ref=ref.ref,
                    )
                )
                record.trace_blob_ref = ref.ref
                await db.commit()
                await trace_store.save_execution_trace(
                    project_id=project_id,
                    execution_id=execution_id,
                    task_id=None,
                    payload={"telemetry": {"last_error": None}},
                    trace_ref=ref.ref,
                    merge=True,
                )
        with project_context(project_id, "DEV", False):
            # 用独立会话读取，模拟真实请求（每请求新 session，关系随 selectin 重新加载）
            async with SessionLocal() as db:
                case = await db.get(TestCase, case_id)
                rows = await _collect_case_history_rows(db, case, include_sandbox=True)
        assert len(rows) == 1
        turn = rows[0]["turns"][0]
        assert turn["request_payload"] == {"message": "q"}
        assert turn["response_raw"] == {"answer": long_answer}
        assert turn["tool_calls"] == [{"name": "query_bill"}]
        assert turn["telemetry_tracks"]["session_sync"]["status"] == "OK"
        assert rows[0]["telemetry"] == {"last_error": None}
        assert rows[0]["final_answer"] == long_answer
        assert len(rows[0]["final_answer"]) > 1000, "长 final_answer 不得被 1000 字摘要截断"
    finally:
        await _drop_executions([execution_id])
        await _drop_cases([case_id])


async def test_audit021_task_result_export_keeps_cold_telemetry() -> None:
    """批量任务导出行与单笔执行详情一致：保留冷盘根键 telemetry 与轮次 telemetry_tracks。"""
    if not await _db_ready():
        pytest.skip("PostgreSQL 不可用")
    from agent_eval.api.v1.tasks import _collect_task_results

    project_id = await _default_project_id()
    case_id = await _make_case("AUDIT-B-T21T")
    execution_id = await _make_execution(
        case_id, status=ExecutionStatus.PASS.value, pass_flag=True
    )
    task_id: int | None = None
    try:
        async with SessionLocal() as db:
            task = BatchTask(
                code=f"AUDIT-B-T21T-{uuid.uuid4().hex[:6]}",
                name="telemetry 导出回归",
                status="COMPLETED",
                control_state="FINISHED",
                case_ids=[case_id],
                total_cases=1,
                concurrency=1,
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
            await db.flush()
            task_id = int(task.id)
            await db.execute(
                update(ExecutionRecord)
                .where(ExecutionRecord.id == execution_id)
                .values(task_id=task_id)
            )
            await db.commit()

        with project_context(project_id, "DEV", False):
            async with SessionLocal() as db:
                record = await db.get(ExecutionRecord, execution_id)
                ref = await trace_store.write_turn_payload(
                    project_id=project_id,
                    execution_id=execution_id,
                    task_id=task_id,
                    turn_index=0,
                    payload={
                        "query": "本月账单",
                        "final_answer": "合计 268.50 元",
                        "telemetry_tracks": {
                            "session_sync": {
                                "track_key": "session_sync",
                                "track_label": "同步调用链",
                                "status": "OK",
                                "data_queries": [{"engine": "SQL"}],
                            }
                        },
                    },
                )
                db.add(
                    TurnTrace(
                        execution_id=execution_id,
                        turn_index=0,
                        query="本月账单",
                        input_source="USER",
                        final_answer="合计 268.50 元",
                        trace_blob_ref=ref.ref,
                    )
                )
                record.trace_blob_ref = ref.ref
                await db.commit()
                # 根键 telemetry 与轮次一起落同一份冷盘文件。
                await trace_store.save_execution_trace(
                    project_id=project_id,
                    execution_id=execution_id,
                    task_id=task_id,
                    payload={
                        "telemetry": {
                            "last_error": None,
                            "telemetry_meta": {"tracks": 1},
                        }
                    },
                    trace_ref=ref.ref,
                    merge=True,
                )

        with project_context(project_id, "DEV", False):
            async with SessionLocal() as db:
                task = await db.get(BatchTask, task_id)
                assert task is not None
                rows = await _collect_task_results(db, task, latest_per_case=True)
        assert len(rows) == 1
        assert rows[0]["telemetry"] == {
            "last_error": None,
            "telemetry_meta": {"tracks": 1},
        }
        track = rows[0]["turns"][0]["telemetry_tracks"]["session_sync"]
        assert track["status"] == "OK"
        assert track["data_queries"][0]["engine"] == "SQL"
    finally:
        await _drop_executions([execution_id])
        if task_id is not None:
            async with open_bypass_session() as db:
                await db.execute(delete(BatchTask).where(BatchTask.id == task_id))
                await db.commit()
        await _drop_cases([case_id])


# --------------------------------------------------------------------------- #
# AUDIT-022
# --------------------------------------------------------------------------- #
async def _make_task_with_outcomes() -> tuple[int, list[int], list[int]]:
    """构造 COMPLETED(PASS) + COMPLETED(FAIL) + ABORTED 的任务（每用例最新一次执行），返回 (task_id, exec_ids, case_ids)。"""
    case_ids = [await _make_case("AUDIT-B-T22") for _ in range(3)]
    exec_ids = [
        await _make_execution(case_ids[0], status=ExecutionStatus.PASS.value, pass_flag=True),
        await _make_execution(case_ids[1], status=ExecutionStatus.FAIL.value, pass_flag=False),
        await _make_execution(case_ids[2], status=ExecutionStatus.ABORTED.value, pass_flag=None),
    ]
    async with SessionLocal() as db:
        task = BatchTask(
            code=f"AUDIT-B-T22-{uuid.uuid4().hex[:6]}",
            name="通过率口径",
            status="COMPLETED",
            control_state="FINISHED",
            case_ids=case_ids,
            total_cases=3,
            concurrency=3,
            qps_limit=50,
            retry_on_env_error=False,
            max_env_retries=0,
            retry_on_error=False,
            max_error_retries=0,
            schedule_type="IMMEDIATE",
            created_by="pytest",
            started_at=now() - timedelta(minutes=5),
            finished_at=now(),
        )
        db.add(task)
        await db.flush()
        await db.execute(update(ExecutionRecord).where(ExecutionRecord.id.in_(exec_ids)).values(task_id=task.id))
        await db.commit()
        return int(task.id), exec_ids, case_ids


async def _pass_rate_from_api() -> dict[str, Any]:
    from agent_eval.api.v1 import executions as executions_api

    async with SessionLocal() as db:
        result = await executions_api.execution_pass_rate(hours=1, db=db)
        return result.model_dump(mode="json")


async def test_audit022_pass_rate_denominator_excludes_aborted_everywhere() -> None:
    if not await _db_ready():
        pytest.skip("PostgreSQL 不可用")
    from agent_eval.api.v1 import tasks as tasks_api
    from agent_eval.schemas.task import TaskMetrics
    from agent_eval.services.io.multi_round_report import RoundData, round_aggregates

    task_id, exec_ids, case_ids = await _make_task_with_outcomes()
    legacy_id: int | None = None
    try:
        async with SessionLocal() as db:
            task = await db.get(BatchTask, task_id)
            metrics = await compute_task_metrics(db, task)
            assert metrics.status_distribution.ABORTED == 1
            assert metrics.finished_cases == 2 and metrics.pass_rate == 50.0

            summary = await tasks_api.task_failure_summary(task_id, latest_per_case=False, db=db)
            assert summary["measured"] == 2 and summary["passed"] == 1 and summary["pass_rate"] == 50.0
            assert summary["total"] == 3
            assert "ABORTED" not in summary["status_counts"]

        # /executions/pass-rate：插入 legacy ABORTED(pass_flag=False) 行前后 measured 不变
        from agent_eval.core.cache import read_cache

        project_id = await _default_project_id()
        await read_cache.bump_epoch("stats_p", project_id)
        before = await _pass_rate_from_api()
        legacy_id = await _make_execution(
            case_ids[2], status=ExecutionStatus.ABORTED.value, pass_flag=False, task_id=task_id
        )
        # 与真实执行收口一致：直接写库后主动递增统计 Epoch，绕开读缓存
        await read_cache.bump_epoch("stats_p", project_id)
        after = await _pass_rate_from_api()
        assert after["measured"] == before["measured"], "legacy ABORTED(pass_flag=False) 不得计入分母"
        assert after["total"] >= before["total"] + 1

        # 多轮报表：ABORTED 不计入 measured，通过率与 TaskMetrics 一致
        dist = metrics.status_distribution
        rd = RoundData(
            task=task,
            metrics=TaskMetrics(
                task_id=task_id,
                status="COMPLETED",
                control_state="FINISHED",
                total_cases=3,
                finished_cases=2,
                progress=66.67,
                status_distribution=dist,
                pass_rate=50.0,
                avg_score=0.0,
                avg_ttft_ms=0.0,
                avg_latency_ms=0.0,
                p95_latency_ms=0.0,
                avg_turns=0.0,
                simulator_tokens=0,
                judge_tokens=0,
                total_tokens=0,
                env_retry_count=0,
                retry_count=0,
                eta_seconds=None,
                elapsed_seconds=1.0,
                throughput_per_minute=0.0,
            ),
            rows=[],
            round_seq=1,
            chain_index=1,
        )
        aggregates = round_aggregates([rd])
        assert aggregates[0]["pass_rate"] == 50.0
        assert aggregates[0]["aborted_count"] == 1
    finally:
        ids = exec_ids + ([legacy_id] if legacy_id else [])
        async with open_bypass_session() as db:
            await db.execute(delete(ExecutionRecord).where(ExecutionRecord.id.in_(ids)))
            await db.execute(delete(BatchTask).where(BatchTask.id == task_id))
            await db.commit()
        await _drop_cases(case_ids)


async def test_audit022_mark_aborted_leaves_pass_flag_null() -> None:
    if not await _db_ready():
        pytest.skip("PostgreSQL 不可用")
    from agent_eval.services.engine.executor import _ExecutionFence, _RunProgress

    case_id = await _make_case("AUDIT-B-T22B")
    execution_id = await _make_execution(case_id, worker_id="audit-b-abort")
    try:
        await CaseExecutor()._mark_aborted(
            execution_id,
            progress=_RunProgress(fence=_ExecutionFence(worker_id="audit-b-abort", reclaim_count=0)),
        )
        record = await _get_record(execution_id)
        assert record.status == ExecutionStatus.ABORTED.value
        assert record.pass_flag is None
    finally:
        await _drop_executions([execution_id])
        await _drop_cases([case_id])


# --------------------------------------------------------------------------- #
# AUDIT-023
# --------------------------------------------------------------------------- #
def test_audit023_review_invalidating_fields_cover_pass_semantics() -> None:
    from agent_eval.services.revision.snapshot import REVIEW_INVALIDATING_FIELDS

    assert {
        "pass_threshold",
        "request_variables",
        "judge_model_ids",
        "judge_template_id",
        "prompt_overrides",
        "hidden_context",
        "persona_description",
    } <= REVIEW_INVALIDATING_FIELDS


async def test_audit023_updating_pass_semantics_returns_approved_case_to_pending() -> None:
    if not await _db_ready():
        pytest.skip("PostgreSQL 不可用")
    from agent_eval.api.v1.cases import update_case
    from agent_eval.schemas.case import CaseUpdate

    case_id = await _make_case("AUDIT-B-T23")
    try:
        async with SessionLocal() as db:
            case = await db.get(TestCase, case_id)
            case.review_status = "APPROVED"
            case.reviewed_by = "admin"
            case.risk_level = "LOW"
            await db.commit()
            for payload in (
                CaseUpdate(pass_threshold=10),
                CaseUpdate(judge_model_ids=[1942]),
                CaseUpdate(request_variables={"userid": "u2"}),
            ):
                case = await db.get(TestCase, case_id)
                case.review_status = "APPROVED"
                case.reviewed_by = "admin"
                await db.commit()
                await update_case(case_id, payload, db=db, user=_admin("case:update"))
                await db.refresh(case)
                assert case.review_status == "PENDING", payload
                assert case.reviewed_by is None
    finally:
        async with open_bypass_session() as db:
            await db.execute(text("DELETE FROM test_case_revision WHERE case_id = :c"), {"c": case_id})
            await db.commit()
        await _drop_cases([case_id])


async def test_audit023_rollback_promotes_high_risk_not_required_to_pending() -> None:
    if not await _db_ready():
        pytest.skip("PostgreSQL 不可用")
    from agent_eval.api.v1.cases import rollback_case
    from agent_eval.models.enums import RevisionChangeType
    from agent_eval.models.test_case import TestCaseRevision
    from agent_eval.schemas.case import RollbackRequest
    from agent_eval.services.revision.snapshot import build_snapshot

    case_id = await _make_case("AUDIT-B-T23B")
    try:
        async with SessionLocal() as db:
            case = await db.get(TestCase, case_id)
            case.risk_level = "HIGH"
            case.review_status = "PENDING"
            case.query = "v1"
            await db.commit()
            db.add(
                TestCaseRevision(
                    case_id=case.id,
                    version=1,
                    change_type=RevisionChangeType.CREATE.value,
                    operator="admin",
                    summary="创建",
                    snapshot=build_snapshot(case),
                )
            )
            case.risk_level = "LOW"
            case.review_status = "NOT_REQUIRED"
            case.query = "v2"
            case.current_version = 2
            await db.commit()
            await rollback_case(
                case_id, RollbackRequest(version=1), db=db, operator="admin", user=_admin("case:rollback")
            )
            await db.refresh(case)
            assert case.risk_level == "HIGH"
            assert case.review_status == "PENDING", "回滚不得留下 HIGH + NOT_REQUIRED"
    finally:
        async with open_bypass_session() as db:
            await db.execute(text("DELETE FROM test_case_revision WHERE case_id = :c"), {"c": case_id})
            await db.commit()
        await _drop_cases([case_id])


# --------------------------------------------------------------------------- #
# AUDIT-024
# --------------------------------------------------------------------------- #
async def test_audit024_claim_respects_db_running_cap_when_redis_slots_empty(monkeypatch) -> None:
    """Valkey 重启后 ZSET 为空：项目 / 环境 / 任务三维认领仍受 DB RUNNING 上限约束。"""
    if not await _db_ready():
        pytest.skip("PostgreSQL 不可用")
    project_id = await _default_project_id()
    case_id = await _make_case("AUDIT-B-T24")
    stack = await _make_provider_env()

    async def empty_zstore_avail(scope: str, key: Any, limit: int) -> int:
        return int(limit)

    async def always_acquire(*_a: Any, **_k: Any) -> bool:
        return True

    async def noop_release(*_a: Any, **_k: Any) -> None:
        return None

    monkeypatch.setattr(control_store, "available_concurrency_slots", empty_zstore_avail)
    monkeypatch.setattr(control_store, "acquire_concurrency_slot", always_acquire)
    monkeypatch.setattr(control_store, "release_concurrency_slot", noop_release)

    # 环境维度：max_concurrency=1，已有 1 条 RUNNING → 同环境 QUEUED 不得再认领
    async with SessionLocal() as db:
        env = await db.get(Environment, stack["env_id"])
        env.max_concurrency = 1
        await db.commit()
    running_env = await _make_execution(case_id, worker_id="other-worker", environment_id=stack["env_id"])
    queued_env = await _make_execution(case_id, status=ExecutionStatus.QUEUED.value, environment_id=stack["env_id"])
    try:
        assert await queue_module.claim_batch("audit-b-env", limit=5) == [], "环境 DB RUNNING 已达上限，不得再认领"
        assert (await _get_record(queued_env)).status == ExecutionStatus.QUEUED.value

        # 任务维度：concurrency=1，已有 1 条 RUNNING → 同任务 QUEUED 不得再认领
        async with SessionLocal() as db:
            task = BatchTask(
                code=f"AUDIT-B-T24-{uuid.uuid4().hex[:6]}",
                name="任务并发兜底",
                status="RUNNING",
                control_state="RUNNING",
                case_ids=[case_id, case_id],
                total_cases=2,
                concurrency=1,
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
            task_id = int(task.id)
        running_task = await _make_execution(case_id, worker_id="other-worker", task_id=task_id)
        queued_task = await _make_execution(case_id, status=ExecutionStatus.QUEUED.value, task_id=task_id)
        try:
            assert await queue_module.claim_batch("audit-b-task", limit=5) == [], "任务 DB RUNNING 已达 concurrency，不得再认领"
            assert (await _get_record(queued_task)).status == ExecutionStatus.QUEUED.value
        finally:
            async with open_bypass_session() as db:
                await db.execute(delete(ExecutionRecord).where(ExecutionRecord.id.in_([running_task, queued_task])))
                await db.execute(delete(BatchTask).where(BatchTask.id == task_id))
                await db.commit()

        # 项目维度：max_concurrency=1 且已有 1 条 RUNNING（无环境）→ 不得再认领
        async with open_bypass_session() as db:
            original = await db.scalar(text("SELECT max_concurrency FROM project WHERE id = :id"), {"id": project_id})
            await db.execute(text("UPDATE project SET max_concurrency = 1 WHERE id = :id"), {"id": project_id})
            await db.commit()
        running_project = await _make_execution(case_id, worker_id="other-worker")
        queued_project = await _make_execution(case_id, status=ExecutionStatus.QUEUED.value)
        try:
            assert await queue_module.claim_batch("audit-b-project", limit=5) == [], "项目 DB RUNNING 已达 max_concurrency，不得再认领"
            assert (await _get_record(queued_project)).status == ExecutionStatus.QUEUED.value
        finally:
            await _drop_executions([running_project, queued_project])
            async with open_bypass_session() as db:
                await db.execute(text("UPDATE project SET max_concurrency = :m WHERE id = :id"), {"m": original, "id": project_id})
                await db.commit()
    finally:
        await _drop_executions([running_env, queued_env])
        await _drop_provider_env(stack, [])
        await _drop_cases([case_id])


# --------------------------------------------------------------------------- #
# AUDIT-025
# --------------------------------------------------------------------------- #
async def test_audit025_standalone_worker_requires_redis_flag(monkeypatch) -> None:
    monkeypatch.setattr(settings, "inline_worker_enabled", False)
    monkeypatch.setattr(settings, "worker_allow_local_control_store", False)
    assert queue_module.standalone_worker_requires_redis() is True
    monkeypatch.setattr(settings, "inline_worker_enabled", True)
    assert queue_module.standalone_worker_requires_redis() is False
    monkeypatch.setattr(settings, "inline_worker_enabled", False)
    monkeypatch.setattr(settings, "worker_allow_local_control_store", True)
    assert queue_module.standalone_worker_requires_redis() is False


async def test_audit025_claim_batch_fails_closed_without_redis(monkeypatch) -> None:
    if not await _db_ready():
        pytest.skip("PostgreSQL 不可用")
    monkeypatch.setattr(settings, "inline_worker_enabled", False)
    monkeypatch.setattr(settings, "worker_allow_local_control_store", False)

    async def ping_down() -> bool:
        return False

    monkeypatch.setattr(control_store, "ping", ping_down)
    monkeypatch.setattr(control_store, "_connected", False)
    claimed = await queue_module.claim_batch("audit-b-fc", limit=3)
    assert claimed == [], "独立 Worker 下 Redis 不可达必须拒绝认领"


async def test_audit025_worker_startup_fails_closed_without_redis(monkeypatch) -> None:
    if not await _db_ready():
        pytest.skip("PostgreSQL 不可用")
    from agent_eval import worker_main

    monkeypatch.setattr(settings, "inline_worker_enabled", False)
    monkeypatch.setattr(settings, "worker_allow_local_control_store", False)

    async def failed_connect(self: Any) -> None:
        self._redis = None
        self._connected = False

    monkeypatch.setattr(type(control_store), "connect", failed_connect)
    monkeypatch.setattr(type(control_store), "using_redis", property(lambda self: False))
    exit_code = await worker_main.ensure_control_plane("audit-b-startup")
    assert exit_code == worker_main.WORKER_CONTROL_PLANE_UNAVAILABLE_EXIT_CODE

    monkeypatch.setattr(type(control_store), "using_redis", property(lambda self: True))
    assert await worker_main.ensure_control_plane("audit-b-startup") is None


# --------------------------------------------------------------------------- #
# AUDIT-026
# --------------------------------------------------------------------------- #
def test_audit026_project_create_rejects_inverted_retention() -> None:
    from agent_eval.api.v1.workspaces import ProjectCreate

    with pytest.raises(PydanticValidationError):
        ProjectCreate(domain_id=1, code="audit-b-bad", name="bad", stage="DEV", trace_retention_days=60, execution_retention_days=30)
    with pytest.raises(PydanticValidationError):
        ProjectCreate(domain_id=1, code="audit-b-bad", name="bad", stage="DEV", execution_retention_days=90, task_retention_days=30)
    ok = ProjectCreate(domain_id=1, code="audit-b-ok", name="ok", stage="DEV", trace_retention_days=14, execution_retention_days=30, task_retention_days=30)
    assert ok.task_retention_days == 30


@pytest.fixture(scope="module")
async def client() -> Any:
    if not await _db_ready():
        pytest.skip("PostgreSQL 不可用")
    from agent_eval.main import app

    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test/api/v1", timeout=60) as http:
            resp = await http.post(
                "/auth/login",
                json={"username": settings.admin_username, "password": settings.admin_password},
            )
            assert resp.status_code == 200, resp.text
            http.headers["Authorization"] = f"Bearer {resp.json()['access_token']}"
            yield http


async def test_audit026_patch_project_retention_validates_against_current_values(client) -> None:
    """PATCH 只改 trace_retention_days 时与项目当前 execution 值合并校验，非法 422。"""
    project_id = await _default_project_id()
    resp = await client.patch(f"/workspaces/projects/{project_id}", json={"trace_retention_days": 60})
    assert resp.status_code == 422, resp.text
    assert "RETENTION_DAYS" in resp.text
    # 与当前值合并后合法的部分更新仍可通过（trace 不超过 execution=30）
    resp = await client.patch(f"/workspaces/projects/{project_id}", json={"trace_retention_days": 14})
    assert resp.status_code == 200, resp.text


async def test_audit026_cleanup_tolerates_single_misconfigured_project(monkeypatch) -> None:
    """数据库中存在一个留存配置非法的项目：清理与 preview 仍正常处理其余合法项目。"""
    if not await _db_ready():
        pytest.skip("PostgreSQL 不可用")
    from agent_eval.services.maintenance.cleanup import CleanupService
    from agent_eval.services.maintenance.retention import RetentionPolicy

    project_id = await _default_project_id()
    suffix = uuid.uuid4().hex[:8]
    async with open_bypass_session() as db:
        good = await db.get(Project, project_id)
        domain = AgentDomain(code=f"audit-b-{suffix}", name="审计脏配置域", is_active=True)
        db.add(domain)
        await db.flush()
        dirty = Project(
            domain_id=int(domain.id),
            code=f"audit-b-dirty-{suffix}",
            name="审计脏配置项目",
            stage="QA",
            is_active=False,
            trace_retention_days=60,
            execution_retention_days=30,
            task_retention_days=30,
        )
        db.add(dirty)
        await db.commit()
        dirty_id = int(dirty.id)
        domain_id = int(domain.id)
    service = CleanupService(RetentionPolicy.from_settings())

    async def two_projects(project_id_arg: Any) -> list[Any]:
        return [dirty, good]

    monkeypatch.setattr(service, "_target_projects", two_projects)
    try:
        preview = await service.preview(project_id=None)
        assert [item["project_id"] for item in preview.errors] == [dirty_id]
        assert "ValidationError" in preview.errors[0]["error"]

        finished: list[tuple[int, str]] = []
        real_finish = service._finish_run

        async def record_finish(project_id_arg: int, run_id: int, **kwargs: Any) -> None:
            finished.append((int(project_id_arg), str(kwargs.get("status"))))
            await real_finish(project_id_arg, run_id, **kwargs)

        monkeypatch.setattr(service, "_finish_run", record_finish)
        result = await service.run(dry_run=True, project_id=None)
        assert result.status == "COMPLETED"
        assert (dirty_id, "FAILED") in finished, "非法配置项目的 run 应被标 FAILED"
        assert (project_id, "COMPLETED") in finished, "合法项目必须继续被处理"
    finally:
        async with open_bypass_session() as db:
            await db.execute(text("DELETE FROM maintenance_run WHERE project_id IN (:a, :b)"), {"a": dirty_id, "b": project_id})
            await db.execute(delete(Project).where(Project.id == dirty_id))
            await db.execute(delete(AgentDomain).where(AgentDomain.id == domain_id))
            await db.commit()


# --------------------------------------------------------------------------- #
# AUDIT-027
# --------------------------------------------------------------------------- #
async def test_audit027_terminal_notification_is_idempotent_across_finalize_calls(monkeypatch) -> None:
    """终止含多条在途用例的任务并多次 finalize：仅 1 条 task.aborted 事件，且只全表重算 1 次。"""
    if not await _db_ready():
        pytest.skip("PostgreSQL 不可用")
    case_id = await _make_case("AUDIT-B-T27")
    exec_ids = [
        await _make_execution(case_id, status=ExecutionStatus.ABORTED.value, pass_flag=None)
        for _ in range(3)
    ]
    async with SessionLocal() as db:
        task = BatchTask(
            code=f"AUDIT-B-T27-{uuid.uuid4().hex[:6]}",
            name="终止通知幂等",
            status="ABORTED",
            control_state="ABORTED",
            case_ids=[case_id] * 3,
            total_cases=3,
            concurrency=3,
            qps_limit=50,
            retry_on_env_error=False,
            max_env_retries=0,
            retry_on_error=False,
            max_error_retries=0,
            schedule_type="IMMEDIATE",
            created_by="pytest",
            started_at=now() - timedelta(minutes=1),
            # 任务终止快照早于各在途用例的收口时刻 → 首次 finalize 会补算一次
            finished_at=now() - timedelta(seconds=30),
        )
        db.add(task)
        await db.flush()
        await db.execute(update(ExecutionRecord).where(ExecutionRecord.id.in_(exec_ids)).values(task_id=task.id))
        await db.commit()
        task_id = int(task.id)
    async with open_bypass_session() as db:
        await db.execute(update(ExecutionRecord).where(ExecutionRecord.id.in_(exec_ids)).values(finished_at=now()))
        await db.commit()
    metric_calls = 0
    real_metrics = queue_module.compute_task_metrics

    async def counting_metrics(db: Any, task: Any) -> Any:
        nonlocal metric_calls
        metric_calls += 1
        return await real_metrics(db, task)

    monkeypatch.setattr(queue_module, "compute_task_metrics", counting_metrics)
    try:
        for _ in range(3):
            await queue_module.finalize_task(task_id)
        async with open_bypass_session() as db:
            events = (
                await db.execute(
                    select(NotificationEvent).where(
                        NotificationEvent.event_type == "task.aborted",
                        NotificationEvent.resource_id == str(task_id),
                    )
                )
            ).scalars().all()
            assert len(events) == 1, "同一任务终态只能产生 1 条 task.aborted 通知事件"
            assert events[0].event_uid == f"task-terminal:{task_id}:ABORTED"
            await db.execute(delete(NotificationEvent).where(NotificationEvent.id == events[0].id))
            await db.commit()
        assert metric_calls == 1, "汇总无变化时不得重复全表重算"
    finally:
        async with open_bypass_session() as db:
            await db.execute(delete(ExecutionRecord).where(ExecutionRecord.id.in_(exec_ids)))
            await db.execute(delete(BatchTask).where(BatchTask.id == task_id))
            await db.commit()
        await _drop_cases([case_id])

