"""ARCH-005 WP-01：多 Worker 并发抢占与故障接管加固故障注入验收。

覆盖：
1. Fix-1：旧 Worker 写入 Turn 1~3 后崩溃，Worker B 接管（reclaim_count=1）
   原子清场旧 TurnTrace / JudgeResult / FactResult 与冷盘 Trace，B 仅跑 2 轮后
   ``turn_trace`` 只有 2 轮且冷盘无 Turn 3 残留；
2. Fix-2：同 worker_id 旧代际调用 ``renew_lease(..., reclaim_count=0)`` 返回 False；
3. Fix-3：8 个 Worker 并发争抢 project_limit=2 的 20 条 QUEUED 用例，
   同时 RUNNING 恒 <= 2，且预检把无效软抢占回滚显著收敛；
4. Fix-4：``SLOT_LOSS_POLICY=YIELD`` 下连续 3 次槽位丢失安全让出且不产生脏终态。
"""

from __future__ import annotations

import asyncio
import time
import uuid
from datetime import timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy import delete, func, select, text

from agent_eval.core.config import settings
from agent_eval.core.control_store import control_store
from agent_eval.db.base import now
from agent_eval.db.session import SessionLocal, open_bypass_session
from agent_eval.models.enums import ExecutionStatus
from agent_eval.models.execution import ExecutionRecord, JudgeResult, TurnTrace
from agent_eval.models.gold_query import FactResult
from agent_eval.models.task import BatchTask
from agent_eval.models.test_case import TestCase
from agent_eval.models.workspace import Project
from agent_eval.services.engine import executor as executor_module
from agent_eval.services.engine import queue as queue_module
from agent_eval.services.engine import scheduler as scheduler_module
from agent_eval.services.engine.executor import (
    CaseExecutor,
    _ExecutionFence,
    _RunProgress,
)
from agent_eval.services.engine.queue import ClaimedCase, claim_batch, renew_lease
from agent_eval.services.storage.trace_store import trace_store

pytestmark = pytest.mark.asyncio


async def _db_ready() -> bool:
    try:
        async with SessionLocal() as db:
            await db.execute(text("SELECT 1"))
        return True
    except Exception:
        return False


