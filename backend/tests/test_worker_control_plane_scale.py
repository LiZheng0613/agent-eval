"""ARCH-008 WP-02：控制面减负（单条 set_config / 批量续租 / task_id 去重轮询 / LLM 限流）。"""

from __future__ import annotations

import asyncio
import uuid
from collections import OrderedDict
from types import SimpleNamespace

import pytest
from sqlalchemy import delete, select, update

from agent_eval.core import control_store as control_store_module
from agent_eval.core.config import settings
from agent_eval.db.base import now
from agent_eval.db.session import SessionLocal, open_bypass_session
from agent_eval.models.enums import ExecutionStatus
from agent_eval.models.execution import ExecutionRecord
from agent_eval.models.test_case import TestCase
from agent_eval.services.engine import judge as judge_module
from agent_eval.services.engine import queue as queue_module
from agent_eval.services.engine.executor import (
    CaseExecutor,
    _ExecutionFence,
    _RunProgress,
)


class _FakeDialect:
    name = "postgresql"


class _FakeConnection:
    def __init__(self) -> None:
        self.dialect = _FakeDialect()
        self.calls: list[tuple[str, dict]] = []

    def execute(self, statement, params=None):
        self.calls.append((str(statement), dict(params or {})))
        return None


def test_apply_rls_uses_single_sql_round_trip(monkeypatch: pytest.MonkeyPatch) -> None:
    from agent_eval.db import session as session_module

    monkeypatch.setattr(session_module, "current_project_id", lambda: 1)
    monkeypatch.setattr(session_module, "current_domain_id", lambda: 2)
    connection = _FakeConnection()
    session_module._apply_rls(connection)
    assert len(connection.calls) == 1
    sql, params = connection.calls[0]
    # 非 runtime 引擎（如迁移 DDL 连接）：只注入 5 条 RLS GUC，不设置 lock_timeout
    assert sql.count("set_config") == 5
    assert "lock_timeout" not in sql
    assert params["pid"] == "1"
    assert params["did"] == "2"


