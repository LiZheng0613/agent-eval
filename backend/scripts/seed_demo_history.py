"""写入演示用批量任务与真实执行历史（多项目 / 多环境 / ARCH-006 四态回填）。

用法（在 backend 目录下，需先启动 Mock 8001/8002/8003）：
    python scripts/seed_demo_history.py

脚本幂等：先删除全部 ``DEMO-TASK-*`` 及其执行记录与冷盘 Trace，再在
``ask-bill-dev`` / ``ask-bill-qa`` / ``ask-plan-dev`` / ``ask-plan-qa`` /
``ask-cause-dev`` / ``ask-cause-qa`` 各自的项目上下文里真实调用
``CaseExecutor`` 生成执行、轮次、裁判、事实判分与 Telemetry 补丁。

脚本本身不构造任何判分字段、不改写判分结果；只回填任务/执行时间用于趋势，
并按人工复核结果补充 ``manual_*`` 定责标记与 QA_TO_DEV 的真实失败 trace。
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import sys
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

# SSRF 白名单必须在导入 settings 之前注入（Mock 均在本机回环地址）。
os.environ.setdefault("SSRF_ALLOWLIST_CIDRS", "127.0.0.0/8,::1/128")
os.environ.setdefault("SSRF_ALLOWLIST_HOSTS", "localhost")

import httpx
from sqlalchemy import delete, select, text

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from agent_eval.core.config import settings
from agent_eval.core.context import project_context
from agent_eval.db import seed_demo_cases as cases_ext
from agent_eval.db.session import SessionLocal, open_bypass_session
from agent_eval.models.enums import ExecutionSource
from agent_eval.models.environment import Environment
from agent_eval.models.execution import ExecutionRecord, JudgeResult, TurnTrace
from agent_eval.models.gold_query import FactResult
from agent_eval.models.task import BatchTask
from agent_eval.models.task_retry import CaseRetryRequest
from agent_eval.models.test_case import TestCase, TestCaseRevision
from agent_eval.services.case_workbench.exec_stats import (
    refresh_case_execution_stat_scopes,
)
from agent_eval.services.engine.executor import CaseExecutor
from agent_eval.services.engine.metrics import apply_metrics_to_task, compute_task_metrics
from agent_eval.services.llm.client import reset_circuit_breakers
from agent_eval.services.telemetry.scheduler import run_telemetry_backfill

TASK_PREFIX = "DEMO-TASK-"
SLOW_CASE_CODE = "DEMO-SINGLE-SLOW-ABORT"
RETRY_CASE_CODE = "DEMO-SINGLE-ERROR-LLM"
BUSINESS_CASE_CODE = "DEMO-SINGLE-ERROR-BUSINESS"
SANDBOX_CASE_CODES = {"ask-bill-dev": "DEMO-DRAFT-001", "ask-plan-dev": "PLAN-DRAFT-001", "ask-cause-dev": "CAUSE-DRAFT-001"}


# ---------------------------------------------------------------------- #
# 基础设施
# ---------------------------------------------------------------------- #
async def _mock_health() -> None:
    llm_root = settings.mock_llm_base_url.rstrip("/")
    llm_root = llm_root.removesuffix("/v1")
    checks = (
        f"{llm_root}/health",
        f"{settings.mock_target_base_url.rstrip('/')}/health",
        f"{settings.mock_capability_base_url.rstrip('/')}/health",
    )
    async with httpx.AsyncClient(timeout=3.0) as client:
        for url in checks:
            try:
                response = await client.get(url)
                response.raise_for_status()
            except Exception as exc:  # pragma: no cover - 环境依赖
                raise SystemExit(
                    f"Mock 服务不可用: {url} ({type(exc).__name__}: {exc})，请先启动 8001/8002/8003"
                ) from exc


async def _project_meta(code: str) -> dict[str, Any]:
    async with open_bypass_session() as db:
        from agent_eval.models.workspace import Project

        project = (
            await db.execute(select(Project).where(Project.code == code))
        ).scalar_one_or_none()
        if project is None:
            raise SystemExit(f"项目不存在: {code}，请先执行 init_db --demo --reset")
        return {
            "id": int(project.id),
            "code": project.code,
            "stage": project.stage,
            "domain_id": int(project.domain_id),
        }


async def _env_id(code: str) -> int:
    async with SessionLocal() as db:
        env = (
            await db.execute(select(Environment).where(Environment.code == code))
        ).scalar_one_or_none()
    if env is None:
        raise SystemExit(f"未找到环境 {code}")
    return int(env.id)


async def _case_rows(db: Any, *conditions: Any) -> list[tuple[int, int, dict[str, Any], str]]:
    cases = (
        (
            await db.execute(
                select(TestCase)
                .where(TestCase.status == "ACTIVE", *conditions)
                .order_by(TestCase.id)
            )
        )
        .scalars()
        .all()
    )
    rows: list[tuple[int, int, dict[str, Any], str]] = []
    for case in cases:
        revision = (
            await db.execute(
                select(TestCaseRevision).where(
                    TestCaseRevision.case_id == case.id,
                    TestCaseRevision.version == case.current_version,
                )
            )
        ).scalar_one_or_none()
        if revision is None:
            continue
        rows.append((int(case.id), int(revision.version), revision.snapshot, case.code))
    return rows


async def _case_row_by_code(
    db: Any, code: str, *, active_only: bool = True
) -> tuple[int, int, dict[str, Any], str] | None:
    conditions: list[Any] = [TestCase.code == code]
    if active_only:
        conditions.append(TestCase.status == "ACTIVE")
    case = (await db.execute(select(TestCase).where(*conditions))).scalar_one_or_none()
    if case is None:
        return None
    revision = (
        await db.execute(
            select(TestCaseRevision).where(
                TestCaseRevision.case_id == case.id,
                TestCaseRevision.version == case.current_version,
            )
        )
    ).scalar_one_or_none()
    if revision is None:
        return None
    return (int(case.id), int(revision.version), revision.snapshot, case.code)


async def _purge_demo_tasks() -> None:
    async with open_bypass_session() as db:
        tasks = (
            (await db.execute(select(BatchTask).where(BatchTask.code.like(f"{TASK_PREFIX}%"))))
            .scalars()
            .all()
        )
        plan_ids = [int(task.id) for task in tasks]
        cloned: list[BatchTask] = []
        if plan_ids:
            cloned = list(
                (
                    await db.execute(
                        select(BatchTask).where(BatchTask.schedule_source_id.in_(plan_ids))
                    )
                )
                .scalars()
                .all()
            )
        task_ids = sorted({int(task.id) for task in tasks} | {int(task.id) for task in cloned})
        execution_ids: list[int] = []
        trace_refs: list[str] = []
        if task_ids:
            executions = (
                (
                    await db.execute(
                        select(ExecutionRecord).where(ExecutionRecord.task_id.in_(task_ids))
                    )
                )
                .scalars()
                .all()
            )
            execution_ids.extend(int(row.id) for row in executions)
            trace_refs.extend(str(row.trace_blob_ref) for row in executions if row.trace_blob_ref)
        demo_case_ids = select(TestCase.id).where(
            TestCase.code.like("DEMO-%")
            | TestCase.code.like("PLAN-%")
            | TestCase.code.like("CAUSE-%")
            | TestCase.code.like("QA-GOLDEN-%")
        )
        sandbox_ids = (
            (
                await db.execute(
                    select(ExecutionRecord.id, ExecutionRecord.trace_blob_ref).where(
                        ExecutionRecord.source == ExecutionSource.SANDBOX,
                        ExecutionRecord.case_id.in_(demo_case_ids),
                    )
                )
            )
            .all()
        )
        execution_ids.extend(int(row[0]) for row in sandbox_ids)
        trace_refs.extend(str(row[1]) for row in sandbox_ids if row[1])
        if execution_ids:
            await db.execute(delete(FactResult).where(FactResult.execution_id.in_(execution_ids)))
            await db.execute(delete(JudgeResult).where(JudgeResult.execution_id.in_(execution_ids)))
            await db.execute(delete(TurnTrace).where(TurnTrace.execution_id.in_(execution_ids)))
            await db.execute(delete(ExecutionRecord).where(ExecutionRecord.id.in_(execution_ids)))
        if task_ids:
            await db.execute(delete(BatchTask).where(BatchTask.id.in_(task_ids)))
        await db.commit()
    root = Path(settings.trace_storage_dir).expanduser()
    for ref in trace_refs:
        path = Path(ref)
        if not path.is_absolute():
            path = root / ref
        with contextlib.suppress(OSError):
            path.unlink()


async def _shift_history(task_id: int, shift: timedelta) -> None:
    if not shift:
        return
    async with SessionLocal() as db:
        records = (
            (await db.execute(select(ExecutionRecord).where(ExecutionRecord.task_id == task_id)))
            .scalars()
            .all()
        )
        for record in records:
            record.started_at = record.started_at - shift
            if record.finished_at is not None:
                record.finished_at = record.finished_at - shift
        execution_ids = [record.id for record in records]
        if execution_ids:
            for model, field in ((TurnTrace, "created_at"), (JudgeResult, "created_at")):
                rows = (
                    (
                        await db.execute(
                            select(model).where(model.execution_id.in_(execution_ids))
                        )
                    )
                    .scalars()
                    .all()
                )
                for row in rows:
                    setattr(row, field, getattr(row, field) - shift)
        await db.commit()


# ---------------------------------------------------------------------- #
# 任务执行
# ---------------------------------------------------------------------- #
async def _run_task(
    *,
    code: str,
    name: str,
    description: str,
    environment_id: int,
    cases: list[tuple[int, int, dict[str, Any], str]],
    started_ago: timedelta,
    concurrency: int = 4,
    qps_limit: float = 20.0,
    enable_self_check: bool = False,
) -> int:
    async with SessionLocal() as db:
        task = BatchTask(
            code=code,
            name=name,
            description=description,
            status="PENDING",
            control_state="RUNNING",
            environment_id=environment_id,
            case_ids=[item[0] for item in cases],
            total_cases=len(cases),
            concurrency=concurrency,
            qps_limit=qps_limit,
            enable_self_check=enable_self_check,
            retry_on_error=False,
            max_error_retries=0,
            retry_on_env_error=False,
            max_env_retries=0,
            schedule_type="IMMEDIATE",
            created_by="system",
            started_at=datetime.now(),
        )
        db.add(task)
        await db.commit()
        await db.refresh(task)
        task_id = int(task.id)
        actual_started = task.started_at

    for index, (case_id, version, snapshot, case_code) in enumerate(cases, start=1):
        await CaseExecutor().execute(
            case_id=case_id,
            case_version=version,
            snapshot=snapshot,
            task_id=task_id,
            source=ExecutionSource.BATCH,
            environment_id=environment_id,
            attempt_no=1,
            enable_self_check=enable_self_check,
        )
        print(f"[{code}] {index}/{len(cases)} {case_code}", flush=True)

    async with SessionLocal() as db:
        task = await db.get(BatchTask, task_id)
        assert task is not None
        actual_finished = datetime.now()
        task.status = "COMPLETED"
        task.control_state = "FINISHED"
        task.finished_at = actual_finished
        metrics = await compute_task_metrics(db, task)
        apply_metrics_to_task(task, metrics)
        duration = actual_finished - (actual_started or actual_finished)
        backdated_start = actual_finished - started_ago
        task.started_at = backdated_start
        task.finished_at = backdated_start + duration
        task.last_run_at = backdated_start
        task.created_at = backdated_start
        summary = metrics.model_dump(mode="json")
        summary["status"] = "COMPLETED"
        summary["control_state"] = "FINISHED"
        task.summary = summary
        await db.commit()

    if actual_started is not None:
        await _shift_history(task_id, actual_started - backdated_start)
    print(f"[{code}] completed task_id={task_id}", flush=True)
    return task_id


async def _run_aborted_task(
    *,
    code: str,
    name: str,
    description: str,
    environment_id: int,
    cases: list[tuple[int, int, dict[str, Any], str]],
    started_ago: timedelta,
    stop_after: int = 3,
) -> int:
    async with SessionLocal() as db:
        task = BatchTask(
            code=code,
            name=name,
            description=description,
            status="PENDING",
            control_state="RUNNING",
            environment_id=environment_id,
            case_ids=[item[0] for item in cases],
            total_cases=len(cases),
            concurrency=2,
            qps_limit=10,
            retry_on_error=False,
            max_error_retries=0,
            retry_on_env_error=False,
            max_env_retries=0,
            schedule_type="IMMEDIATE",
            created_by="system",
            started_at=datetime.now(),
        )
        db.add(task)
        await db.commit()
        await db.refresh(task)
        task_id = int(task.id)
        actual_started = task.started_at

    executed = cases[: max(1, stop_after)]
    for index, (case_id, version, snapshot, case_code) in enumerate(executed, start=1):
        await CaseExecutor().execute(
            case_id=case_id,
            case_version=version,
            snapshot=snapshot,
            task_id=task_id,
            source=ExecutionSource.BATCH,
            environment_id=environment_id,
            attempt_no=1,
        )
        print(f"[{code}] {index}/{len(cases)} {case_code}", flush=True)

    async with SessionLocal() as db:
        task = await db.get(BatchTask, task_id)
        assert task is not None
        task.status = "ABORTED"
        task.control_state = "ABORTED"
        backdated_start = datetime.now() - started_ago
        metrics = await compute_task_metrics(db, task)
        apply_metrics_to_task(task, metrics)
        task.started_at = backdated_start
        task.finished_at = backdated_start + timedelta(minutes=2)
        task.error_message = "演示：执行到中途后人工终止，剩余用例可点击续做"
        summary = metrics.model_dump(mode="json")
        summary.update({"status": "ABORTED", "control_state": "ABORTED", "error_message": task.error_message})
        task.summary = summary
        await db.commit()

    if actual_started is not None:
        await _shift_history(task_id, actual_started - backdated_start)
    print(f"[{code}] aborted task_id={task_id} executed={len(executed)}/{len(cases)}", flush=True)
    return task_id


async def _create_scheduled_task(
    *,
    code: str,
    name: str,
    description: str,
    environment_id: int,
    cases: list[tuple[int, int, dict[str, Any], str]],
    schedule_type: str = "DAILY",
    schedule_time: str = "09:00",
    schedule_weekdays: list[int] | None = None,
    scheduled_at: datetime | None = None,
    stopped: bool = False,
) -> int:
    now_local = datetime.now()
    if schedule_type == "WEEKLY":
        days = set(schedule_weekdays or [1, 4])
        next_run = None
        for offset in range(1, 8):
            candidate = now_local + timedelta(days=offset)
            if candidate.isoweekday() in days:
                next_run = candidate.replace(hour=9, minute=0, second=0, microsecond=0)
                break
        next_run = next_run or (now_local + timedelta(days=1)).replace(hour=9, minute=0, second=0, microsecond=0)
    elif schedule_type == "SCHEDULED":
        next_run = scheduled_at or (now_local + timedelta(days=2)).replace(hour=10, minute=30, second=0, microsecond=0)
    else:
        next_run = (now_local + timedelta(days=1)).replace(hour=9, minute=0, second=0, microsecond=0)
    async with SessionLocal() as db:
        task = BatchTask(
            code=code,
            name=name,
            description=description,
            status="ABORTED" if stopped else "SCHEDULED",
            control_state="ABORTED" if stopped else "FINISHED",
            environment_id=environment_id,
            case_ids=[item[0] for item in cases],
            total_cases=len(cases),
            concurrency=3,
            qps_limit=5,
            schedule_type=schedule_type,
            schedule_time=schedule_time,
            schedule_weekdays=schedule_weekdays if schedule_type == "WEEKLY" else None,
            scheduled_at=next_run if schedule_type == "SCHEDULED" else None,
            schedule_active=not stopped,
            next_run_at=None if stopped else next_run,
            finished_at=now_local if stopped else None,
            created_by="system",
        )
        db.add(task)
        await db.commit()
        await db.refresh(task)
        task_id = int(task.id)
    print(f"[{code}] scheduled({schedule_type}) task_id={task_id}", flush=True)
    return task_id


async def _run_error_policy_task(
    *,
    code: str,
    name: str,
    description: str,
    retry_case: tuple[int, int, dict[str, Any], str],
    business_case: tuple[int, int, dict[str, Any], str],
    started_ago: timedelta,
) -> int:
    async with SessionLocal() as db:
        task = BatchTask(
            code=code,
            name=name,
            description=description,
            status="PENDING",
            control_state="RUNNING",
            environment_id=None,
            case_ids=[retry_case[0], business_case[0]],
            total_cases=2,
            concurrency=2,
            qps_limit=10,
            retry_on_error=True,
            max_error_retries=2,
            retry_on_env_error=True,
            max_env_retries=2,
            schedule_type="IMMEDIATE",
            created_by="system",
            started_at=datetime.now(),
        )
        db.add(task)
        await db.commit()
        await db.refresh(task)
        task_id = int(task.id)
        actual_started = task.started_at

    for attempt, source in ((1, ExecutionSource.BATCH), (2, ExecutionSource.RETRY)):
        await CaseExecutor().execute(
            case_id=retry_case[0],
            case_version=retry_case[1],
            snapshot=retry_case[2],
            task_id=task_id,
            source=source,
            environment_id=None,
            attempt_no=attempt,
        )
        print(f"[{code}] {retry_case[3]} attempt={attempt}", flush=True)
    async with SessionLocal() as db:
        db.add(
            CaseRetryRequest(
                task_id=task_id,
                case_id=retry_case[0],
                status="DONE",
                requested_by="system",
                origin_task_status="RUNNING",
                started_at=datetime.now() - timedelta(seconds=30),
                finished_at=datetime.now(),
            )
        )
        await db.commit()
    await CaseExecutor().execute(
        case_id=business_case[0],
        case_version=business_case[1],
        snapshot=business_case[2],
        task_id=task_id,
        source=ExecutionSource.BATCH,
        environment_id=None,
        attempt_no=1,
    )
    print(f"[{code}] {business_case[3]} BUSINESS", flush=True)

    async with SessionLocal() as db:
        task = await db.get(BatchTask, task_id)
        assert task is not None
        actual_finished = datetime.now()
        task.status = "COMPLETED"
        task.control_state = "FINISHED"
        task.finished_at = actual_finished
        metrics = await compute_task_metrics(db, task)
        apply_metrics_to_task(task, metrics)
        duration = actual_finished - (actual_started or actual_finished)
        backdated_start = actual_finished - started_ago
        task.started_at = backdated_start
        task.finished_at = backdated_start + duration
        task.last_run_at = backdated_start
        task.created_at = backdated_start
        summary = metrics.model_dump(mode="json")
        summary.update({"status": "COMPLETED", "control_state": "FINISHED"})
        task.summary = summary
        await db.commit()
    if actual_started is not None:
        await _shift_history(task_id, actual_started - backdated_start)
    print(f"[{code}] completed task_id={task_id}", flush=True)
    return task_id


async def _run_cancelled_task(
    *,
    code: str,
    name: str,
    description: str,
    environment_id: int,
    case: tuple[int, int, dict[str, Any], str],
    started_ago: timedelta,
    cancel_after: float = 2.0,
) -> int:
    async with SessionLocal() as db:
        task = BatchTask(
            code=code,
            name=name,
            description=description,
            status="PENDING",
            control_state="RUNNING",
            environment_id=environment_id,
            case_ids=[case[0]],
            total_cases=1,
            concurrency=1,
            qps_limit=5,
            schedule_type="IMMEDIATE",
            created_by="system",
            started_at=datetime.now(),
        )
        db.add(task)
        await db.commit()
        await db.refresh(task)
        task_id = int(task.id)
        actual_started = task.started_at

    runner = asyncio.create_task(
        CaseExecutor().execute(
            case_id=case[0],
            case_version=case[1],
            snapshot=case[2],
            task_id=task_id,
            source=ExecutionSource.BATCH,
            environment_id=environment_id,
            attempt_no=1,
        )
    )
    await asyncio.sleep(cancel_after)
    runner.cancel()
    await asyncio.gather(runner, return_exceptions=True)
    print(f"[{code}] {case[3]} cancelled in flight", flush=True)

    async with SessionLocal() as db:
        task = await db.get(BatchTask, task_id)
        assert task is not None
        task.status = "ABORTED"
        task.control_state = "ABORTED"
        backdated_start = datetime.now() - started_ago
        metrics = await compute_task_metrics(db, task)
        apply_metrics_to_task(task, metrics)
        task.started_at = backdated_start
        task.finished_at = backdated_start + timedelta(seconds=cancel_after)
        task.error_message = "演示：慢响应在途执行被人工终止，保留 ABORTED 执行记录"
        summary = metrics.model_dump(mode="json")
        summary.update({"status": "ABORTED", "control_state": "ABORTED", "error_message": task.error_message})
        task.summary = summary
        await db.commit()
    if actual_started is not None:
        await _shift_history(task_id, actual_started - backdated_start)
    print(f"[{code}] aborted task_id={task_id}", flush=True)
    return task_id


async def _run_sandbox_case(*, case: tuple[int, int, dict[str, Any], str]) -> int:
    case_id, version, snapshot, case_code = case
    environment_id = snapshot.get("environment_id")
    execution_id = await CaseExecutor().execute(
        case_id=case_id,
        case_version=version,
        snapshot=snapshot,
        task_id=None,
        source=ExecutionSource.SANDBOX,
        environment_id=environment_id,
        attempt_no=1,
    )
    print(f"[SANDBOX] {case_code} execution_id={execution_id}", flush=True)
    return execution_id


# ---------------------------------------------------------------------- #
# 人工定责标记
# ---------------------------------------------------------------------- #
MANUAL_MARKS: dict[str, list[dict[str, Any]]] = {
    "ask-bill-dev": [
        {"case": "DEMO-SINGLE-FAIL", "issue": "DATA", "cause": "Mock 返回金额与冻结快照不一致", "note": "已定位为演示注入的幻觉数据，非引擎缺陷。", "by": "qa_reviewer"},
        {"case": "DEMO-SINGLE-ERROR-LLM", "issue": "SYSTEM", "cause": "裁判模型连续 5xx", "note": "错误策略已自动重试，仍失败后标记为系统问题。", "by": "qa_owner"},
        {"case": "DEMO-CONTRACT-WRONG-AMOUNT", "issue": "CASE", "cause": "用例预期值与真实口径冲突", "note": "等待业务口径确认后修订用例。", "by": "qa_reviewer"},
        {"case": "DEMO-SINGLE-ERROR-BUSINESS", "issue": "ENVIRONMENT", "cause": "用例绑定环境已停用", "note": "环境侧配置问题，不计入模型质量缺陷。", "by": "qa_runner"},
    ],
    "ask-bill-qa": [
        {"case": "DEMO-SINGLE-FAIL-QA", "issue": "PROMPT", "cause": "被测 Agent 未复述账单口径", "note": "QA 判定为 Prompt 约束不足，已下发 QA_TO_DEV。", "by": "qa_lead"},
    ],
    "ask-cause-qa": [
        {"case": "CAUSE-CONTRACT-OUTAGE-QA", "issue": "ENVIRONMENT", "cause": "观测底座异步详情端点不可达", "note": "Telemetry 回填不完整，业务判分正常。", "by": "qa_owner"},
    ],
}


async def _apply_manual_marks(project_code: str) -> None:
    specs = MANUAL_MARKS.get(project_code, [])
    if not specs:
        return
    async with SessionLocal() as db:
        for index, spec in enumerate(specs):
            case = (
                await db.execute(select(TestCase).where(TestCase.code == spec["case"]))
            ).scalar_one_or_none()
            if case is None:
                continue
            execution = (
                (
                    await db.execute(
                        select(ExecutionRecord)
                        .where(
                            ExecutionRecord.case_id == case.id,
                            ExecutionRecord.status.in_(["FAIL", "ERROR", "ABORTED"]),
                        )
                        .order_by(ExecutionRecord.id.desc())
                    )
                )
                .scalars()
                .first()
            )
            if execution is None:
                continue
            execution.manual_issue_type = spec["issue"]
            execution.manual_root_cause = spec["cause"]
            execution.manual_note = spec["note"]
            execution.marked_by = spec["by"]
            execution.marked_at = datetime.now() - timedelta(hours=index + 1)
        await db.commit()


# ---------------------------------------------------------------------- #
# 单个项目的任务编排
# ---------------------------------------------------------------------- #
async def _seed_bill_dev() -> int:
    async with SessionLocal() as db:
        env_id = (
            await db.execute(select(Environment.id).where(Environment.code == "QA-MOCK-JSON"))
        ).scalar_one()
        all_cases = await _case_rows(db, TestCase.environment_id == env_id, TestCase.code != SLOW_CASE_CODE)
        single_cases = await _case_rows(
            db,
            TestCase.case_type == "SINGLE",
            TestCase.environment_id == env_id,
            TestCase.code != SLOW_CASE_CODE,
        )
        dynamic_cases = await _case_rows(
            db, TestCase.case_type == "DYNAMIC_MULTI", TestCase.environment_id == env_id
        )
        retry_case = await _case_row_by_code(db, RETRY_CASE_CODE)
        business_case = await _case_row_by_code(db, BUSINESS_CASE_CODE)
        slow_case = await _case_row_by_code(db, SLOW_CASE_CODE)
        sandbox_case = await _case_row_by_code(db, SANDBOX_CASE_CODES["ask-bill-dev"], active_only=False)
        if not all_cases:
            raise SystemExit("未找到 ACTIVE 用例，请先执行 init_db --demo")

    await _run_task(
        code=f"{TASK_PREFIX}001",
        name="电信计费全量回归（演示）",
        description="覆盖账单、套餐余量、漫游、增值业务、欠费、发票、宽带、积分及契约/熔断场景。",
        environment_id=env_id,
        cases=all_cases,
        started_ago=timedelta(days=6),
        concurrency=5,
        qps_limit=30,
    )
    await _run_task(
        code=f"{TASK_PREFIX}002",
        name="单轮与答案契约专项（演示）",
        description="聚焦单轮问答与 ANSWER_CONTRACT 判分，失败项自动触发追问自检。",
        environment_id=env_id,
        cases=single_cases,
        started_ago=timedelta(days=4, hours=2),
        concurrency=4,
        qps_limit=20,
        enable_self_check=True,
    )
    await _run_task(
        code=f"{TASK_PREFIX}003",
        name="动态多轮与熔断专项（演示）",
        description="覆盖动态多轮目标达成、最大轮次熔断与复读熔断。",
        environment_id=env_id,
        cases=dynamic_cases,
        started_ago=timedelta(days=2),
        concurrency=2,
        qps_limit=10,
    )
    await _run_aborted_task(
        code=f"{TASK_PREFIX}004",
        name="中断与续做演示（演示）",
        description="执行 3 条后模拟人工终止，剩余用例可在任务详情点击「续做」继续跑完。",
        environment_id=env_id,
        cases=all_cases[:5],
        started_ago=timedelta(days=1, hours=6),
        stop_after=3,
    )
    await _create_scheduled_task(
        code=f"{TASK_PREFIX}005",
        name="每日账单回归（定时演示）",
        description="每天 09:00 执行核心账单用例；演示库中停在「已停止」，点「启用计划」恢复触发。",
        environment_id=env_id,
        cases=single_cases[:5],
        schedule_type="DAILY",
        schedule_time="09:00",
        stopped=True,
    )
    if retry_case is not None and business_case is not None:
        await _run_error_policy_task(
            code=f"{TASK_PREFIX}006",
            name="错误策略与自动重试（演示）",
            description="LLM 5xx 触发自动重试（第 2 次以 RETRY 落库），已停用环境 BUSINESS 错误不重试。",
            retry_case=retry_case,
            business_case=business_case,
            started_ago=timedelta(hours=9),
        )
    if slow_case is not None:
        await _run_cancelled_task(
            code=f"{TASK_PREFIX}007",
            name="在途终止与 ABORTED（演示）",
            description="慢响应执行期间人工终止任务，执行记录以 ABORTED 收口。",
            environment_id=env_id,
            case=slow_case,
            started_ago=timedelta(hours=4),
        )
    await _create_scheduled_task(
        code=f"{TASK_PREFIX}008",
        name="每周计费回归（定时演示）",
        description="每周一、周四 09:00 执行核心账单用例；演示库中停在「已停止」。",
        environment_id=env_id,
        cases=single_cases[:4],
        schedule_type="WEEKLY",
        schedule_time="09:00",
        schedule_weekdays=[1, 4],
        stopped=True,
    )
    await _create_scheduled_task(
        code=f"{TASK_PREFIX}009",
        name="版本发布前一次性回归（定时演示）",
        description="指定时间执行一次发布前回归，触发时间设在远期。",
        environment_id=env_id,
        cases=single_cases[:3],
        schedule_type="SCHEDULED",
        schedule_time="10:30",
        scheduled_at=datetime(2027, 6, 1, 10, 30),
    )
    if sandbox_case is not None:
        await _run_sandbox_case(case=sandbox_case)
    return env_id


async def _seed_bill_qa() -> str | None:
    async with SessionLocal() as db:
        env = (
            await db.execute(select(Environment).where(Environment.code == "BILL-QA-AGENT"))
        ).scalar_one()
        env_id = int(env.id)
        baseline = await _case_rows(db, TestCase.case_tier.in_(["QA_BASELINE", "QA_GOLDEN"]))
        if not baseline:
            return None
    await _run_task(
        code=f"{TASK_PREFIX}101",
        name="问账 QA 权威基线回归（演示）",
        description="QA_BASELINE + QA_GOLDEN 全量回归，并开启失败追问自检；含 1 条真实缺陷用例。",
        environment_id=env_id,
        cases=baseline,
        started_ago=timedelta(days=5),
        concurrency=4,
        qps_limit=20,
        enable_self_check=True,
    )
    await _run_aborted_task(
        code=f"{TASK_PREFIX}102",
        name="问账 QA 续做演示（演示）",
        description="执行 3 条后终止，剩余基线用例可续做。",
        environment_id=env_id,
        cases=baseline,
        started_ago=timedelta(days=1),
        stop_after=3,
    )
    await _create_scheduled_task(
        code=f"{TASK_PREFIX}103",
        name="问账 QA 每周基线回归（定时演示）",
        description="每周二 10:00 回归 QA 权威基线；演示库停在「已停止」。",
        environment_id=env_id,
        cases=baseline[:4],
        schedule_type="WEEKLY",
        schedule_time="10:00",
        schedule_weekdays=[2],
        stopped=True,
    )
    # 取真实 FAIL 执行的 trace_uid 回填 QA_TO_DEV 缺陷单
    fail_trace: str | None = None
    async with SessionLocal() as db:
        fail_case = (
            await db.execute(select(TestCase).where(TestCase.code == "DEMO-SINGLE-FAIL-QA"))
        ).scalar_one_or_none()
        if fail_case is not None:
            fail_trace = (
                await db.execute(
                    select(ExecutionRecord.trace_uid)
                    .where(
                        ExecutionRecord.case_id == fail_case.id,
                        ExecutionRecord.status == "FAIL",
                    )
                    .order_by(ExecutionRecord.id.desc())
                )
            ).scalars().first()
    if fail_trace:
        async with open_bypass_session() as db:
            from agent_eval.models.workspace import Project

            project_ids = {
                row.code: int(row.id)
                for row in (await db.execute(select(Project))).scalars().all()
            }
            await cases_ext.upsert_promotion_trace(
                db, project_ids=project_ids, trace_uid=str(fail_trace)
            )
            await db.commit()
        print(f"[QA_TO_DEV] attached_trace_uid={fail_trace}", flush=True)
    return fail_trace


async def _seed_plan_qa() -> None:
    async with SessionLocal() as db:
        env = (
            await db.execute(select(Environment).where(Environment.code == "PLAN-QA-MOCK"))
        ).scalar_one()
        qa_env = int(env.id)
        qa_cases = await _case_rows(db, TestCase.case_tier.in_(["QA_BASELINE", "QA_GOLDEN"]))
        if not qa_cases:
            return
    await _run_task(
        code=f"{TASK_PREFIX}201",
        name="问计 QA 规划基线回归（演示）",
        description="套餐规划、升档降档、超套测算与漫游资费规划全量回归。",
        environment_id=qa_env,
        cases=qa_cases,
        started_ago=timedelta(days=4),
        concurrency=3,
        qps_limit=15,
    )
    await _run_task(
        code=f"{TASK_PREFIX}202",
        name="问计 QA 契约专项（演示）",
        description="ANSWER_CONTRACT 专项，开启失败追问自检。",
        environment_id=qa_env,
        cases=qa_cases,
        started_ago=timedelta(hours=20),
        concurrency=2,
        qps_limit=10,
        enable_self_check=True,
    )
    await _create_scheduled_task(
        code=f"{TASK_PREFIX}203",
        name="问计 QA 每周规划回归（定时演示）",
        description="每周三 09:30 回归规划基线；演示库停在「已停止」。",
        environment_id=qa_env,
        cases=qa_cases[:4],
        schedule_type="WEEKLY",
        schedule_time="09:30",
        schedule_weekdays=[3],
        stopped=True,
    )


async def _seed_plan_dev() -> None:
    async with SessionLocal() as db:
        dev_cases = await _case_rows(db, TestCase.case_tier == "DEV_WORKING")
        sandbox = await _case_row_by_code(db, SANDBOX_CASE_CODES["ask-plan-dev"], active_only=False)
    if dev_cases:
        await _run_task(
            code=f"{TASK_PREFIX}251",
            name="问计 DEV 单条调测（演示）",
            description="DEV 自测小批量，验证规划意图与取数链路。",
            environment_id=await _env_id("PLAN-DEV-MOCK"),
            cases=dev_cases[:3],
            started_ago=timedelta(days=3),
            concurrency=1,
            qps_limit=5,
        )
    if sandbox is not None:
        await _run_sandbox_case(case=sandbox)


async def _seed_cause_qa() -> None:
    async with SessionLocal() as db:
        qa_env = int(
            (
                await db.execute(select(Environment.id).where(Environment.code == "CAUSE-QA-MOCK"))
            ).scalar_one()
        )
        qa_cases = await _case_rows(db, TestCase.case_tier.in_(["QA_BASELINE", "QA_GOLDEN"]))
        if not qa_cases:
            return
    await _run_task(
        code=f"{TASK_PREFIX}301",
        name="问因 QA 归因基线回归（演示）",
        description="账单突增、停机根因、扣费争议全量回归；观测底座同步+异步双轨回填。",
        environment_id=qa_env,
        cases=qa_cases,
        started_ago=timedelta(days=5),
        concurrency=3,
        qps_limit=15,
        enable_self_check=True,
    )
    for env_code, task_code, days in (
        ("CAUSE-QA-PARTIAL", "302", 3),
        ("CAUSE-QA-FAILED", "303", 2),
        ("CAUSE-QA-NO-TELEM", "304", 1),
    ):
        env_id = await _env_id(env_code)
        await _run_task(
            code=f"{TASK_PREFIX}{task_code}",
            name=f"问因 QA Telemetry 四态演示 · {env_code}",
            description="同一批用例在不同观测底座配置下执行，产出 PARTIAL / FAILED / NONE 回填样本。",
            environment_id=env_id,
            cases=qa_cases[:4],
            started_ago=timedelta(days=days),
            concurrency=2,
            qps_limit=10,
        )


async def _seed_cause_dev() -> None:
    async with SessionLocal() as db:
        dev_cases = await _case_rows(db, TestCase.case_tier == "DEV_WORKING")
        sandbox = await _case_row_by_code(db, SANDBOX_CASE_CODES["ask-cause-dev"], active_only=False)
    if dev_cases:
        await _run_task(
            code=f"{TASK_PREFIX}351",
            name="问因 DEV 归因调测（演示）",
            description="DEV 自测小批量，验证多步归因取数链路。",
            environment_id=await _env_id("CAUSE-DEV-MOCK"),
            cases=dev_cases[:3],
            started_ago=timedelta(days=3),
            concurrency=1,
            qps_limit=5,
        )
    if sandbox is not None:
        await _run_sandbox_case(case=sandbox)


PROJECT_RUNNERS = (
    ("ask-bill-dev", _seed_bill_dev),
    ("ask-bill-qa", _seed_bill_qa),
    ("ask-plan-dev", _seed_plan_dev),
    ("ask-plan-qa", _seed_plan_qa),
    ("ask-cause-dev", _seed_cause_dev),
    ("ask-cause-qa", _seed_cause_qa),
)


async def _update_notification_refs() -> None:
    """把通知事件里的 agent_hint 指向本次真实生成的任务 / 执行，并收敛演示实时投递。"""
    from agent_eval.models.notification import NotificationEvent

    async with open_bypass_session() as db:
        task_id = (
            await db.execute(
                select(BatchTask.id).where(BatchTask.code == f"{TASK_PREFIX}301")
            )
        ).scalar_one_or_none()
        execution_id = (
            await db.execute(
                select(ExecutionRecord.id)
                .where(ExecutionRecord.task_id == task_id)
                .order_by(ExecutionRecord.id)
                .limit(1)
            )
        ).scalar_one_or_none() if task_id else None
        events = (await db.execute(select(NotificationEvent))).scalars().all()
        for event in events:
            hint = dict(event.agent_hint_json or {})
            if "task_id" in hint and task_id is not None:
                hint["task_id"] = int(task_id)
            if "execution_id" in hint and execution_id is not None:
                hint["execution_id"] = int(execution_id)
            event.agent_hint_json = hint or None
        # 演示库没有常驻 WebSocket 客户端：把回放期间产生的实时投递收敛为 SENT，
        # 避免 Cron sweep 在演示过程中反复认领历史事件；收件箱（INBOX）不受影响。
        await db.execute(
            text(
                "UPDATE notification_delivery SET status='SENT', "
                "sent_at=COALESCE(sent_at, NOW()), next_retry_at=NULL, "
                "attempts=GREATEST(attempts, 1) "
                "WHERE delivery_kind='WEBSOCKET' AND status IN ('PENDING','FAILED','SENDING')"
            )
        )
        await db.commit()


async def _backfill_case_stats() -> None:
    """ARCH-010：演示执行历史落库后回填用例执行态读模型。"""
    async with open_bypass_session() as db:
        rows = (
            await db.execute(
                select(
                    ExecutionRecord.project_id,
                    ExecutionRecord.case_id,
                    ExecutionRecord.environment_id,
                )
                .where(
                    ExecutionRecord.pass_flag.is_not(None),
                    ExecutionRecord.source != ExecutionSource.SANDBOX.value,
                )
                .distinct()
            )
        ).all()
        grouped: dict[tuple[int, int], set[int | None]] = {}
        for project_id, case_id, environment_id in rows:
            grouped.setdefault((int(project_id), int(case_id)), set()).add(
                int(environment_id) if environment_id is not None else None
            )
        for (project_id, case_id), environment_ids in sorted(grouped.items()):
            await refresh_case_execution_stat_scopes(
                db,
                project_id=project_id,
                case_id=case_id,
                environment_ids=environment_ids,
            )
        print(f"[case-stat] backfilled cases={len(grouped)}", flush=True)


async def main() -> None:
    await _mock_health()
    await _purge_demo_tasks()
    for code, runner in PROJECT_RUNNERS:
        meta = await _project_meta(code)
        print(f"\n=== project {code} ===", flush=True)
        with project_context(
            meta["id"], meta["stage"], bypass_rls=False, domain_id=meta["domain_id"]
        ):
            await runner()
            await _apply_manual_marks(code)
        # 演示用 5xx 用例会触发模型熔断；切项目前复位，避免把后续项目误判为系统故障。
        reset_circuit_breakers()
    # 观测底座异步回填：把 PARTIAL 推进到 ENRICHED（真实调用 Mock Telemetry）
    with project_context(None, None, bypass_rls=True):
        processed = 0
        for _ in range(3):
            processed += await run_telemetry_backfill(limit=200)
            await asyncio.sleep(2)
        print(f"\n[telemetry] backfill processed={processed}", flush=True)
    await _update_notification_refs()
    await _backfill_case_stats()
    print("演示历史数据写入完成", flush=True)


if __name__ == "__main__":
    asyncio.run(main())
