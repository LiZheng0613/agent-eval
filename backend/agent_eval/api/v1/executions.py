"""执行记录与全链路 Trace 查询接口。"""

from __future__ import annotations

import math
from datetime import datetime, time, timedelta
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import and_, case, func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from agent_eval.api.v1.serializers import (
    EXECUTION_ITEM_COLUMNS,
    build_execution_detail,
    execution_to_item,
)
from agent_eval.core.authz import get_current_project, require_any, require_module_access
from agent_eval.core.cache import read_cache
from agent_eval.core.config import settings
from agent_eval.core.context import current_domain_code_var, current_project_stage_var
from agent_eval.core.control_store import control_store
from agent_eval.core.event_bus import event_bus
from agent_eval.core.exceptions import ConflictError, NotFoundError
from agent_eval.core.permissions import PermissionCode
from agent_eval.core.security import get_current_operator
from agent_eval.db.base import now
from agent_eval.db.session import current_project_id, get_db
from agent_eval.models.case_triage import CaseTriage, CaseTriageEvent
from agent_eval.models.enums import ExecutionSource
from agent_eval.models.environment import Environment
from agent_eval.models.execution import ExecutionRecord
from agent_eval.models.task import BatchTask
from agent_eval.models.telemetry_provider import TelemetryProvider
from agent_eval.models.test_case import TestCase
from agent_eval.schemas.case import CaseExecutionItem
from agent_eval.schemas.common import Page
from agent_eval.schemas.dashboard import (
    ExecutionDailyPoint,
    ExecutionEnvironmentMetric,
    ExecutionEnvironmentSummary,
    ExecutionFailedCase,
    ExecutionFailureReason,
    ExecutionLatencySummary,
    ExecutionSourceSummary,
    ExecutionSummary,
    ExecutionTokenSummary,
    ExecutionWindowSummary,
)
from agent_eval.schemas.task import (
    ExecutionAnnotationUpdate,
    ExecutionDetail,
    ExecutionListItem,
    ExecutionPassRate,
)
from agent_eval.schemas.telemetry import TelemetryRefreshResult
from agent_eval.services.engine.state_machine import EXECUTION_FINISHED_STATUSES
from agent_eval.services.storage.hydrate import hydrate_execution_detail
from agent_eval.services.telemetry.scheduler import (
    is_sync_only_track,
    mark_pending_sync_fallback,
)
from agent_eval.services.telemetry.slot import build_holder, provider_slot

router = APIRouter(
    prefix="/executions",
    tags=["执行追踪"],
    dependencies=[
        Depends(get_current_project),
        Depends(
            require_module_access(
                "execution:read",
                (
                    "execution:retry",
                    "execution:annotate",
                ),
            )
        )
    ],
)


@router.get("", response_model=Page[ExecutionListItem], summary="执行记录列表")
async def list_executions(
    case_id: int | None = None,
    task_id: int | None = None,
    status: str | None = None,
    source: str | None = None,
    pass_flag: bool | None = None,
    hours: int | None = Query(default=None, ge=1, le=24 * 30, description="限定最近 N 小时"),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=200),
    db: AsyncSession = Depends(get_db),
) -> Page[ExecutionListItem]:
    conditions = []
    if case_id:
        conditions.append(ExecutionRecord.case_id == case_id)
    if task_id:
        conditions.append(ExecutionRecord.task_id == task_id)
    if status:
        conditions.append(ExecutionRecord.status == status)
    if source:
        conditions.append(ExecutionRecord.source == source)
    if pass_flag is not None:
        conditions.append(ExecutionRecord.pass_flag.is_(pass_flag))
    if hours:
        conditions.append(ExecutionRecord.started_at >= datetime.now() - timedelta(hours=hours))
    total = (
        await db.execute(select(func.count()).select_from(ExecutionRecord).where(*conditions))
    ).scalar_one()
    # 列表序列化只用标量列（见 EXECUTION_ITEM_COLUMNS），按列裁剪避免整行
    # 加载 case_snapshot / judge_result 等大 JSON 列。
    rows = (
        await db.execute(
            select(
                *EXECUTION_ITEM_COLUMNS,
                BatchTask.name.label("task_name"),
                TestCase.code.label("case_code"),
                TestCase.name.label("case_name"),
                TestCase.owner.label("owner"),
            )
            .outerjoin(BatchTask, BatchTask.id == ExecutionRecord.task_id)
            .outerjoin(TestCase, TestCase.id == ExecutionRecord.case_id)
            .where(*conditions)
            .order_by(ExecutionRecord.id.desc())
            .offset((page - 1) * page_size)
            .limit(page_size)
        )
    ).all()
    items = [
        execution_to_item(
            row,
            task_name=row.task_name,
            case_code=row.case_code,
            case_name=row.case_name,
            owner=row.owner,
        )
        for row in rows
    ]
    return Page[ExecutionListItem](
        items=items, total=int(total), page=page, page_size=page_size
    )