async def _create_case_and_task(case_count: int = 1) -> tuple[int, list[int]]:
    marker = uuid.uuid4().hex[:8]
    async with SessionLocal() as db:
        cases: list[TestCase] = []
        for index in range(case_count):
            case = TestCase(
                code=f"TAKEOVER-{marker}-{index}",
                name=f"故障接管用例 {index}",
                case_type="SINGLE",
                status="ACTIVE",
                priority="P1",
                current_version=1,
                dedupe_hash=f"takeover-{marker}-{index}",
            )
            db.add(case)
            cases.append(case)
        await db.flush()
        task = BatchTask(
            code=f"TAKEOVER-T-{marker}",
            name="故障接管验收任务",
            status="PENDING",
            control_state="RUNNING",
            case_ids=[int(case.id) for case in cases],
            total_cases=len(cases),
            concurrency=max(2, case_count),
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
    async with open_bypass_session() as db:
        if task_id is not None:
            await db.execute(
                delete(ExecutionRecord).where(ExecutionRecord.task_id == task_id)
            )
            await db.execute(delete(BatchTask).where(BatchTask.id == task_id))
        for case_id in case_ids or []:
            await db.execute(delete(TestCase).where(TestCase.id == case_id))
        await db.commit()


async def _project_id_for_task(task_id: int) -> int:
    async with open_bypass_session() as db:
        project_id = await db.scalar(
            select(BatchTask.project_id).where(BatchTask.id == task_id)
        )
    assert project_id is not None
    return int(project_id)


async def _set_project_concurrency(project_id: int, value: int) -> int:
    async with open_bypass_session() as db:
        project = await db.get(Project, project_id)
        assert project is not None
        original = int(project.max_concurrency or 1)
        project.max_concurrency = value
        await db.commit()
        return original


async def test_fix1_takeover_clears_stale_turns_and_cold_trace() -> None:
    """Fix-1：接管清场旧 Turn 1~3 与冷盘文件，B 跑 2 轮后无 Turn 3 残留。"""
    if not await _db_ready():
        pytest.skip("PostgreSQL 不可用")

    task_id: int | None = None
    case_ids: list[int] | None = None
    try:
        task_id, case_ids = await _create_case_and_task(1)
        case_id = case_ids[0]
        project_id = await _project_id_for_task(task_id)

        async with SessionLocal() as db:
            task = await db.get(BatchTask, task_id)
            assert task is not None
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
                claimed_by_worker_id="worker-b",
                lease_until=now() + timedelta(seconds=60),
                reclaim_count=1,
                started_at=now(),
                turns_used=3,
                total_score=88.0,
                pass_flag=True,
                termination_status="COMPLETED",
                rule_result={"ok": True},
                judge_result={"score": 88},
                answer_grading={"pass": True},
                fact_results=[{"fact": "x"}],
                self_check={"status": "DONE"},
                diagnostics={"msg": "old"},
            )
            db.add(record)
            await db.flush()
            execution_id = int(record.id)
            ref = trace_store.build_ref(
                project_id=project_id, execution_id=execution_id, task_id=task_id
            )
            record.trace_blob_ref = ref
            for turn_index in (1, 2, 3):
                db.add(
                    TurnTrace(
                        execution_id=execution_id,
                        turn_index=turn_index,
                        query=f"old-{turn_index}",
                        input_source="STATIC",
                        final_answer=f"old-answer-{turn_index}",
                    )
                )
            db.add(
                JudgeResult(
                    execution_id=execution_id,
                    model_name="old-judge",
                    pass_flag=True,
                    total_score=88,
                )
            )
            db.add(
                FactResult(
                    execution_id=execution_id,
                    fact_id="old-fact",
                    passed=True,
                )
            )
            await db.commit()

        # 旧 Worker 冷盘：主文件 3 轮 + journal 追加第 3 轮。
        await trace_store.save_execution_trace(
            project_id=project_id,
            execution_id=execution_id,
            task_id=task_id,
            payload={
                "turns": {
                    "1": {"final_answer": "old-answer-1"},
                    "2": {"final_answer": "old-answer-2"},
                    "3": {"final_answer": "old-answer-3"},
                }
            },
            trace_ref=ref,
            merge=False,
        )
        await trace_store.write_turn_payload(
            project_id=project_id,
            execution_id=execution_id,
            task_id=task_id,
            turn_index=3,
            payload={"final_answer": "old-answer-3-journal"},
            trace_ref=ref,
        )
        stale = await trace_store.read_execution_trace(project_id=project_id, ref=ref)
        assert stale is not None and "3" in (stale.get("turns") or {})

        progress = _RunProgress(task_id=task_id)
        executor = CaseExecutor()
        trace_ref = await executor._adopt_execution(
            execution_id=execution_id,
            case_version=1,
            snapshot={
                "case_type": "SINGLE",
                "query": "new-query",
                "grading_mode": "LEGACY",
            },
            task_id=task_id,
            source="BATCH",
            environment_id=None,
            attempt_no=1,
            claimed_worker_id="worker-b",
            expected_reclaim_count=1,
            progress=progress,
        )
        assert trace_ref is not None
        assert progress.fence == _ExecutionFence(worker_id="worker-b", reclaim_count=1)
        assert progress.reclaim_count == 1

        # 接管后旧子表与汇总列原子清零。
        async with open_bypass_session() as db:
            assert (
                await db.scalar(
                    select(func.count(TurnTrace.id)).where(
                        TurnTrace.execution_id == execution_id
                    )
                )
                == 0
            )
            assert (
                await db.scalar(
                    select(func.count(JudgeResult.id)).where(
                        JudgeResult.execution_id == execution_id
                    )
                )
                == 0
            )
            assert (
                await db.scalar(
                    select(func.count(FactResult.id)).where(
                        FactResult.execution_id == execution_id
                    )
                )
                == 0
            )
            row = await db.get(ExecutionRecord, execution_id)
            assert row is not None
            assert int(row.turns_used or 0) == 0
            assert row.total_score is None
            assert row.pass_flag is None
            assert row.termination_status is None
            assert row.rule_result is None
            assert row.judge_result is None
            assert row.answer_grading is None
            assert row.fact_results is None
            assert row.self_check is None
            assert row.diagnostics is None

        # 接管后冷盘已重置：旧 Turn 3（含 journal）不得残留。
        after_reset = await trace_store.read_execution_trace(
            project_id=project_id, ref=ref
        )
        assert after_reset is not None
        assert "3" not in (after_reset.get("turns") or {})

        # Worker B 只跑 2 轮。
        for turn_index, answer in ((1, "new-1"), (2, "new-2")):
            await executor._save_turn(
                execution_id,
                {
                    "turn_index": turn_index,
                    "query": f"new-{turn_index}",
                    "input_source": "STATIC",
                    "final_answer": answer,
                },
                progress=progress,
            )

        async with open_bypass_session() as db:
            turns = list(
                (
                    await db.execute(
                        select(TurnTrace.turn_index)
                        .where(TurnTrace.execution_id == execution_id)
                        .order_by(TurnTrace.turn_index)
                    )
                ).scalars()
            )
            assert turns == [1, 2]
        cold = await trace_store.read_execution_trace(project_id=project_id, ref=ref)
        assert cold is not None
        assert set((cold.get("turns") or {}).keys()) == {"1", "2"}
        assert "old-answer-3" not in str(cold)
    finally:
        await _cleanup(task_id, case_ids)


