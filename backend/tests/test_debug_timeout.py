"""P2-06：单用例调试硬超时 + task_id 为空的孤儿执行收口。"""

from __future__ import annotations

import asyncio
import time
import uuid
from datetime import timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy import delete, select

from agent_eval.api.v1 import cases as cases_api
from agent_eval.api.v1.cases import debug_case
from agent_eval.core.config import settings
from agent_eval.db.base import now
from agent_eval.db.session import SessionLocal, open_bypass_session
from agent_eval.models.enums import ExecutionStatus
from agent_eval.models.execution import ExecutionRecord
from agent_eval.models.test_case import TestCase
from agent_eval.schemas.case import CaseDebugRequest
from agent_eval.services.engine.scheduler import scheduler

pytestmark = pytest.mark.asyncio


async def _db_ready() -> bool:
    try:
        async with SessionLocal() as db:
            await db.execute(select(1))
        return True
    except Exception:
        return False


async def _demo_case() -> tuple[TestCase, int] | None:
    async with SessionLocal() as db:
        case = (
            await db.execute(select(TestCase).where(TestCase.code == "DEMO-SINGLE-001").limit(1))
        ).scalar_one_or_none()
        if case is None:
            return None
        from agent_eval.models.workspace import Project

        project_id = int(case.project_id or 0) or int(
            (await db.execute(select(Project.id).where(Project.code == settings.default_project_code))).scalar_one()
        )
        return case, project_id


class _Request:
    def __init__(self) -> None:
        self.polled = 0

    async def is_disconnected(self) -> bool:
        self.polled += 1
        return False


async def test_debug_case_hard_timeout_marks_error(monkeypatch: pytest.MonkeyPatch) -> None:
    if not await _db_ready():
        pytest.skip("PostgreSQL 不可用")
    loaded = await _demo_case()
    if loaded is None:
        pytest.skip("演示用例未初始化")
    case, project_id = loaded

    async def slow_execute(
        self: Any,
        *,
        on_started: Any = None,
        timeout_event: asyncio.Event | None = None,
        **kwargs: Any,
    ) -> int:
        created: list[int] = []
        async with open_bypass_session() as db:
            record = ExecutionRecord(
                project_id=project_id,
                trace_uid=str(uuid.uuid4()),
                task_id=None,
                case_id=case.id,
                case_version=1,
                source="DEBUG",
                status="RUNNING",
                started_at=now(),
            )
            db.add(record)
            await db.commit()
            created.append(int(record.id))
        row = created[-1]
        if on_started is not None:
            await on_started(int(row))
        try:
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            # R3-P3-04：断言不能写在取消分支里（会被 gather(return_exceptions=True)
            # 吞掉），改为写外部标志，debug_case 返回后再断言。
            observed = timeout_event is not None and timeout_event.is_set()
            timeout_checks.append(observed)
            # R3-P2-01：真实执行器看到 timeout_event 已置位会跳过 _mark_aborted，
            # 记录保持 RUNNING 由收口统一落 ERROR(HARD_TIMEOUT)；仅当路由漏传 /
            # 未置位时才模拟旧执行器先写 ABORTED。
            if not observed:
                async with open_bypass_session() as aborted_db:
                    record = await aborted_db.get(ExecutionRecord, int(row))
                    if record is not None:
                        record.status = ExecutionStatus.ABORTED.value
                        record.pass_flag = None
                        record.error_kind = None
                        record.error_message = "任务被终止"
                        record.finished_at = now()
                        await aborted_db.commit()
            raise
        return int(row)

    monkeypatch.setattr(cases_api.CaseExecutor, "execute", slow_execute)
    monkeypatch.setattr(settings, "case_hard_timeout_seconds", 1)
    timeout_checks: list[bool] = []
    async with SessionLocal() as db:
        request = _Request()
        started = time.monotonic()
        detail = await debug_case(
            case.id,
            CaseDebugRequest(),
            request,  # type: ignore[arg-type]
            db=db,
            user=SimpleNamespace(  # type: ignore[arg-type]
                id=1,
                username="pytest",
                permissions=frozenset({"case:debug"}),
                is_admin=True,
                is_pat=False,
                roles=["SYSTEM_ADMIN"],
            ),
        )
        elapsed = time.monotonic() - started
        assert elapsed < 10
        assert timeout_checks == [True]
        assert detail.status == ExecutionStatus.ERROR.value
        assert detail.error_kind == "HARD_TIMEOUT"
        assert detail.finished_at is not None
        assert "硬超时" in (detail.error_message or "")
    try:
        async with open_bypass_session() as db:
            await db.execute(
                delete(ExecutionRecord).where(
                    ExecutionRecord.case_id == case.id, ExecutionRecord.task_id.is_(None)
                )
            )
            await db.commit()
    finally:
        await scheduler.shutdown()