@router.get(
    "/pass-rate",
    response_model=ExecutionPassRate,
    summary="时间窗内的执行通过率",
)
async def execution_pass_rate(
    hours: int = Query(default=24, ge=1, le=24 * 30, description="统计窗口（小时）"),
    db: AsyncSession = Depends(get_db),
) -> ExecutionPassRate:
    """按 started_at 统计最近 N 小时内的执行通过率，仅统计已判定（FINISHED 且 pass_flag 非空）的执行。

    沙盒试跑（SANDBOX）是作者侧草稿验证，不代表真实测试结果，不纳入通过率口径；
    单条调试（DEBUG）仍是正式的测试执行，保留统计。
    AUDIT-022：分母统一为 ``EXECUTION_FINISHED_STATUSES``（不含 ABORTED）——人工终止
    不是被测 Agent 失败，与 TaskMetrics / 任务详情 / 多轮报表口径一致。
    """
    since = datetime.now() - timedelta(hours=hours)

    async def _load() -> dict[str, Any]:
        base_conditions = [
            ExecutionRecord.started_at >= since,
            ExecutionRecord.source != ExecutionSource.SANDBOX.value,
        ]
        total_row = (
            await db.execute(
                select(func.count(ExecutionRecord.id)).where(*base_conditions)
            )
        ).one()
        row = (
            await db.execute(
                select(
                    func.count(ExecutionRecord.id).label("measured"),
                    func.sum(case((ExecutionRecord.pass_flag.is_(True), 1), else_=0)).label(
                        "passed"
                    ),
                ).where(
                    *base_conditions,
                    ExecutionRecord.status.in_(sorted(EXECUTION_FINISHED_STATUSES)),
                )
            )
        ).one()
        measured = int(row.measured or 0)
        passed = int(row.passed or 0)
        return ExecutionPassRate(
            window_hours=hours,
            total=int(total_row[0] or 0),
            measured=measured,
            passed=passed,
            pass_rate=round(passed / measured * 100, 2) if measured else None,
        ).model_dump(mode="json")

    pid = current_project_id()
    if pid is None or not settings.cache_enabled:
        payload = await _load()
    else:
        epoch = await read_cache.get_epoch("stats_p", pid)
        key = f"cache:stats:p{pid}:v{epoch}:pass_rate:h{hours}"
        payload = await read_cache.get_or_load(
            key,
            _load,
            ttl=settings.cache_stats_ttl_seconds,
            singleflight=True,
            domain="stats",
        )
    return ExecutionPassRate.model_validate(payload)