def test_apply_rls_injects_lock_timeout_for_runtime_engine_in_same_round_trip(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """AUDIT-006：运行时引擎在同一轮 set_config 中注入事务级 lock_timeout（零额外往返）。"""
    from agent_eval.core.config import settings as app_settings
    from agent_eval.db import session as session_module

    monkeypatch.setattr(session_module, "current_project_id", lambda: 1)
    monkeypatch.setattr(session_module, "current_domain_id", lambda: None)
    monkeypatch.setattr(app_settings, "postgres_lock_timeout_ms", 5000)
    connection = _FakeConnection()
    connection.engine = session_module.engine.sync_engine
    session_module._apply_rls(connection)
    assert len(connection.calls) == 1
    sql, params = connection.calls[0]
    assert sql.count("set_config") == 6
    assert "set_config('lock_timeout', :lock_timeout, true)" in sql
    assert params["lock_timeout"] == "5000ms"

    # 配置为 0 时沿用服务端默认（不限制）
    monkeypatch.setattr(app_settings, "postgres_lock_timeout_ms", 0)
    connection = _FakeConnection()
    connection.engine = session_module.engine.sync_engine
    session_module._apply_rls(connection)
    assert connection.calls[0][0].count("set_config") == 5


async def _db_ready() -> bool:
    try:
        async with SessionLocal() as db:
            await db.execute(select(1))
        return True
    except Exception:
        return False


async def _create_running_records(count: int, worker_id: str) -> list[int]:
    ids: list[int] = []
    marker = uuid.uuid4().hex[:8]
    async with open_bypass_session() as db:
        case = TestCase(
            project_id=1,
            code=f"ARCH008-SCALE-{marker}",
            name="ARCH-008 scale case",
            case_type="SINGLE",
            status="ACTIVE",
            priority="P1",
            current_version=1,
            dedupe_hash=f"arch008-scale-{marker}",
        )
        db.add(case)
        await db.flush()
        for _ in range(count):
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
            await db.flush()
            ids.append(int(record.id))
        await db.commit()
        ids.append(int(case.id))
    return ids


async def _cleanup(ids: list[int]) -> None:
    if not ids:
        return
    case_id = ids[-1]
    record_ids = ids[:-1]
    async with open_bypass_session() as db:
        if record_ids:
            await db.execute(
                delete(ExecutionRecord).where(ExecutionRecord.id.in_(record_ids))
            )
        await db.execute(delete(TestCase).where(TestCase.id == case_id))
        await db.commit()


@pytest.mark.asyncio
async def test_mark_aborted_never_overwrites_terminal_result(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """ARCH-008 P1-2：终态提交后的批量续租缺失/取消信号不得改写为 ABORTED。"""
    if not await _db_ready():
        pytest.skip("PostgreSQL 不可用")
    worker_id = f"scale-{uuid.uuid4().hex[:8]}"
    ids = await _create_running_records(1, worker_id)
    exec_id, case_id = ids[0], ids[1]
    try:
        async with open_bypass_session() as db:
            await db.execute(
                update(ExecutionRecord)
                .where(ExecutionRecord.id == exec_id)
                .values(status=ExecutionStatus.PASS.value)
            )
            await db.commit()

        runner = queue_module.WorkerRunner(worker_id=worker_id, register=False)
        runner._claims[exec_id] = queue_module.ClaimedCase(
            id=exec_id,
            project_id=1,
            task_id=None,
            case_id=case_id,
            case_version=1,
            environment_id=None,
            attempt_no=1,
            source="DEBUG",
            project_stage="DEV",
            reclaim_count=0,
        )
        finished = asyncio.create_task(asyncio.sleep(0))
        await finished
        runner._in_flight[exec_id] = finished

        async def _missing_renew(*_args, **_kwargs):
            return set()

        monkeypatch.setattr(
            queue_module, "renew_leases_batch", _missing_renew
        )
        await runner._renew_claims_batch()
        # 执行句柄已完成：控制面必须跳过取消投递。
        assert exec_id not in runner._cancel_reasons

        await CaseExecutor()._mark_aborted(
            exec_id,
            progress=_RunProgress(
                fence=_ExecutionFence(
                    worker_id=worker_id, reclaim_count=0
                )
            ),
        )
        async with open_bypass_session() as db:
            status = await db.scalar(
                select(ExecutionRecord.status).where(
                    ExecutionRecord.id == exec_id
                )
            )
        assert status == ExecutionStatus.PASS.value
    finally:
        await _cleanup(ids)


@pytest.mark.asyncio
async def test_finalize_does_not_overwrite_hard_timeout_error() -> None:
    """R2-P3-3：硬超时已写 ERROR 后，晚到的 ``_finalize`` 不得覆盖为 PASS。"""
    if not await _db_ready():
        pytest.skip("PostgreSQL 不可用")
    worker_id = f"scale-{uuid.uuid4().hex[:8]}"
    ids = await _create_running_records(1, worker_id)
    exec_id = ids[0]
    try:
        async with open_bypass_session() as db:
            await db.execute(
                update(ExecutionRecord)
                .where(ExecutionRecord.id == exec_id)
                .values(
                    status=ExecutionStatus.ERROR.value,
                    error_kind="HARD_TIMEOUT",
                )
            )
            await db.commit()

        outcome = SimpleNamespace(
            status=ExecutionStatus.PASS.value,
            pass_flag=True,
            error_kind=None,
            total_score=100.0,
            termination_status=None,
            turns_used=1,
            latency_ms=1.0,
            ttft_ms=1.0,
            simulator_tokens=0,
            judge_tokens=0,
            rule_result=None,
            judge_result=None,
            error_message=None,
            grading_mode=None,
            answer_grading=None,
            fact_results=[],
            diagnostics=None,
            lucky_pass=False,
            root_cause=None,
            grader_version=None,
            as_of=None,
            telemetry_status=None,
            telemetry_attempts=0,
            telemetry_next_retry_at=None,
            self_check=None,
            judges=[],
        )
        ctx = SimpleNamespace(
            simulator_prompt_version=None, judge_prompt_version=None
        )
        finalized = await CaseExecutor()._finalize(
            exec_id,
            outcome,
            ctx,
            progress=_RunProgress(task_id=None, trace_ref=None),
        )
        assert finalized is False
        async with open_bypass_session() as db:
            row = await db.get(ExecutionRecord, exec_id)
            assert row is not None
            assert row.status == ExecutionStatus.ERROR.value
            assert row.error_kind == "HARD_TIMEOUT"
    finally:
        await _cleanup(ids)


@pytest.mark.asyncio
async def test_get_states_batches_control_reads_in_single_mget(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """ARCH-008 P3-7：控制面批量读取只发一次 MGET。"""
    store = control_store_module.control_store
    calls: list[list[str]] = []

    class _FakeRedis:
        async def mget(self, keys):
            calls.append(list(keys))
            return ["RUNNING", None]

    fake = _FakeRedis()
    monkeypatch.setattr(store, "_redis", fake)
    monkeypatch.setattr(store, "_connected", True)
    monkeypatch.setattr(store, "_local", OrderedDict())

    states = await store.get_states([1, 2])
    assert states == {1: "RUNNING", 2: None}
    assert len(calls) == 1
    assert calls[0] == [
        f"{settings.redis_key_prefix}task:1:control",
        f"{settings.redis_key_prefix}task:2:control",
    ]


@pytest.mark.asyncio
async def test_get_states_missing_redis_key_returns_none_and_clears_local(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R2-P3-1：Redis 可达但键缺失时必须返回 None，并清除本地陈旧状态。"""
    store = control_store_module.control_store
    stale_key = store._key(5, "control")

    class _FakeRedis:
        async def mget(self, keys):
            return [None for _ in keys]

    monkeypatch.setattr(store, "_redis", _FakeRedis())
    monkeypatch.setattr(store, "_connected", True)
    monkeypatch.setattr(store, "_local", OrderedDict({stale_key: "ABORTING"}))

    states = await store.get_states([5])
    assert states == {5: None}
    assert stale_key not in store._local


@pytest.mark.asyncio
async def test_renew_leases_batch_fences_reclaim_count() -> None:
    if not await _db_ready():
        pytest.skip("PostgreSQL 不可用")
    worker_id = f"scale-{uuid.uuid4().hex[:8]}"
    ids = await _create_running_records(2, worker_id)
    try:
        renewed = await queue_module.renew_leases_batch(
            worker_id, [(ids[0], 0), (ids[1], 0)]
        )
        assert renewed == set(ids[:-1])

        async with open_bypass_session() as db:
            await db.execute(
                ExecutionRecord.__table__.update()
                .where(ExecutionRecord.id == ids[1])
                .values(reclaim_count=1)
            )
            await db.commit()
        renewed_again = await queue_module.renew_leases_batch(
            worker_id, [(ids[0], 0), (ids[1], 0)]
        )
        assert renewed_again == {ids[0]}
    finally:
        await _cleanup(ids)


@pytest.mark.asyncio
async def test_control_poll_dedupes_task_ids_into_one_query(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[str] = []

    class _FakeResult:
        def all(self):
            return [(77, "RUNNING", "RUNNING")]

    class _FakeSession:
        async def execute(self, statement):
            calls.append(str(statement))
            return _FakeResult()

    class _FakeCtx:
        async def __aenter__(self):
            return _FakeSession()

        async def __aexit__(self, *_exc):
            return False

    async def _no_aborting(_task_ids):
        return set()

    monkeypatch.setattr(queue_module, "_prefetch_aborting_tasks", _no_aborting)
    monkeypatch.setattr(queue_module, "open_bypass_session", lambda: _FakeCtx())

    runner = queue_module.WorkerRunner(worker_id="scale-worker", register=False)
    claims = [
        queue_module.ClaimedCase(
            id=index,
            project_id=1,
            task_id=77,
            case_id=index,
            case_version=1,
            environment_id=None,
            attempt_no=1,
            source="DEBUG",
            project_stage="DEV",
        )
        for index in range(50)
    ]
    runner._claims = {claim.id: claim for claim in claims}
    await runner._poll_task_control()
    assert len(calls) == 1
    assert "batch_task.id IN" in calls[0]
    assert all(not runner._cancel_reasons for _ in claims)


@pytest.mark.asyncio
async def test_llm_judge_semaphore_caps_concurrency(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "llm_judge_max_concurrency", 2)
    judge_module._judge_semaphores.clear()
    active = 0
    peak = 0
    lock = asyncio.Lock()

    async def _fake_judge_one(model, prompt, **_kwargs):
        nonlocal active, peak
        async with lock:
            active += 1
            peak = max(peak, active)
        await asyncio.sleep(0.02)
        async with lock:
            active -= 1
        return SimpleNamespace(
            model_id=model.id,
            model_name=model.name,
            pass_flag=True,
            total_score=100.0,
            dimension_scores={
                "data_accuracy": 40,
                "logic_consistency": 30,
                "goal_completion": 20,
                "tone_clarity": 10,
            },
            error_tags=[],
            reason="ok",
            raw_response={},
            judge_prompt=prompt,
            prompt_tokens=1,
            completion_tokens=1,
            policy_notes=[],
        )

    monkeypatch.setattr(judge_module, "_judge_one", _fake_judge_one)
    models = [
        SimpleNamespace(id=index, name=f"m{index}", model_name="mock")
        for index in range(6)
    ]
    aggregate, outcomes = await judge_module.run_judges(
        models=models,
        prompt_template="{{case_name}}",
        variables={"case_name": "arch008"},
        strategy="AVG",
        threshold=60,
        termination_status="COMPLETED",
    )
    assert len(outcomes) == 6
    assert aggregate["pass"] is True
    assert peak <= 2