async def test_debug_client_disconnect_cancels_execution(monkeypatch: pytest.MonkeyPatch) -> None:
    """客户端断开后执行协程被取消，并落 ERROR(HARD_TIMEOUT)。"""
    if not await _db_ready():
        pytest.skip("PostgreSQL 不可用")
    loaded = await _demo_case()
    if loaded is None:
        pytest.skip("演示用例未初始化")
    case, project_id = loaded
    created: list[int] = []
    cancelled = asyncio.Event()
    timeout_checks: list[bool] = []

    async def slow_execute(
        self: Any,
        *,
        on_started: Any = None,
        timeout_event: asyncio.Event | None = None,
        **kwargs: Any,
    ) -> int:
        async with open_bypass_session() as db:
            record = ExecutionRecord(
                project_id=project_id,
                trace_uid=str(uuid.uuid4()),
                task_id=None,
                case_id=case.id,
                case_version=1,
                source="DEBUG",
                status="RUNNING",
                started_at=now(),
            )
            db.add(record)
            await db.commit()
            created.append(int(record.id))
        if on_started is not None:
            await on_started(created[-1])
        try:
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            observed = timeout_event is not None and timeout_event.is_set()
            timeout_checks.append(observed)
            # 断连取消同样必须先置位 timeout_event；只有漏传时才模拟旧执行器
            # 先写 ABORTED，正常路径由收口统一落 ERROR(HARD_TIMEOUT)。
            if not observed:
                async with open_bypass_session() as aborted_db:
                    record = await aborted_db.get(ExecutionRecord, created[-1])
                    if record is not None:
                        record.status = ExecutionStatus.ABORTED.value
                        record.pass_flag = None
                        record.error_kind = None
                        record.error_message = "任务被终止"
                        record.finished_at = now()
                        await aborted_db.commit()
            cancelled.set()
            raise
        return created[-1]

    monkeypatch.setattr(cases_api.CaseExecutor, "execute", slow_execute)
    monkeypatch.setattr(settings, "case_hard_timeout_seconds", 60)

    class _Disconnecting(_Request):
        async def is_disconnected(self) -> bool:
            await asyncio.sleep(0.2)
            return True

    try:
        async with SessionLocal() as db:
            detail = await debug_case(
                case.id,
                CaseDebugRequest(),
                _Disconnecting(),  # type: ignore[arg-type]
                db=db,
                user=SimpleNamespace(  # type: ignore[arg-type]
                    id=1,
                    username="pytest",
                    permissions=frozenset(),
                    is_admin=True,
                    is_pat=False,
                    roles=["SYSTEM_ADMIN"],
                ),
            )
        assert cancelled.is_set()
        assert timeout_checks == [True]
        assert detail.status == ExecutionStatus.ERROR.value
        assert detail.error_kind == "HARD_TIMEOUT"
        assert "断开" in (detail.error_message or "")
    finally:
        async with open_bypass_session() as db:
            await db.execute(
                delete(ExecutionRecord).where(
                    ExecutionRecord.case_id == case.id, ExecutionRecord.task_id.is_(None)
                )
            )
            await db.commit()
        await scheduler.shutdown()


async def test_close_orphaned_executions_covers_taskless_records() -> None:
    """task_id 为空且超过 1 小时仍 RUNNING 的调试记录会被收口为 ERROR(HARD_TIMEOUT)。"""
    if not await _db_ready():
        pytest.skip("PostgreSQL 不可用")
    loaded = await _demo_case()
    if loaded is None:
        pytest.skip("演示用例未初始化")
    case, project_id = loaded
    async with open_bypass_session() as db:
        stale = ExecutionRecord(
            project_id=project_id,
            trace_uid=str(uuid.uuid4()),
            task_id=None,
            case_id=case.id,
            case_version=1,
            source="DEBUG",
            status="RUNNING",
            started_at=now() - timedelta(hours=2),
        )
        fresh = ExecutionRecord(
            project_id=project_id,
            trace_uid=str(uuid.uuid4()),
            task_id=None,
            case_id=case.id,
            case_version=1,
            source="DEBUG",
            status="RUNNING",
            started_at=now() - timedelta(minutes=5),
        )
        db.add_all([stale, fresh])
        await db.commit()
        stale_id, fresh_id = int(stale.id), int(fresh.id)
    try:
        closed = await scheduler.close_orphaned_executions()
        assert stale_id in closed
        assert fresh_id not in closed
        async with open_bypass_session() as db:
            stale_row = await db.get(ExecutionRecord, stale_id)
            fresh_row = await db.get(ExecutionRecord, fresh_id)
            assert stale_row is not None and stale_row.status == ExecutionStatus.ERROR.value
            assert stale_row.error_kind == "HARD_TIMEOUT"
            assert fresh_row is not None and fresh_row.status == ExecutionStatus.RUNNING.value
    finally:
        async with open_bypass_session() as db:
            await db.execute(delete(ExecutionRecord).where(ExecutionRecord.id.in_([stale_id, fresh_id])))
            await db.commit()