@router.get(
    "/summary",
    response_model=ExecutionSummary,
    summary="大盘执行聚合",
)
async def execution_summary(
    hours: int = Query(default=24, ge=1, le=24 * 30, description="主窗口（小时）"),
    days: int = Query(default=7, ge=1, le=30, description="趋势天数"),
    db: AsyncSession = Depends(get_db),
) -> ExecutionSummary:
    """大盘首屏所需的执行聚合：窗口通过率、环比、时延、Token、每日趋势、来源与失败聚焦。

    口径与 ``/executions/pass-rate`` 一致：按 ``started_at`` 归窗，排除沙盒试跑
    （SANDBOX），通过率只统计已判定（``pass_flag`` 非空）的执行。
    """
    now = datetime.now()
    since = now - timedelta(hours=hours)
    previous_since = since - timedelta(hours=hours)
    window_conditions = (
        ExecutionRecord.started_at >= since,
        ExecutionRecord.source != ExecutionSource.SANDBOX,
    )
    # R2-A32：与 /executions/pass-rate、用例 trend 同口径——已判定聚合只看
    # EXECUTION_FINISHED_STATUSES（排除 ABORTED 等人工/系统终止行）。
    finished_condition = ExecutionRecord.status.in_(sorted(EXECUTION_FINISHED_STATUSES))
    measured_case = case(
        (and_(finished_condition, ExecutionRecord.pass_flag.is_not(None)), 1),
        else_=0,
    )
    passed_case = case(
        (and_(finished_condition, ExecutionRecord.pass_flag.is_(True)), 1),
        else_=0,
    )
    failed_case = case(
        (and_(finished_condition, ExecutionRecord.pass_flag.is_(False)), 1),
        else_=0,
    )

    row = (
        await db.execute(
            select(
                func.count(ExecutionRecord.id).label("total"),
                func.sum(measured_case).label("measured"),
                func.sum(passed_case).label("passed"),
                func.sum(failed_case).label("failed"),
                func.sum(ExecutionRecord.simulator_tokens).label("simulator_tokens"),
                func.sum(ExecutionRecord.judge_tokens).label("judge_tokens"),
            ).where(*window_conditions)
        )
    ).one()
    measured = int(row.measured or 0)
    passed = int(row.passed or 0)

    previous = (
        await db.execute(
            select(
                func.sum(measured_case).label("measured"),
                func.sum(passed_case).label("passed"),
            ).where(
                ExecutionRecord.started_at >= previous_since,
                ExecutionRecord.started_at < since,
                ExecutionRecord.source != ExecutionSource.SANDBOX,
            )
        )
    ).one()
    previous_measured = int(previous.measured or 0)
    previous_passed = int(previous.passed or 0)

    # 最近秩法 P95 与 _percentile 的 ceil(p/100*n)-1 取位一致，AVG 忽略 NULL
    # 的口径也与原 Python 相同——聚合下推避免把整个窗口的行拉进内存。
    latency_row = (
        await db.execute(
            select(
                func.percentile_disc(0.95)
                .within_group(ExecutionRecord.latency_ms)
                .label("p95_ms"),
                func.avg(ExecutionRecord.latency_ms).label("avg_ms"),
                func.avg(ExecutionRecord.ttft_ms).label("avg_ttft_ms"),
            ).where(*window_conditions)
        )
    ).one()
    p95_raw = latency_row.p95_ms
    p95_ms = round(float(p95_raw), 1) if p95_raw is not None else None
    avg_ms = round(float(latency_row.avg_ms), 1) if latency_row.avg_ms is not None else None
    avg_ttft_ms = (
        round(float(latency_row.avg_ttft_ms), 1)
        if latency_row.avg_ttft_ms is not None
        else None
    )

    today = now.date()
    first_day = today - timedelta(days=days - 1)
    day_col = func.date(ExecutionRecord.started_at)
    daily_rows = (
        await db.execute(
            select(
                day_col.label("day"),
                func.count(ExecutionRecord.id).label("total"),
                func.sum(measured_case).label("measured"),
                func.sum(passed_case).label("passed"),
            )
            .where(
                ExecutionRecord.started_at >= datetime.combine(first_day, time.min),
                ExecutionRecord.source != ExecutionSource.SANDBOX,
            )
            .group_by(day_col)
        )
    ).all()
    daily_map = {str(item.day): item for item in daily_rows}
    daily: list[ExecutionDailyPoint] = []
    for offset in range(days):
        day = first_day + timedelta(days=offset)
        key = day.isoformat()
        item = daily_map.get(key)
        day_measured = int(item.measured or 0) if item else 0
        day_passed = int(item.passed or 0) if item else 0
        daily.append(
            ExecutionDailyPoint(
                date=key,
                total=int(item.total or 0) if item else 0,
                measured=day_measured,
                passed=day_passed,
                pass_rate=(
                    round(day_passed / day_measured * 100, 2) if day_measured else None
                ),
            )
        )

    source_rows = (
        await db.execute(
            select(
                ExecutionRecord.source.label("source"),
                func.count(ExecutionRecord.id).label("total"),
                func.sum(measured_case).label("measured"),
                func.sum(passed_case).label("passed"),
            )
            .where(*window_conditions)
            .group_by(ExecutionRecord.source)
            .order_by(func.count(ExecutionRecord.id).desc())
        )
    ).all()
    by_source = [
        ExecutionSourceSummary(
            source=str(item.source),
            total=int(item.total or 0),
            measured=int(item.measured or 0),
            passed=int(item.passed or 0),
            pass_rate=(
                round(int(item.passed or 0) / int(item.measured or 1) * 100, 2)
                if int(item.measured or 0)
                else None
            ),
        )
        for item in source_rows
    ]

    reason_rows = (
        await db.execute(
            select(
                ExecutionRecord.status.label("status"),
                func.count(ExecutionRecord.id).label("count"),
            )
            .where(
                *window_conditions,
                ExecutionRecord.pass_flag.is_(False),
                finished_condition,
            )
            .group_by(ExecutionRecord.status)
            .order_by(func.count(ExecutionRecord.id).desc())
        )
    ).all()
    failure_reasons = [
        ExecutionFailureReason(status=str(item.status), count=int(item.count or 0))
        for item in reason_rows
    ]

    failed_case_rows = (
        await db.execute(
            select(
                ExecutionRecord.case_id.label("case_id"),
                TestCase.code.label("case_code"),
                TestCase.name.label("case_name"),
                func.count(ExecutionRecord.id).label("failures"),
                func.max(ExecutionRecord.started_at).label("last_failed_at"),
            )
            .join(TestCase, TestCase.id == ExecutionRecord.case_id)
            .where(
                *window_conditions,
                ExecutionRecord.pass_flag.is_(False),
                finished_condition,
            )
            .group_by(ExecutionRecord.case_id, TestCase.code, TestCase.name)
            .order_by(
                func.count(ExecutionRecord.id).desc(),
                func.max(ExecutionRecord.started_at).desc(),
            )
            .limit(5)
        )
    ).all()
    case_ids = [int(item.case_id) for item in failed_case_rows]
    last_status: dict[int, str] = {}
    if case_ids:
        latest_failed_sub = (
            select(func.max(ExecutionRecord.id).label("max_id"))
            .where(
                ExecutionRecord.case_id.in_(case_ids),
                ExecutionRecord.pass_flag.is_(False),
                ExecutionRecord.source != ExecutionSource.SANDBOX,
                ExecutionRecord.started_at >= since,
                finished_condition,
            )
            .group_by(ExecutionRecord.case_id)
            .subquery()
        )
        status_rows = (
            await db.execute(
                select(ExecutionRecord.case_id, ExecutionRecord.status).where(
                    ExecutionRecord.id.in_(select(latest_failed_sub.c.max_id))
                )
            )
        ).all()
        for item in status_rows:
            last_status[int(item.case_id)] = str(item.status)
    top_failed_cases = [
        ExecutionFailedCase(
            case_id=int(item.case_id),
            case_code=item.case_code,
            case_name=item.case_name,
            failures=int(item.failures or 0),
            last_failed_at=item.last_failed_at,
            last_status=last_status.get(int(item.case_id)),
        )
        for item in failed_case_rows
    ]

    return ExecutionSummary(
        window=ExecutionWindowSummary(
            hours=hours,
            total=int(row.total or 0),
            measured=measured,
            passed=passed,
            failed=int(row.failed or 0),
            pass_rate=round(passed / measured * 100, 2) if measured else None,
            previous_pass_rate=(
                round(previous_passed / previous_measured * 100, 2)
                if previous_measured
                else None
            ),
            previous_measured=previous_measured,
        ),
        latency=ExecutionLatencySummary(
            p95_ms=p95_ms,
            avg_ms=avg_ms,
            avg_ttft_ms=avg_ttft_ms,
        ),
        tokens=ExecutionTokenSummary(
            simulator=int(row.simulator_tokens or 0),
            judge=int(row.judge_tokens or 0),
        ),
        daily=daily,
        by_source=by_source,
        failure_reasons=failure_reasons,
        top_failed_cases=top_failed_cases,
    )