async def test_fix2_worker_id_has_instance_suffix_and_ops_cli_prefix_match(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """静态 WORKER_ID 启动也追加 #<hex>；ops_cli 以基础名/完整名均可命中。"""
    from agent_eval import worker_main
    from agent_eval.ops_cli import _worker_id_matches

    monkeypatch.setattr(settings, "worker_id", "ae-worker-qa-1")
    first = worker_main.default_worker_id()
    second = worker_main.default_worker_id()
    assert first.startswith("ae-worker-qa-1#")
    assert first != second
    assert len(first.split("#", 1)[1]) == 6

    assert _worker_id_matches(first, "ae-worker-qa-1")
    assert _worker_id_matches(first, first)
    assert not _worker_id_matches(first, "ae-worker-qa-2")


async def test_fix2_renew_lease_rejects_stale_generation() -> None:
    """Fix-2：同 worker_id 的旧代际（reclaim_count=0）续租必须失败。"""
    if not await _db_ready():
        pytest.skip("PostgreSQL 不可用")

    task_id: int | None = None
    case_ids: list[int] | None = None
    try:
        task_id, case_ids = await _create_case_and_task(1)
        async with SessionLocal() as db:
            record = ExecutionRecord(
                trace_uid=str(uuid.uuid4()),
                task_id=task_id,
                case_id=case_ids[0],
                case_version=1,
                source="BATCH",
                status="RUNNING",
                attempt_no=1,
                claimed_by_worker_id="same-worker",
                lease_until=now() + timedelta(seconds=60),
                reclaim_count=1,
                started_at=now(),
            )
            db.add(record)
            await db.commit()
            execution_id = int(record.id)

        assert await renew_lease(execution_id, "same-worker", 0) is False
        # 旧代际不能把租约写回；行仍由新代际持有。
        async with open_bypass_session() as db:
            row = await db.get(ExecutionRecord, execution_id)
            assert row is not None and row.reclaim_count == 1
        assert await renew_lease(execution_id, "same-worker", 1) is True
    finally:
        await _cleanup(task_id, case_ids)


async def test_fix3_eight_workers_contend_narrow_quota_without_write_amplification(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fix-3：8 Worker 争抢 narrow quota，RUNNING 恒 <= 2 且回滚量收敛。"""
    if not await _db_ready():
        pytest.skip("PostgreSQL 不可用")

    monkeypatch.setattr(control_store, "_redis", None)
    monkeypatch.setattr(control_store, "_connected", False)
    monkeypatch.setattr(settings, "environment_concurrency_limit", 50)
    task_id: int | None = None
    case_ids: list[int] | None = None
    original_limit: int | None = None
    try:
        task_id, case_ids = await _create_case_and_task(20)
        project_id = await _project_id_for_task(task_id)
        original_limit = await _set_project_concurrency(project_id, 2)
        async with SessionLocal() as db:
            task = await db.get(BatchTask, task_id)
            assert task is not None
            task.status = "RUNNING"
            task.control_state = "RUNNING"
            for case_id in case_ids:
                db.add(
                    ExecutionRecord(
                        project_id=project_id,
                        project_stage=None,
                        trace_uid=str(uuid.uuid4()),
                        task_id=task_id,
                        case_id=case_id,
                        case_version=1,
                        source="BATCH",
                        status=ExecutionStatus.QUEUED.value,
                        attempt_no=1,
                        started_at=now(),
                    )
                )
            await db.commit()

        stats: dict[str, int] = {}

        async def _worker(index: int) -> list:
            return await claim_batch(
                f"contend-{index}",
                stage_filter="ALL",
                limit=1,
                task_ids=[task_id],
                stats=stats,
            )

        results = await asyncio.gather(*(_worker(i) for i in range(8)))
        claimed = [claim for batch in results for claim in batch]
        assert len(claimed) <= 2
        assert stats.get("claim_success_total", 0) == len(claimed)
        # 预检把每次锁定收敛到 limit+1，8 Worker 的最坏回滚量显著低于旧路径。
        assert stats.get("claim_rollback_total", 0) <= 6

        async with open_bypass_session() as db:
            running = await db.scalar(
                select(func.count(ExecutionRecord.id)).where(
                    ExecutionRecord.task_id == task_id,
                    ExecutionRecord.status == ExecutionStatus.RUNNING.value,
                )
            )
            queued = await db.scalar(
                select(func.count(ExecutionRecord.id)).where(
                    ExecutionRecord.task_id == task_id,
                    ExecutionRecord.status == ExecutionStatus.QUEUED.value,
                )
            )
        assert int(running or 0) <= 2
        assert int(queued or 0) + int(running or 0) == 20
    finally:
        if task_id is not None and original_limit is not None:
            await _set_project_concurrency(await _project_id_for_task(task_id), original_limit)
        await _cleanup(task_id, case_ids)


async def test_fix4_slot_loss_yield_cancels_and_requeues_safely(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fix-4：YIELD 连续 3 次槽位丢失后取消在途协程并安全让回 QUEUED。"""
    if not await _db_ready():
        pytest.skip("PostgreSQL 不可用")

    task_id: int | None = None
    case_ids: list[int] | None = None
    runner_task: asyncio.Task[None] | None = None
    original_limit: int | None = None
    monkeypatch.setattr(settings, "inline_worker_enabled", False)
    monkeypatch.setattr(settings, "case_lease_renew_seconds", 1.0)
    monkeypatch.setattr(settings, "slot_loss_policy", "YIELD")
    monkeypatch.setattr(control_store, "_redis", None)
    monkeypatch.setattr(control_store, "_connected", False)

    async def _no_slot(*_args: Any, **_kwargs: Any) -> bool:
        return False

    monkeypatch.setattr(control_store, "renew_concurrency_slot", _no_slot)
    monkeypatch.setattr(control_store, "acquire_concurrency_slot", _no_slot)

    cancelled = asyncio.Event()
    started = asyncio.Event()
    aborted_calls: list[int] = []

    # R2-P2-1：不替换整个 ``CaseExecutor.execute``，而是仅桩掉其外部依赖，
    # 让真实取消分支（yield_event 保护）参与执行，避免测试假通过。
    async def _fake_adopt(self: Any, **_kwargs: Any) -> None:
        return None

    async def _fake_load_context(_db: Any, _snapshot: Any, **_kwargs: Any):
        return SimpleNamespace(env=SimpleNamespace(id=1, secret_values=()))

    class _FakeAdapter:
        def __init__(self, env: Any) -> None:
            self.env = env
            self.sensitive_values: frozenset[str] = frozenset()

        async def aclose(self) -> None:
            return None

        def close(self) -> None:
            return None

    async def _fake_bind(self: Any, *_args: Any, **_kwargs: Any) -> None:
        return None

    async def _fake_run_single(
        self: Any, _adapter: Any, _snapshot: Any, _execution_id: int, _progress: Any
    ):
        started.set()
        try:
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            cancelled.set()
            raise
        return SimpleNamespace(records=[])

    async def _track_abort(self: Any, **_kwargs: Any) -> None:
        aborted_calls.append(1)
        raise AssertionError("slot-loss YIELD 不得写 ABORTED")

    monkeypatch.setattr(queue_module.CaseExecutor, "_adopt_execution", _fake_adopt)
    monkeypatch.setattr(
        executor_module, "load_execution_context", _fake_load_context
    )
    monkeypatch.setattr(executor_module, "TargetApiAdapter", _FakeAdapter)
    monkeypatch.setattr(
        queue_module.CaseExecutor, "_bind_environment", _fake_bind
    )
    monkeypatch.setattr(queue_module.CaseExecutor, "_run_single", _fake_run_single)
    monkeypatch.setattr(queue_module.CaseExecutor, "_mark_aborted", _track_abort)

    async def _fake_snapshot(case_id: int) -> tuple[dict[str, Any], int]:
        return ({"case_type": "SINGLE", "query": f"yield-{case_id}"}, 1)

    monkeypatch.setattr(
        scheduler_module.scheduler, "_load_case_snapshot", _fake_snapshot
    )
    try:
        task_id, case_ids = await _create_case_and_task(1)
        project_id = await _project_id_for_task(task_id)
        original_limit = await _set_project_concurrency(project_id, 5)
        async with SessionLocal() as db:
            task = await db.get(BatchTask, task_id)
            assert task is not None
            task.status = "RUNNING"
            task.control_state = "RUNNING"
            record = ExecutionRecord(
                project_id=project_id,
                project_stage=None,
                trace_uid=str(uuid.uuid4()),
                task_id=task_id,
                case_id=case_ids[0],
                case_version=1,
                source="BATCH",
                status=ExecutionStatus.RUNNING.value,
                attempt_no=1,
                claimed_by_worker_id="yield-worker",
                lease_until=now() + timedelta(seconds=60),
                started_at=now(),
            )
            db.add(record)
            await db.commit()
            execution_id = int(record.id)

        claim = ClaimedCase(
            id=execution_id,
            project_id=project_id,
            task_id=task_id,
            case_id=case_ids[0],
            case_version=1,
            environment_id=None,
            attempt_no=1,
            source="BATCH",
            project_stage=None,
            project_limit=1,
        )
        stats: dict[str, int] = {}
        runner_task = asyncio.create_task(
            queue_module._run_claimed_case(claim, "yield-worker", stats)
        )
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline and not cancelled.is_set():
            await asyncio.sleep(0.05)
        assert started.is_set(), "真实执行器未进入执行阶段"
        assert cancelled.is_set(), "连续槽位丢失后未取消在途协程"
        await asyncio.wait_for(runner_task, timeout=5)

        assert not aborted_calls, "slot-loss YIELD 不应调用 _mark_aborted"
        assert stats.get("slot_loss_events", 0) >= 1
        async with open_bypass_session() as db:
            row = await db.get(ExecutionRecord, execution_id)
            assert row is not None
            assert row.status == ExecutionStatus.QUEUED.value
            assert row.claimed_by_worker_id is None
            assert row.lease_until is None
    finally:
        if runner_task is not None and not runner_task.done():
            runner_task.cancel()
            await asyncio.gather(runner_task, return_exceptions=True)
        if task_id is not None and original_limit is not None:
            await _set_project_concurrency(await _project_id_for_task(task_id), original_limit)
        await _cleanup(task_id, case_ids)
