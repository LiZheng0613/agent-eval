"""R2-WP-03：重试入队与收口竞态、行锁内 Redis IO 剥离、LATERAL 抢占与 Redis 自动重连。

覆盖 FINAL-17 / FINAL-18 / FINAL-19 / FINAL-11。依赖本机 PostgreSQL / 进程内控制面。
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import timedelta
from typing import Any

import pytest
from sqlalchemy import delete, select, text, update

from agent_eval.core.control_store import ControlStore, control_store
from agent_eval.db.base import now
from agent_eval.db.session import open_bypass_session
from agent_eval.models.execution import ExecutionRecord
from agent_eval.models.task import BatchTask
from agent_eval.models.test_case import TestCase
from agent_eval.models.workspace import Project
from agent_eval.services.engine import queue as queue_module
from agent_eval.services.engine.queue import (
    ClaimedCase,
    _claim_candidates_stmt,
    _reopen_if_active_rows,
    enqueue_retry_if_needed,
    finalize_task,
)

pytestmark = pytest.mark.asyncio


async def _db_ready() -> bool:
    try:
        async with open_bypass_session() as db:
            await db.execute(text("SELECT 1"))
        return True
    except Exception:
        return False


async def _require_db() -> None:
    if not await _db_ready():
        pytest.skip("PostgreSQL 不可用，跳过需要落库的验收测试")


class _Fixture:
    """一条用例 + 一个 RUNNING 任务 + 可控的执行记录。"""

    def __init__(self) -> None:
        self.project_id: int | None = None
        self.case_id: int | None = None
        self.task_id: int | None = None
        self.execution_ids: list[int] = []

    async def setup(self, *, task_kwargs: dict[str, Any] | None = None, project_code: str = "ask-cause-dev") -> None:
        stamp = uuid.uuid4().hex[:8]
        async with open_bypass_session() as db:
            project = (await db.execute(select(Project).where(Project.code == project_code))).scalar_one()
            self.project_id = int(project.id)
            case = TestCase(
                project_id=self.project_id,
                code=f"R2Q-{stamp}",
                name="R2 队列加固用例",
                case_type="SINGLE",
                status="ACTIVE",
                current_version=1,
            )
            db.add(case)
            await db.flush()
            self.case_id = int(case.id)
            kwargs: dict[str, Any] = {
                "project_id": self.project_id,
                "code": f"R2Q-T-{stamp}",
                "name": "R2 队列加固任务",
                "status": "RUNNING",
                "control_state": "RUNNING",
                "case_ids": [self.case_id],
                "total_cases": 1,
                "concurrency": 5,
                "retry_on_error": True,
                "max_error_retries": 1,
            }
            kwargs.update(task_kwargs or {})
            task = BatchTask(**kwargs)
            db.add(task)
            await db.flush()
            self.task_id = int(task.id)
            await db.commit()

    async def add_execution(self, *, status: str, attempt_no: int = 1, error_kind: str | None = None, case_id: int | None = None) -> int:
        async with open_bypass_session() as db:
            record = ExecutionRecord(
                project_id=self.project_id,
                project_stage="DEV",
                trace_uid=str(uuid.uuid4()),
                task_id=self.task_id,
                case_id=case_id if case_id is not None else self.case_id,
                case_version=1,
                source="BATCH",
                status=status,
                attempt_no=attempt_no,
                error_kind=error_kind,
                started_at=now(),
                finished_at=now() if status not in {"QUEUED", "RUNNING", "PENDING"} else None,
            )
            db.add(record)
            await db.commit()
            exec_id = int(record.id)
            self.execution_ids.append(exec_id)
            return exec_id

    async def teardown(self) -> None:
        async with open_bypass_session() as db:
            if self.task_id is not None:
                await db.execute(
                    delete(ExecutionRecord).where(ExecutionRecord.task_id == self.task_id)
                )
                from agent_eval.models.task_retry import CaseRetryRequest

                await db.execute(
                    delete(CaseRetryRequest).where(CaseRetryRequest.task_id == self.task_id)
                )
                await db.execute(delete(BatchTask).where(BatchTask.id == self.task_id))
            if self.case_id is not None:
                await db.execute(delete(TestCase).where(TestCase.id == self.case_id))
            await db.commit()

    def claim(self, execution_id: int, attempt_no: int = 1) -> ClaimedCase:
        assert self.task_id is not None and self.project_id is not None and self.case_id is not None
        return ClaimedCase(
            id=execution_id,
            project_id=self.project_id,
            task_id=self.task_id,
            case_id=self.case_id,
            case_version=1,
            environment_id=None,
            attempt_no=attempt_no,
            source="BATCH",
            project_stage="DEV",
        )

    async def task(self) -> BatchTask:
        async with open_bypass_session() as db:
            task = await db.get(BatchTask, self.task_id)
            assert task is not None
            await db.refresh(task)
            return task

    async def set_task(self, **values: Any) -> None:
        async with open_bypass_session() as db:
            task = await db.get(BatchTask, self.task_id)
            assert task is not None
            for key, value in values.items():
                setattr(task, key, value)
            await db.commit()

    async def active_retry_rows(self) -> list[ExecutionRecord]:
        async with open_bypass_session() as db:
            rows = (
                (
                    await db.execute(
                        select(ExecutionRecord).where(
                            ExecutionRecord.task_id == self.task_id,
                            ExecutionRecord.status.in_(["QUEUED", "RUNNING", "PENDING"]),
                        )
                    )
                )
                .scalars()
                .all()
            )
            return list(rows)


# ---------------------------------------------------------------------- #
# FINAL-17：重试入队与批次收口竞态
# ---------------------------------------------------------------------- #
async def test_enqueue_retry_reopens_task_finalized_by_racing_worker() -> None:
    """收口先于重试判定：入队重试行并把任务收敛回 RUNNING，重试不丢失。"""
    await _require_db()
    fx = _Fixture()
    try:
        await fx.setup()
        exec_id = await fx.add_execution(status="ERROR", error_kind="LLM")
        # 模拟另一 Worker 抢先 finalize：任务已 COMPLETED
        await fx.set_task(status="COMPLETED", control_state="FINISHED", finished_at=now())

        assert await enqueue_retry_if_needed(fx.claim(exec_id)) is True
        rows = await fx.active_retry_rows()
        assert len(rows) == 1 and rows[0].status == "QUEUED" and rows[0].attempt_no == 2
        task = await fx.task()
        assert task.status == "RUNNING" and task.control_state == "RUNNING"
        assert task.finished_at is None

        # 重试行仍活跃：finalize 不得收口，也不派生下一轮
        assert await finalize_task(fx.task_id) is None
        task = await fx.task()
        assert task.status == "RUNNING"
    finally:
        await fx.teardown()


async def test_finalize_does_not_finalize_while_retry_row_pending() -> None:
    """正常顺序：先入队重试行，再 finalize → 任务保持 RUNNING 等待重试完成。"""
    await _require_db()
    fx = _Fixture()
    try:
        await fx.setup()
        exec_id = await fx.add_execution(status="ERROR", error_kind="LLM")
        assert await enqueue_retry_if_needed(fx.claim(exec_id)) is True
        assert await finalize_task(fx.task_id) is None
        task = await fx.task()
        assert task.status == "RUNNING"
        assert len(await fx.active_retry_rows()) == 1
    finally:
        await fx.teardown()


async def test_enqueue_retry_holds_task_row_lock_against_finalize(monkeypatch: pytest.MonkeyPatch) -> None:
    """并发竞态：重试入队持有任务行锁期间，finalize_task 必须等待，之后看到重试行不收口。"""
    await _require_db()
    fx = _Fixture()
    try:
        await fx.setup()
        exec_id = await fx.add_execution(status="ERROR", error_kind="LLM")

        gate = asyncio.Event()
        first_session_hold = {"armed": True}
        original_open = queue_module.open_bypass_session

        class _GatedSession:
            def __init__(self, inner: Any) -> None:
                self._inner = inner

            async def commit(self) -> None:
                if first_session_hold["armed"]:
                    first_session_hold["armed"] = False
                    await gate.wait()
                await self._inner.commit()

            def __getattr__(self, name: str) -> Any:
                return getattr(self._inner, name)

        import contextlib

        @contextlib.asynccontextmanager
        async def _gated_open():
            async with original_open() as inner:
                yield _GatedSession(inner)

        monkeypatch.setattr(queue_module, "open_bypass_session", _gated_open)
        enqueue_task = asyncio.create_task(enqueue_retry_if_needed(fx.claim(exec_id)))
        await asyncio.sleep(0.5)  # 入队协程已持有任务行锁并卡在 commit 前
        assert not enqueue_task.done()

        finalize_task_coro = finalize_task(fx.task_id)
        finalize_task_handle = asyncio.create_task(finalize_task_coro)
        await asyncio.sleep(0.5)
        assert not finalize_task_handle.done(), "finalize_task 必须被行锁阻塞"
        gate.set()
        assert await enqueue_task is True
        assert await asyncio.wait_for(finalize_task_handle, timeout=5) is None
        task = await fx.task()
        assert task.status == "RUNNING"
        assert len(await fx.active_retry_rows()) == 1
    finally:
        await fx.teardown()


async def test_finalize_skips_next_round_when_active_retry_appears_before_spawn(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """收口提交后、派生下一轮前出现活跃重试行：收敛回 RUNNING 且不派生下一轮。"""
    await _require_db()
    fx = _Fixture()
    try:
        await fx.setup(task_kwargs={"repeat_rounds": 3})
        await fx.add_execution(status="PASSED")
        # 模拟竞态窗口内补入的 QUEUED 重试行
        await fx.add_execution(status="QUEUED", attempt_no=2)
        await fx.set_task(status="COMPLETED", control_state="FINISHED", finished_at=now())

        assert await _reopen_if_active_rows(fx.task_id) is True
        task = await fx.task()
        assert task.status == "RUNNING" and task.finished_at is None
        # 无活跃行时不动作（此时任务已 RUNNING）
        for record in await fx.active_retry_rows():
            async with open_bypass_session() as db:
                await db.execute(delete(ExecutionRecord).where(ExecutionRecord.id == record.id))
                await db.commit()
                fx.execution_ids.remove(record.id)
        assert await _reopen_if_active_rows(fx.task_id) is False
    finally:
        await fx.teardown()


async def test_reopen_respects_aborting_control_state() -> None:
    """M-06：控制位为 ABORTING 时不得复活任务，也不得把控制位覆写回 RUNNING。"""
    await _require_db()
    fx = _Fixture()
    try:
        await fx.setup(task_kwargs={"repeat_rounds": 3})
        await fx.add_execution(status="PASSED")
        await fx.add_execution(status="QUEUED", attempt_no=2)
        # DB 仍是 COMPLETED/FINISHED，终止意图只存在于 Redis 控制位。
        await fx.set_task(status="COMPLETED", control_state="FINISHED", finished_at=now())
        await control_store.set_state(fx.task_id, "ABORTING")

        assert await _reopen_if_active_rows(fx.task_id) is False
        task = await fx.task()
        assert task.status == "COMPLETED"
        assert task.control_state == "FINISHED"
        assert await control_store.get_state(fx.task_id) == "ABORTING"
    finally:
        await control_store.clear(fx.task_id)
        await fx.teardown()


async def test_finalize_consults_reopen_guard_before_spawning_next_round(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """finalize 收口后先过 _reopen_if_active_rows 复核；复核拦截时不得调用 _ensure_next_round。"""
    await _require_db()
    fx = _Fixture()
    try:
        await fx.setup(task_kwargs={"repeat_rounds": 3})
        await fx.add_execution(status="PASSED")
        from agent_eval.services.engine import scheduler as scheduler_module

        calls: list[int] = []

        async def _spy(task_id: int, **kwargs: Any) -> None:
            calls.append(task_id)
            return None

        monkeypatch.setattr(scheduler_module.scheduler, "_ensure_next_round", _spy)

        async def _blocked(task_id: int) -> bool:
            return True

        monkeypatch.setattr(queue_module, "_reopen_if_active_rows", _blocked)
        assert await finalize_task(fx.task_id) == "RUNNING"
        assert calls == [], "复核拦截时不得派生下一轮"

        # 复核放行时正常派生
        async def _pass(task_id: int) -> bool:
            return False

        monkeypatch.setattr(queue_module, "_reopen_if_active_rows", _pass)
        await fx.set_task(status="RUNNING", control_state="RUNNING", finished_at=None)
        assert await finalize_task(fx.task_id) == "COMPLETED"
        assert calls == [fx.task_id]
    finally:
        await fx.teardown()


async def test_enqueue_retry_skips_aborted_and_exhausted_limits() -> None:
    await _require_db()
    fx = _Fixture()
    try:
        await fx.setup(task_kwargs={"max_error_retries": 1})
        exec_id = await fx.add_execution(status="ERROR", error_kind="LLM", attempt_no=2)
        # 超过 attempt 上限：不入队
        assert await enqueue_retry_if_needed(fx.claim(exec_id, attempt_no=2)) is False
        assert await fx.active_retry_rows() == []

        exec2 = await fx.add_execution(status="ERROR", error_kind="LLM", attempt_no=1)
        await fx.set_task(status="ABORTED", control_state="ABORTED")
        # 任务已终止：不再追加自动重试
        assert await enqueue_retry_if_needed(fx.claim(exec2)) is False
        assert await fx.active_retry_rows() == []

        # 不可重试错误类型（BUSINESS）不入队
        await fx.set_task(status="RUNNING", control_state="RUNNING")
        exec3 = await fx.add_execution(status="ERROR", error_kind="BUSINESS")
        assert await enqueue_retry_if_needed(fx.claim(exec3)) is False
    finally:
        await fx.teardown()


# ---------------------------------------------------------------------- #
# FINAL-18：行锁内不做 Redis IO
# ---------------------------------------------------------------------- #
class _EventLog:
    def __init__(self) -> None:
        self.events: list[str] = []


async def _instrument(monkeypatch: pytest.MonkeyPatch, log: _EventLog) -> None:
    """记录 DB 事件（FOR UPDATE / COMMIT）与 Redis 事件的相对顺序。"""
    import contextlib

    original_open = queue_module.open_bypass_session

    class _SessionSpy:
        def __init__(self, inner: Any) -> None:
            self._inner = inner

        def _note(self, stmt: Any) -> None:
            if getattr(stmt, "_for_update_arg", None) is not None:
                log.events.append("FOR_UPDATE")

        async def execute(self, stmt: Any) -> Any:
            self._note(stmt)
            return await self._inner.execute(stmt)

        async def scalar(self, stmt: Any) -> Any:
            self._note(stmt)
            return await self._inner.scalar(stmt)

        async def commit(self) -> None:
            log.events.append("COMMIT")
            await self._inner.commit()

        def __getattr__(self, name: str) -> Any:
            return getattr(self._inner, name)

    @contextlib.asynccontextmanager
    async def _open():
        async with original_open() as inner:
            yield _SessionSpy(inner)

    monkeypatch.setattr(queue_module, "open_bypass_session", _open)

    original_get_state = control_store.get_state
    original_get_states = control_store.get_states
    original_acquire = control_store.acquire_concurrency_slot

    async def _get_state(task_id: int) -> Any:
        log.events.append("REDIS:get_state")
        return await original_get_state(task_id)

    async def _get_states(task_ids: Any) -> Any:
        log.events.append("REDIS:get_state")
        return await original_get_states(task_ids)

    async def _acquire(*args: Any, **kwargs: Any) -> Any:
        log.events.append("REDIS:acquire_slot")
        return await original_acquire(*args, **kwargs)

    monkeypatch.setattr(control_store, "get_state", _get_state)
    monkeypatch.setattr(control_store, "get_states", _get_states)
    monkeypatch.setattr(control_store, "acquire_concurrency_slot", _acquire)


async def test_claim_batch_does_no_redis_io_inside_row_lock(monkeypatch: pytest.MonkeyPatch) -> None:
    await _require_db()
    fx = _Fixture()
    try:
        await fx.setup()
        await fx.add_execution(status="QUEUED")
        log = _EventLog()
        await _instrument(monkeypatch, log)

        claims = await queue_module.claim_batch("r2-lock-worker", stage_filter="DEV", limit=1, task_ids=[fx.task_id])
        assert len(claims) == 1
        # 控制位预检在行锁之前；槽位申请在行锁事务提交之后
        assert log.events.index("REDIS:get_state") < log.events.index("FOR_UPDATE")
        assert log.events.index("FOR_UPDATE") < log.events.index("COMMIT") < log.events.index("REDIS:acquire_slot")
        assert "REDIS:get_state" not in log.events[log.events.index("FOR_UPDATE") : log.events.index("COMMIT") + 1]
        for claim in claims:
            await queue_module.release_slots(claim, "r2-lock-worker")
    finally:
        await fx.teardown()


async def test_claim_batch_releases_unclaimed_rows_back_to_queued(monkeypatch: pytest.MonkeyPatch) -> None:
    """槽位不足的行在锁外回滚为 QUEUED（带围栏），其他行正常抢占。"""
    await _require_db()
    fx = _Fixture()
    holder = "r2-other-worker:1"
    original_limit: int | None = None
    try:
        await fx.setup(task_kwargs={"concurrency": 1})
        exec_a = await fx.add_execution(status="QUEUED")
        exec_b = await fx.add_execution(status="QUEUED")
        # 项目槽位被其他 Worker 占满（max_concurrency=1）
        async with open_bypass_session() as db:
            project = await db.get(Project, fx.project_id)
            original_limit = int(project.max_concurrency)
            project.max_concurrency = 1
            await db.commit()
        # 让本项目槽位集合里一定有「其他 Worker」的成员；claim 以 max_concurrency=1 申请必失败
        assert await control_store.acquire_concurrency_slot("project", fx.project_id, 50, 60, holder)
        claims = await queue_module.claim_batch("r2-release-worker", stage_filter="DEV", limit=1)
        assert claims == []
        async with open_bypass_session() as db:
            statuses = {
                int(row.id): str(row.status)
                for row in (
                    await db.execute(
                        select(ExecutionRecord).where(ExecutionRecord.id.in_([exec_a, exec_b]))
                    )
                ).scalars().all()
            }
            assert statuses == {exec_a: "QUEUED", exec_b: "QUEUED"}
            assert not any(
                item.startswith("r2-release-worker:")
                for item in control_store._local_slots.get(
                    control_store._slot_key("project", fx.project_id), {}
                )
            )
    finally:
        await control_store.release_concurrency_slot("project", fx.project_id, holder)
        if original_limit is not None:
            async with open_bypass_session() as db:
                project = await db.get(Project, fx.project_id)
                project.max_concurrency = original_limit
                await db.commit()
        await fx.teardown()


async def test_claim_batch_does_not_soft_claim_beyond_task_concurrency() -> None:
    """任务并发已满时不得把多余 QUEUED 行先标记 RUNNING 再回滚。"""
    await _require_db()
    fx = _Fixture()
    try:
        await fx.setup(task_kwargs={"concurrency": 5})
        for _ in range(5):
            await fx.add_execution(status="RUNNING")
        queued = [await fx.add_execution(status="QUEUED") for _ in range(5)]
        old_started = now() - timedelta(minutes=5)
        async with open_bypass_session() as db:
            await db.execute(
                update(ExecutionRecord)
                .where(ExecutionRecord.id.in_(queued))
                .values(started_at=old_started)
            )
            await db.commit()

        claims = await queue_module.claim_batch(
            "r2-task-cap-worker",
            stage_filter="DEV",
            limit=10,
            task_ids=[fx.task_id],
        )
        assert claims == []
        async with open_bypass_session() as db:
            rows = (
                (
                    await db.execute(
                        select(ExecutionRecord).where(ExecutionRecord.id.in_(queued))
                    )
                )
                .scalars()
                .all()
            )
        assert {str(row.status) for row in rows} == {"QUEUED"}
        assert all(row.started_at == old_started for row in rows)
        assert all(row.claimed_by_worker_id is None for row in rows)
    finally:
        await fx.teardown()


async def test_finalize_and_promote_read_control_state_before_lock(monkeypatch: pytest.MonkeyPatch) -> None:
    await _require_db()
    fx = _Fixture()
    retry_request_id: int | None = None
    try:
        await fx.setup()
        await fx.add_execution(status="PASSED")
        log = _EventLog()
        await _instrument(monkeypatch, log)
        await finalize_task(fx.task_id)
        # R4-A05：finalize_task 必须在任务行锁临界区内读取控制面状态，
        # 与 request_task_start 的锁内状态切换原子互斥，不再使用锁外预读旧值。
        assert log.events.index("FOR_UPDATE") < log.events.index("REDIS:get_state")
        finalize_locked = log.events[
            log.events.index("FOR_UPDATE") : log.events.index("COMMIT") + 1
        ]
        assert "REDIS:get_state" in finalize_locked

        # promote_retry_requests 继续先在锁外预检控制位（R2 FINAL-18 性能口径）
        from agent_eval.models.task_retry import CaseRetryRequest

        await fx.set_task(status="RUNNING", control_state="RUNNING", finished_at=None)
        async with open_bypass_session() as db:
            request = CaseRetryRequest(
                project_id=fx.project_id, task_id=fx.task_id, case_id=fx.case_id, status="QUEUED"
            )
            db.add(request)
            await db.commit()
            retry_request_id = int(request.id)
        log.events.clear()
        await queue_module.promote_retry_requests(stage_filter="DEV", task_ids=[fx.task_id])
        assert "REDIS:get_state" in log.events, log.events
        assert "FOR_UPDATE" in log.events, log.events
        assert log.events.index("REDIS:get_state") < log.events.index("FOR_UPDATE")
        locked_slice = log.events[log.events.index("FOR_UPDATE") : log.events.index("COMMIT") + 1]
        assert "REDIS:get_state" not in locked_slice
    finally:
        if retry_request_id is not None:
            async with open_bypass_session() as db:
                from agent_eval.models.task_retry import CaseRetryRequest

                await db.execute(delete(CaseRetryRequest).where(CaseRetryRequest.id == retry_request_id))
                await db.commit()
        await fx.teardown()


async def test_finalize_skips_task_with_no_active_rows_and_completes(monkeypatch: pytest.MonkeyPatch) -> None:
    """无活跃行且全部用例终态：正常收口 COMPLETED 并派生下一轮（不被 FINAL-17 守卫误伤）。"""
    await _require_db()
    fx = _Fixture()
    try:
        await fx.setup(task_kwargs={"repeat_rounds": 1})
        await fx.add_execution(status="PASSED")
        assert await finalize_task(fx.task_id) == "COMPLETED"
    finally:
        await fx.teardown()


# ---------------------------------------------------------------------- #
# FINAL-19：LATERAL 抢占候选
# ---------------------------------------------------------------------- #
def test_claim_candidates_stmt_uses_lateral_and_env_partition() -> None:
    from sqlalchemy.dialects import postgresql

    stmt = _claim_candidates_stmt([], [1, 2], per_project_cap=3, scan_limit=8)
    sql = str(stmt.compile(dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}))
    upper = sql.upper()
    assert "LATERAL" in upper
    assert "JOIN" in upper
    # ARCH-008：按 (project_id, environment_id) 分区，跨环境轮询防队头阻塞。
    assert "PARTITION BY" in upper
    assert "ENVIRONMENT_ID" in upper


def test_retry_limit_for_matches_policy() -> None:
    from types import SimpleNamespace

    task = SimpleNamespace(
        retry_on_error=True,
        max_error_retries=2,
        retry_on_env_error=True,
        max_env_retries=3,
    )
    assert queue_module._retry_limit_for(task, "LLM") == 2
    assert queue_module._retry_limit_for(task, "ENV") == 3
    assert queue_module._retry_limit_for(task, "BUSINESS") == 0
    strict = SimpleNamespace(retry_on_error=False, max_error_retries=5, retry_on_env_error=False, max_env_retries=0)
    assert queue_module._retry_limit_for(strict, "LLM") == 0
    assert queue_module._retry_limit_for(strict, "ENV") == 0


async def test_claim_candidates_round_robin_across_projects() -> None:
    await _require_db()
    fx_a = _Fixture()
    fx_b = _Fixture()
    try:
        await fx_a.setup()
        await fx_b.setup(project_code="ask-cause-qa")
        for _ in range(3):
            await fx_a.add_execution(status="QUEUED")
        await fx_b.add_execution(status="QUEUED")
        async with open_bypass_session() as db:
            candidates = await queue_module._claim_candidates(
                db,
                [
                    ExecutionRecord.status == "QUEUED",
                    ExecutionRecord.project_id.in_([fx_a.project_id, fx_b.project_id]),
                ],
                [fx_a.project_id, fx_b.project_id],
                per_project_cap=2,
                scan_limit=8,
            )
        # 每个项目最多 2 条，跨项目按 rn 轮询：rn=1 的两条先于 rn=2
        per_project = {fx_a.project_id: 0, fx_b.project_id: 0}
        for _, pid, _, _ in candidates:
            per_project[pid] += 1
        assert per_project == {fx_a.project_id: 2, fx_b.project_id: 1}
        assert len(candidates) == 3
    finally:
        await fx_a.teardown()
        await fx_b.teardown()


async def test_claim_queue_project_index_exists_and_migration_is_concurrent() -> None:
    await _require_db()
    async with open_bypass_session() as db:
        indexdef = await db.scalar(
            text("SELECT indexdef FROM pg_indexes WHERE indexname = 'ix_exec_claim_queue_project'")
        )
    assert indexdef is not None and "project_id" in str(indexdef)
    from pathlib import Path

    migration = (
        Path(__file__).resolve().parents[1]
        / "migrations" / "versions" / "c3f7a9e1d5b2_add_claim_queue_project_index.py"
    ).read_text(encoding="utf-8")
    assert "postgresql_concurrently=True" in migration
    assert "autocommit_block()" in migration
    assert 'down_revision: str | None = "b7d2e9f4a1c8"' in migration


# ---------------------------------------------------------------------- #
# FINAL-11：Redis 启动期不可达自动重连
# ---------------------------------------------------------------------- #
class _FlakyRedis:
    """前 N 次 ping 失败，之后成功；记录 close 次数。"""

    def __init__(self, failures: int) -> None:
        self.failures = failures
        self.attempts = 0
        self.closed = 0
        self.mode = "down"

    async def ping(self) -> None:
        self.attempts += 1
        if self.attempts <= self.failures:
            raise ConnectionError("redis down")
        self.mode = "up"

    async def aclose(self) -> None:
        self.closed += 1


def test_reconnect_backoff_is_exponentially_capped() -> None:
    store = ControlStore()
    delay = store.RECONNECT_INITIAL_SECONDS
    seen = [delay]
    for _ in range(5):
        delay = store._next_backoff(delay)
        seen.append(delay)
    assert seen == [2.0, 4.0, 8.0, 16.0, 30.0, 30.0]
    assert store.redis_mode == "fallback"


async def test_connect_failure_schedules_reconnect_and_recovers(monkeypatch: pytest.MonkeyPatch) -> None:
    store = ControlStore()
    store.RECONNECT_INITIAL_SECONDS = 0.01
    store.RECONNECT_MAX_SECONDS = 0.02
    flaky = _FlakyRedis(failures=2)

    def _new_client() -> Any:
        return flaky

    monkeypatch.setattr(store, "_new_client", _new_client)
    await store.connect()
    assert store.using_redis is False
    assert store.redis_mode == "fallback"
    assert store._reconnect_task is not None and not store._reconnect_task.done()

    await asyncio.sleep(0.3)
    assert store.using_redis is True
    assert store.redis_mode == "redis"
    assert store._reconnect_task is None
    assert flaky.closed >= 2  # 失败的客户端被关闭
    await store.close()


async def test_close_cancels_pending_reconnect(monkeypatch: pytest.MonkeyPatch) -> None:
    store = ControlStore()
    store.RECONNECT_INITIAL_SECONDS = 5.0
    monkeypatch.setattr(store, "_new_client", lambda: _FlakyRedis(failures=10))
    await store.connect()
    task = store._reconnect_task
    assert task is not None
    await store.close()
    assert store._reconnect_task is None
    await asyncio.sleep(0)
    assert task.cancelled() or task.done()


async def test_explicit_connect_success_cancels_pending_reconnect(monkeypatch: pytest.MonkeyPatch) -> None:
    store = ControlStore()
    store.RECONNECT_INITIAL_SECONDS = 5.0
    monkeypatch.setattr(store, "_new_client", lambda: _FlakyRedis(failures=10))
    await store.connect()
    assert store._reconnect_task is not None
    monkeypatch.setattr(store, "_new_client", lambda: _FlakyRedis(failures=0))
    await store.connect()
    assert store.using_redis is True
    assert store._reconnect_task is None
    await store.close()


async def test_health_reports_redis_mode() -> None:
    from agent_eval.main import health

    body = await health()
    assert body["redis_mode"] in {"redis", "fallback"}
    assert body["status"] in {"ok", "degraded"}


async def test_alembic_single_head_includes_new_migration() -> None:
    from alembic.script import ScriptDirectory

    from agent_eval.db.migrations import alembic_config

    script = ScriptDirectory.from_config(alembic_config())
    heads = script.get_heads()
    # ARCH-001: single linear head extended by e5f7a9c3b1d2 (three-layer RBAC migration)
    # ARCH-006: f6c2a8d4e1b9 (telemetry provider migration)
    # ARCH-007: g1a2b3c4d5e6 (notification subscriptions / inbox / outbox)
    # ARCH-008: h3c4d5e6f7a8 (environment / telemetry provider concurrency)
    # ARCH-009: i4d5e6f7a8b9 (unified approval_request)
    # INFO-01: j5e6f7a8b9c0 (preset role permission backfill)
    # ARCH-010 v2: l7f8a9b0c1d2 (case asset workbench v2)
    # ARCH-010 v2: m8g9h0i1j2k3 (RLS policy repair for stale revisions)
    # R-02 / MCP: n9h0i1j2k3l4 → o1j2k3l4m5n6（用例回收站 / 令牌明文再次查看）
    assert len(heads) == 1
    assert script.get_revision("m8g9h0i1j2k3").down_revision == "l7f8a9b0c1d2"
    assert script.get_revision("l7f8a9b0c1d2").down_revision == "j5e6f7a8b9c0"
    assert script.get_revision("g1a2b3c4d5e6").down_revision == "f6c2a8d4e1b9"
    assert script.get_revision("f6c2a8d4e1b9").down_revision == "e5f7a9c3b1d2"
    assert script.get_revision("e5f7a9c3b1d2").down_revision == "c3f7a9e1d5b2"
    assert script.get_revision("c3f7a9e1d5b2").down_revision == "b7d2e9f4a1c8"