@router.get(
    "/environment-summary",
    response_model=ExecutionEnvironmentSummary,
    summary="按执行环境横向对比",
)
async def execution_environment_summary(
    days: int = Query(default=7, ge=1, le=90, description="对比窗口天数"),
    db: AsyncSession = Depends(get_db),
) -> ExecutionEnvironmentSummary:
    """同一口径下按执行环境汇总正确率、稳定性与效率，用于比较调优思路。

    正确率：``pass_flag`` 口径的尝试级通过率，并给出按用例去重的覆盖率。
    稳定性：每日通过率波动（标准差）、抖动用例占比、执行异常率。
    效率：P95 / 平均时延、平均轮次与 Token。
    """

    now = datetime.now()
    first_day = now.date() - timedelta(days=days - 1)
    since = datetime.combine(first_day, time.min)
    previous_since = since - timedelta(days=days)
    window_conditions = (
        ExecutionRecord.started_at >= since,
        ExecutionRecord.source != ExecutionSource.SANDBOX,
    )
    # R2-A32：环境对比的已判定口径同样排除 ABORTED 等非 finished 终态行。
    finished_condition = ExecutionRecord.status.in_(sorted(EXECUTION_FINISHED_STATUSES))
    measured_case = case(
        (and_(finished_condition, ExecutionRecord.pass_flag.is_not(None)), 1),
        else_=0,
    )
    passed_case = case(
        (and_(finished_condition, ExecutionRecord.pass_flag.is_(True)), 1),
        else_=0,
    )
    failed_case = case(
        (and_(finished_condition, ExecutionRecord.pass_flag.is_(False)), 1),
        else_=0,
    )

    env_rows = (
        await db.execute(
            select(
                Environment.id,
                Environment.code,
                Environment.name,
                Environment.is_active,
                Environment.last_health_status,
                Environment.last_health_latency_ms,
                Environment.last_health_at,
            ).order_by(Environment.id)
        )
    ).all()

    current_rows = (
        await db.execute(
            select(
                ExecutionRecord.environment_id.label("environment_id"),
                func.count(ExecutionRecord.id).label("total"),
                func.sum(measured_case).label("measured"),
                func.sum(passed_case).label("passed"),
                func.sum(failed_case).label("failed"),
                func.sum(
                    case(
                        (
                            and_(finished_condition, ExecutionRecord.status == "ERROR"),
                            1,
                        ),
                        else_=0,
                    )
                ).label("error_total"),
                func.avg(ExecutionRecord.total_score).label("avg_score"),
                func.avg(ExecutionRecord.turns_used).label("avg_turns"),
                func.sum(
                    func.coalesce(ExecutionRecord.simulator_tokens, 0)
                    + func.coalesce(ExecutionRecord.judge_tokens, 0)
                ).label("tokens"),
                func.max(ExecutionRecord.started_at).label("last_executed_at"),
            )
            .where(*window_conditions)
            .group_by(ExecutionRecord.environment_id)
        )
    ).all()
    current_map = {row.environment_id: row for row in current_rows}

    previous_rows = (
        await db.execute(
            select(
                ExecutionRecord.environment_id.label("environment_id"),
                func.sum(measured_case).label("measured"),
                func.sum(passed_case).label("passed"),
            )
            .where(
                ExecutionRecord.started_at >= previous_since,
                ExecutionRecord.started_at < since,
                ExecutionRecord.source != ExecutionSource.SANDBOX,
            )
            .group_by(ExecutionRecord.environment_id)
        )
    ).all()
    previous_map = {row.environment_id: row for row in previous_rows}

    day_col = func.date(ExecutionRecord.started_at)
    daily_rows = (
        await db.execute(
            select(
                ExecutionRecord.environment_id.label("environment_id"),
                day_col.label("day"),
                func.count(ExecutionRecord.id).label("total"),
                func.sum(measured_case).label("measured"),
                func.sum(passed_case).label("passed"),
            )
            .where(*window_conditions)
            .group_by(ExecutionRecord.environment_id, day_col)
        )
    ).all()
    daily_map: dict[tuple[int | None, str], Any] = {
        (row.environment_id, str(row.day)): row for row in daily_rows
    }

    # 最近秩法 P95 与 _percentile 取位一致、AVG 忽略 NULL——按环境 GROUP BY
    # 下推聚合，避免把窗口内全部执行的时延行拉进内存。
    latency_rows = (
        await db.execute(
            select(
                ExecutionRecord.environment_id.label("environment_id"),
                func.percentile_disc(0.95)
                .within_group(ExecutionRecord.latency_ms)
                .label("p95_ms"),
                func.avg(ExecutionRecord.latency_ms).label("avg_ms"),
                func.avg(ExecutionRecord.ttft_ms).label("avg_ttft_ms"),
            )
            .where(*window_conditions)
            .group_by(ExecutionRecord.environment_id)
        )
    ).all()
    latency_map: dict[int | None, Any] = {row.environment_id: row for row in latency_rows}

    case_rows = (
        await db.execute(
            select(
                ExecutionRecord.environment_id.label("environment_id"),
                ExecutionRecord.case_id,
                func.sum(case((ExecutionRecord.pass_flag.is_(True), 1), else_=0)).label(
                    "passed"
                ),
                func.sum(case((ExecutionRecord.pass_flag.is_(False), 1), else_=0)).label(
                    "failed"
                ),
            )
            .where(
                *window_conditions,
                ExecutionRecord.pass_flag.is_not(None),
                finished_condition,
            )
            .group_by(ExecutionRecord.environment_id, ExecutionRecord.case_id)
        )
    ).all()
    case_stats: dict[int | None, dict[str, int]] = {}
    for row in case_rows:
        stats = case_stats.setdefault(
            row.environment_id,
            {"total": 0, "passed": 0, "flaky": 0},
        )
        stats["total"] += 1
        if int(row.passed or 0) > 0:
            stats["passed"] += 1
        if int(row.passed or 0) > 0 and int(row.failed or 0) > 0:
            stats["flaky"] += 1

    reason_rows = (
        await db.execute(
            select(
                ExecutionRecord.environment_id.label("environment_id"),
                ExecutionRecord.status.label("status"),
                func.count(ExecutionRecord.id).label("count"),
            )
            .where(
                *window_conditions,
                ExecutionRecord.pass_flag.is_(False),
                finished_condition,
            )
            .group_by(ExecutionRecord.environment_id, ExecutionRecord.status)
            .order_by(func.count(ExecutionRecord.id).desc())
        )
    ).all()
    reason_map: dict[int | None, list[ExecutionFailureReason]] = {}
    for row in reason_rows:
        reason_map.setdefault(row.environment_id, []).append(
            ExecutionFailureReason(status=str(row.status), count=int(row.count or 0))
        )

    metrics: list[ExecutionEnvironmentMetric] = []

    def build_metric(
        environment_id: int | None,
        code: str,
        name: str,
        is_active: bool,
        last_health_status: str | None = None,
        last_health_latency_ms: float | None = None,
        last_health_at: datetime | None = None,
    ) -> ExecutionEnvironmentMetric:
        current = current_map.get(environment_id)
        measured = int(current.measured or 0) if current else 0
        passed = int(current.passed or 0) if current else 0
        total = int(current.total or 0) if current else 0
        previous = previous_map.get(environment_id)
        previous_measured = int(previous.measured or 0) if previous else 0
        previous_passed = int(previous.passed or 0) if previous else 0

        daily: list[ExecutionDailyPoint] = []
        rates: list[float] = []
        for offset in range(days):
            day = first_day + timedelta(days=offset)
            key = day.isoformat()
            item = daily_map.get((environment_id, key))
            day_measured = int(item.measured or 0) if item else 0
            day_passed = int(item.passed or 0) if item else 0
            rate = round(day_passed / day_measured * 100, 2) if day_measured else None
            if rate is not None:
                rates.append(rate)
            daily.append(
                ExecutionDailyPoint(
                    date=key,
                    total=int(item.total or 0) if item else 0,
                    measured=day_measured,
                    passed=day_passed,
                    pass_rate=rate,
                )
            )

        volatility: float | None = None
        if len(rates) >= 2:
            mean = sum(rates) / len(rates)
            variance = sum((rate - mean) ** 2 for rate in rates) / len(rates)
            volatility = round(math.sqrt(variance), 1)

        stats = case_stats.get(environment_id)
        case_total = int(stats["total"]) if stats else 0
        case_passed = int(stats["passed"]) if stats else 0
        flaky = int(stats["flaky"]) if stats else 0
        latency_stats = latency_map.get(environment_id)
        error_total = int(current.error_total or 0) if current else 0
        turns = float(current.avg_turns) if current and current.avg_turns is not None else None
        score = float(current.avg_score) if current and current.avg_score is not None else None

        return ExecutionEnvironmentMetric(
            environment_id=environment_id,
            code=code,
            name=name,
            is_active=is_active,
            last_health_status=last_health_status,
            last_health_latency_ms=last_health_latency_ms,
            last_health_at=last_health_at,
            last_executed_at=current.last_executed_at if current else None,
            total=total,
            measured=measured,
            passed=passed,
            failed=int(current.failed or 0) if current else 0,
            pass_rate=round(passed / measured * 100, 2) if measured else None,
            previous_pass_rate=(
                round(previous_passed / previous_measured * 100, 2)
                if previous_measured
                else None
            ),
            case_total=case_total,
            case_passed=case_passed,
            case_pass_rate=(
                round(case_passed / case_total * 100, 2) if case_total else None
            ),
            flaky_cases=flaky,
            flaky_rate=round(flaky / case_total * 100, 2) if case_total else None,
            error_total=error_total,
            error_rate=round(error_total / total * 100, 2) if total else None,
            avg_score=round(score, 1) if score is not None else None,
            avg_turns=round(turns, 1) if turns is not None else None,
            p95_ms=(
                round(float(latency_stats.p95_ms), 1)
                if latency_stats and latency_stats.p95_ms is not None
                else None
            ),
            avg_ms=(
                round(float(latency_stats.avg_ms), 1)
                if latency_stats and latency_stats.avg_ms is not None
                else None
            ),
            avg_ttft_ms=(
                round(float(latency_stats.avg_ttft_ms), 1)
                if latency_stats and latency_stats.avg_ttft_ms is not None
                else None
            ),
            tokens=int(current.tokens or 0) if current else 0,
            volatility=volatility,
            daily=daily,
            failure_reasons=reason_map.get(environment_id, []),
        )

    for env in env_rows:
        current = current_map.get(env.id)
        # 停用且窗口内没有执行的环境不占对比位；启用环境即使无数据也保留，便于发现「还没跑」。
        if not env.is_active and (current is None or int(current.total or 0) == 0):
            continue
        metrics.append(
            build_metric(
                environment_id=int(env.id),
                code=str(env.code),
                name=str(env.name),
                is_active=bool(env.is_active),
                last_health_status=env.last_health_status,
                last_health_latency_ms=(
                    float(env.last_health_latency_ms)
                    if env.last_health_latency_ms is not None
                    else None
                ),
                last_health_at=env.last_health_at,
            )
        )

    if None in current_map:
        metrics.append(
            build_metric(environment_id=None, code="UNBOUND", name="未绑定环境", is_active=True)
        )

    metrics.sort(
        key=lambda item: (
            -item.measured,
            item.pass_rate is None,
            -(item.pass_rate or 0),
            item.name,
        )
    )
    return ExecutionEnvironmentSummary(days=days, since=since, environments=metrics)


async def _load_execution_detail(
    db: AsyncSession, execution_id: int
) -> ExecutionDetail:
    record = (
        await db.execute(
            select(ExecutionRecord)
            .options(
                selectinload(ExecutionRecord.turns), selectinload(ExecutionRecord.judges)
            )
            .where(ExecutionRecord.id == execution_id)
        )
    ).scalar_one_or_none()
    if record is None:
        raise NotFoundError("执行记录不存在")
    task_name = await db.scalar(
        select(BatchTask.name).where(BatchTask.id == record.task_id)
    ) if record.task_id else None
    # 只需要 code/name/owner；避免整行加载 TestCase 的大列。
    case_code = case_name = owner = None
    if record.case_id:
        case_row = (
            await db.execute(
                select(TestCase.code, TestCase.name, TestCase.owner).where(
                    TestCase.id == record.case_id
                )
            )
        ).one_or_none()
        if case_row is not None:
            case_code, case_name, owner = case_row
    return await build_execution_detail(
        db,
        record,
        task_name=task_name,
        case_code=case_code,
        case_name=case_name,
        owner=owner,
    )


@router.get("/{execution_id}", response_model=ExecutionDetail, summary="执行全链路详情")
async def get_execution(
    execution_id: int, db: AsyncSession = Depends(get_db)
) -> ExecutionDetail:
    return await _load_execution_detail(db, execution_id)


#: 手工重拉冷却（P2-3：改由 control_store 有界固定窗口限流，进程内字典已移除）。
_TELEMETRY_REFRESH_LIMIT = 1


@router.post(
    "/{execution_id}/telemetry/refresh",
    response_model=TelemetryRefreshResult,
    summary="手工重拉外部调用链",
    dependencies=[
        Depends(
            require_any(
                PermissionCode.EXECUTION_RETRY.value,
                PermissionCode.EXECUTION_ANNOTATE.value,
            )
        )
    ],
)
async def refresh_execution_telemetry(
    execution_id: int,
    db: AsyncSession = Depends(get_db),
) -> TelemetryRefreshResult:
    record = await db.get(ExecutionRecord, execution_id)
    if record is None:
        raise NotFoundError("执行记录不存在")
    if str(record.status) in {"QUEUED", "RUNNING"}:
        raise ConflictError("执行尚未结束，请等待执行完成后再重拉外部调用链")
    # P2-3：校验执行所属环境仍绑定可用底座，避免无效重拉反复入队空转。
    env = (
        await db.get(Environment, record.environment_id)
        if record.environment_id
        else None
    )
    if env is None or env.telemetry_provider_id is None:
        raise ConflictError("执行所属环境未绑定外部调用链底座，无法重拉")
    provider = await db.scalar(
        select(TelemetryProvider).where(
            TelemetryProvider.id == int(env.telemetry_provider_id),
            TelemetryProvider.is_active.is_(True),
            TelemetryProvider.deprecated_at.is_(None),
        )
    )
    if provider is None:
        raise ConflictError("执行所属环境绑定的底座已停用或弃用，无法重拉")
    # D5-02 / D5-03：重拉会把记录重新推回阶段 B 并再次写盘——动态密钥旁路文件已随
    # 上次收敛删除、或冷盘 Trace 已被保留期清理时，必须拒绝而不是写出未脱敏 / 孤儿文件。
    from agent_eval.services.telemetry.refresh_guard import telemetry_refresh_block_reason

    block_reason = await telemetry_refresh_block_reason(
        project_id=int(record.project_id or current_project_id() or 0),
        trace_ref=record.trace_blob_ref,
        domain_code=current_domain_code_var.get(),
        stage=current_project_stage_var.get(),
        telemetry_status=(
            str(record.telemetry_status) if record.telemetry_status is not None else None
        ),
    )
    if block_reason is not None:
        raise ConflictError(block_reason)
    cooldown = max(1, math.ceil(float(settings.telemetry_refresh_cooldown_seconds)))
    allowed = await control_store.consume_rate_limit(
        "execution:telemetry_refresh",
        f"{current_project_id()}:{execution_id}",
        limit=_TELEMETRY_REFRESH_LIMIT,
        window_seconds=cooldown,
    )
    if not allowed:
        raise ConflictError("重拉调用链过于频繁，请稍后再试")
    holder = build_holder(
        f"telemetry:refresh:{current_project_id()}", execution_id, 0
    )
    async with provider_slot(
        int(provider.id),
        max(1, int(getattr(provider, "max_concurrency", 20) or 20)),
        holder,
        timeout_seconds=float(settings.telemetry_async_timeout_seconds),
        wait_seconds=2.0,
    ) as acquired:
        if not acquired:
            raise HTTPException(
                status_code=429,
                detail="外部底座并发已满，请稍后重试手工重拉",
            )
        if str(record.telemetry_status or "").upper() == "FAILED":
            # P2-3：手工重拉 FAILED 记录时重置退避计数，使其完整重跑退避序列。
            record.telemetry_attempts = 0
        # AUDIT-019：仅配置同步轨道的底座（GENERIC_HTTP 未开 async_detail_pipeline，
        # 或环境 binding.async_enabled=false）在阶段 B 默认直接收敛 ENRICHED；手工重拉
        # 必须在冷盘重新标记 pending_sync_fallback，调度器才会真正再次请求底座并刷新 Trace。
        binding = dict(getattr(env, "telemetry_binding", None) or {})
        if record.trace_blob_ref and is_sync_only_track(provider, binding):
            await mark_pending_sync_fallback(
                project_id=int(record.project_id or current_project_id() or 0),
                execution_id=execution_id,
                task_id=record.task_id,
                trace_ref=str(record.trace_blob_ref),
                domain_code=current_domain_code_var.get(),
                stage=current_project_stage_var.get(),
            )
        record.telemetry_status = "PENDING"
        record.telemetry_next_retry_at = now()
        await db.commit()
    return TelemetryRefreshResult(
        execution_id=execution_id,
        telemetry_status=record.telemetry_status,
        telemetry_attempts=int(record.telemetry_attempts or 0),
        telemetry_next_retry_at=record.telemetry_next_retry_at,
        message="已重新排入外部调用链回填队列",
    )


@router.patch(
    "/{execution_id}/annotation",
    response_model=ExecutionDetail,
    summary="标记执行结果（问题归属 / 根因 / 说明）",
    dependencies=[
        Depends(
            require_any(
                PermissionCode.EXECUTION_ANNOTATE.value,
                PermissionCode.EXECUTION_RETRY.value,
            )
        )
    ],
)
async def annotate_execution(
    execution_id: int,
    payload: ExecutionAnnotationUpdate,
    db: AsyncSession = Depends(get_db),
    operator: str = Depends(get_current_operator),
) -> ExecutionDetail:
    """人工标记一条执行结果；三项全部留空表示清除标记。

    标记与自动判分结果并存：``root_cause`` 仍是判分器输出，人工结论写入
    ``manual_*`` 字段，避免覆盖机器结论，导出口径也更清晰。
    """
    record = await db.get(ExecutionRecord, execution_id)
    if record is None:
        raise NotFoundError("执行记录不存在")

    triage = await db.scalar(
        select(CaseTriage)
        .where(CaseTriage.execution_id == execution_id)
        .with_for_update()
    )
    changed_fields = payload.model_fields_set
    # C-01：部分 PATCH 只更新请求中出现的字段，未出现字段保留执行记录现有值，
    # 避免省略字段被静默置空并与物化 CaseTriage 分叉。
    new_issue_type = (
        (payload.manual_issue_type.value if payload.manual_issue_type else None)
        if "manual_issue_type" in changed_fields
        else record.manual_issue_type
    )
    new_root_cause = (
        payload.manual_root_cause
        if "manual_root_cause" in changed_fields
        else record.manual_root_cause
    )
    new_note = (
        payload.manual_note
        if "manual_note" in changed_fields
        else record.manual_note
    )
    has_annotation = any(
        (
            new_issue_type,
            new_root_cause,
            new_note,
        )
    )
    record.manual_issue_type = new_issue_type
    record.manual_root_cause = new_root_cause
    record.manual_note = new_note
    if has_annotation:
        record.marked_by = operator
        record.marked_at = datetime.now()
    else:
        record.marked_by = None
        record.marked_at = None
    # C-01：人工标注与已有物化分诊行保持单一事实源；仅同步本次请求中
    # 出现且实际变化的字段，并推进版本/写入时间线事件。
    if triage is not None:
        triage_changed = False
        if (
            "manual_issue_type" in changed_fields
            and triage.issue_type != new_issue_type
        ):
            triage.issue_type = new_issue_type
            triage_changed = True
        if (
            "manual_root_cause" in changed_fields
            and triage.root_cause != new_root_cause
        ):
            triage.root_cause = new_root_cause
            triage_changed = True
        if "manual_note" in changed_fields and triage.note != new_note:
            triage.note = new_note
            triage_changed = True
        if triage_changed:
            triage.version = int(triage.version or 0) + 1
            triage.updated_by = operator
            db.add(
                CaseTriageEvent(
                    project_id=triage.project_id,
                    triage_id=triage.id,
                    from_stage=triage.stage,
                    to_stage=triage.stage,
                    action="ANNOTATE_SYNC",
                    actor=operator,
                    note=triage.note,
                    created_at=datetime.now(),
                )
            )
    await db.commit()
    detail = await _load_execution_detail(db, execution_id)
    # 人工标记也是执行状态的一部分：通知已打开的执行详情页即时刷新，
    # 避免同一条执行在多个标签页 / 多人协作时显示不一致。
    await event_bus.publish_execution(
        execution_id,
        {
            "type": "annotation",
            "execution_id": execution_id,
            "status": record.status,
            "timestamp": datetime.now().isoformat(),
        },
    )
    # 批量任务详情 / 用例历史的执行行也展示标记徽标，同步推一条任务级事件。
    # 注意：不要把单条执行的 status（PASS/FAIL/ABORTED）塞到任务事件的顶层 status 字段，
    # 避免污染前端任务状态胶囊或误触发任务 WS 断连。
    if detail.task_id is not None:
        attempt_count = int(
            await db.scalar(
                select(func.count(ExecutionRecord.id)).where(
                    ExecutionRecord.task_id == detail.task_id,
                    ExecutionRecord.case_id == detail.case_id,
                )
            )
            or detail.attempt_count
            or 1
        )
        item = CaseExecutionItem(
            id=detail.id,
            task_id=detail.task_id,
            task_name=detail.task_name,
            case_id=detail.case_id,
            case_code=detail.case_code,
            case_name=detail.case_name,
            owner=detail.owner,
            source=detail.source,
            status=detail.status,
            attempt_no=detail.attempt_no,
            attempt_count=attempt_count,
            error_kind=detail.error_kind,
            pass_flag=detail.pass_flag,
            total_score=detail.total_score,
            case_version=detail.case_version,
            turns_used=detail.turns_used,
            latency_ms=detail.latency_ms,
            ttft_ms=detail.ttft_ms,
            started_at=detail.started_at,
            finished_at=detail.finished_at,
            self_check_status=(
                detail.self_check.get("status")
                if isinstance(detail.self_check, dict)
                else None
            ),
            manual_issue_type=detail.manual_issue_type,
            manual_root_cause=detail.manual_root_cause,
            marked_at=detail.marked_at,
        )
        await event_bus.publish(
            detail.task_id,
            {
                "type": "execution_annotation",
                "task_id": detail.task_id,
                "execution": item.model_dump(mode="json"),
                "timestamp": datetime.now().isoformat(),
            },
            project_id=record.project_id,
        )
    return detail


@router.get("/{execution_id}/raw", summary="原始请求/响应报文")
async def get_execution_raw(
    execution_id: int, db: AsyncSession = Depends(get_db)
) -> dict[str, Any]:
    record = (
        await db.execute(
            select(ExecutionRecord)
            .options(selectinload(ExecutionRecord.turns))
            .where(ExecutionRecord.id == execution_id)
        )
    ).scalar_one_or_none()
    if record is None:
        raise NotFoundError("执行记录不存在")
    await hydrate_execution_detail(db, record, record.turns)
    judge_prompts_by_turn = {
        int(judge.turn_index): judge.judge_prompt
        for judge in record.judges
        if judge.turn_index is not None and judge.judge_prompt
    }
    return {
        "execution_id": record.id,
        "trace_uid": record.trace_uid,
        "trace_expired": bool(getattr(record, "trace_expired", False)),
        "case_snapshot": record.case_snapshot or {},
        "turns": [
            {
                "turn": turn.turn_index,
                "request": turn.request_payload,
                "response": turn.response_raw,
                "judge_prompt": judge_prompts_by_turn.get(int(turn.turn_index)),
            }
            for turn in record.turns
        ],
        "judges": [
            {
                "model": judge.model_name,
                "prompt": judge.judge_prompt,
                "turn_index": judge.turn_index,
            }
            for judge in record.judges
        ],
    }
