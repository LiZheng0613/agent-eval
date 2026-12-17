"""事实级统计与数据集概览（只读）。"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timedelta
from typing import Any, Literal

from fastapi import APIRouter, Depends, Query
from sqlalchemy import case, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from agent_eval.core.authz import get_current_project, require_module_access
from agent_eval.core.cache import read_cache
from agent_eval.core.config import settings
from agent_eval.core.schedule_time import normalize_local
from agent_eval.db.session import current_project_id, get_db
from agent_eval.models.enums import ExecutionSource
from agent_eval.models.execution import ExecutionRecord
from agent_eval.models.gold_query import FactResult
from agent_eval.models.test_case import TestCase
from agent_eval.schemas.batch_failure import BatchFailureAnalyticsOut
from agent_eval.schemas.dashboard import ProjectOwnerAnalysisProgress
from agent_eval.schemas.ops import DatasetStatItem, FactStatItem, FactStatsOverview
from agent_eval.services.analysis_progress import compute_analysis_progress
from agent_eval.services.batch_failure import compute_batch_failure_analytics
from agent_eval.services.engine.state_machine import EXECUTION_FINISHED_STATUSES

router = APIRouter(
    prefix="/stats",
    tags=["统计"],
    dependencies=[Depends(get_current_project), Depends(require_module_access("stats:read", ("stats:read",)))],
)


def _window_start(since: datetime | None, all_time: bool) -> datetime | None:
    """默认时间窗：未显式指定起点且未要求全史时，统计近 N 天（可配置）。

    ``since`` 可能由前端 ``toISOString()`` 传入（带 UTC 时区），而库内业务时间列是
    ``TIMESTAMP WITHOUT TIME ZONE`` 的服务器本地时间，比较前需统一为 naive。
    """
    if since is not None or all_time:
        return normalize_local(since)
    return datetime.now() - timedelta(days=settings.stats_default_window_days)


def _rate(passed: int, total: int) -> float:
    return round(passed / total * 100, 2) if total else 0.0


def _minute(value: datetime | None) -> str:
    """动态时间窗按分钟截断，提升缓存命中率。"""
    if value is None:
        return ""
    return value.replace(second=0, microsecond=0).isoformat()


async def _stats_cache_key(endpoint: str, **params: Any) -> str | None:
    pid = current_project_id()
    if pid is None or not settings.cache_enabled:
        return None
    epoch = await read_cache.get_epoch("stats_p", pid)
    digest = hashlib.sha256(
        json.dumps(params, sort_keys=True, default=str).encode("utf-8")
    ).hexdigest()[:16]
    return f"cache:stats:p{pid}:v{epoch}:{endpoint}:{digest}"


def _fact_rows(stmt_rows: list[Any]) -> list[FactStatItem]:
    items = [
        FactStatItem(
            fact_id=str(row.fact_id),
            label=row.label,
            total=int(row.total or 0),
            passed=int(row.passed or 0),
            pass_rate=_rate(int(row.passed or 0), int(row.total or 0)),
            last_run_at=row.last_run_at,
        )
        for row in stmt_rows
    ]
    items.sort(key=lambda item: (item.pass_rate, -item.total))
    return items


@router.get("/facts", response_model=list[FactStatItem], summary="事实级通过率")
async def fact_stats(
    case_id: int | None = None,
    since: datetime | None = None,
    until: datetime | None = None,
    all_time: bool = Query(
        default=False, description="忽略默认时间窗，统计全部历史"
    ),
    limit: int = Query(
        default=200, ge=1, le=1000, description="最多返回的事实条数（P3-08）"
    ),
    min_total: int = Query(
        default=0, ge=0, description="仅返回累计出现次数不少于该值的事实"
    ),
    db: AsyncSession = Depends(get_db),
) -> list[FactStatItem]:
    conditions = [
        # 草稿试跑（SANDBOX）只是调试实验，不纳入事实通过率统计
        ExecutionRecord.source != ExecutionSource.SANDBOX
    ]
    if case_id:
        conditions.append(ExecutionRecord.case_id == case_id)
    since = _window_start(since, all_time)
    until = normalize_local(until)
    if since:
        conditions.append(FactResult.created_at >= since)
    if until:
        conditions.append(FactResult.created_at <= until)
    total_expr = func.count(FactResult.id).label("total")

    async def _load() -> list[dict[str, Any]]:
        stmt = (
            select(
                FactResult.fact_id.label("fact_id"),
                FactResult.label.label("label"),
                total_expr,
                func.sum(case((FactResult.passed.is_(True), 1), else_=0)).label("passed"),
                func.max(FactResult.created_at).label("last_run_at"),
            )
            .join(ExecutionRecord, ExecutionRecord.id == FactResult.execution_id)
            .where(*conditions)
            .group_by(FactResult.fact_id, FactResult.label)
            .having(total_expr >= min_total)
            # 先按通过率升序取最薄弱的 limit 条，再在 Python 内按 (pass_rate, -total) 精排
            .order_by(
                func.sum(case((FactResult.passed.is_(True), 1), else_=0))
                * 1.0
                / func.count(FactResult.id),
                func.count(FactResult.id).desc(),
            )
            .limit(limit)
        )
        rows = (await db.execute(stmt)).all()
        return [item.model_dump(mode="json") for item in _fact_rows(list(rows))]

    cache_key = await _stats_cache_key(
        "facts",
        case_id=case_id,
        since=_minute(since),
        until=_minute(until),
        all_time=all_time,
        limit=limit,
        min_total=min_total,
    )
    if cache_key is None:
        payload = await _load()
    else:
        payload = await read_cache.get_or_load(
            cache_key,
            _load,
            ttl=settings.cache_stats_ttl_seconds,
            singleflight=True,
            domain="stats",
        )
    return [FactStatItem.model_validate(item) for item in payload]


@router.get("/overview", response_model=FactStatsOverview, summary="契约执行与事实总览")
async def stats_overview(
    since: datetime | None = None,
    until: datetime | None = None,
    all_time: bool = Query(
        default=False, description="忽略默认时间窗，统计全部历史"
    ),
    db: AsyncSession = Depends(get_db),
) -> FactStatsOverview:
    window = _window_start(since, all_time)
    until = normalize_local(until)
    cache_key = await _stats_cache_key(
        "overview",
        since=_minute(since),
        until=_minute(until),
        all_time=all_time,
        window=_minute(window),
    )
    if cache_key is not None:
        cached = await read_cache.get_json(cache_key, domain="stats")
        if isinstance(cached, dict):
            return FactStatsOverview.model_validate(cached)
    exec_conditions = [
        ExecutionRecord.grading_mode == "ANSWER_CONTRACT",
        ExecutionRecord.source != ExecutionSource.SANDBOX,
        # AUDIT-022 / D4-02：分母统一为 EXECUTION_FINISHED_STATUSES（不含 ABORTED），
        # 与 /executions/pass-rate、TaskMetrics、多轮报表口径一致。
        ExecutionRecord.status.in_(EXECUTION_FINISHED_STATUSES),
    ]
    if window:
        # ExecutionRecord 的业务时间列是 started_at（带索引 ix_execution_started）
        exec_conditions.append(ExecutionRecord.started_at >= window)
    if until:
        exec_conditions.append(ExecutionRecord.started_at <= until)
    exec_row = (
        await db.execute(
            select(
                func.count(ExecutionRecord.id).label("total"),
                func.sum(case((ExecutionRecord.pass_flag.is_(True), 1), else_=0)).label(
                    "passed"
                ),
                func.sum(case((ExecutionRecord.lucky_pass.is_(True), 1), else_=0)).label(
                    "lucky"
                ),
                func.avg(ExecutionRecord.total_score).label("avg_score"),
            ).where(*exec_conditions)
        )
    ).one()
    fact_conditions = [
        # 沙盒试跑不进入事实统计口径（与 fact_stats / 执行总览保持一致）。
        ExecutionRecord.source != ExecutionSource.SANDBOX
    ]
    if window:
        fact_conditions.append(FactResult.created_at >= window)
    if until:
        fact_conditions.append(FactResult.created_at <= until)
    fact_row = (
        await db.execute(
            select(
                func.count(FactResult.id).label("total"),
                func.sum(case((FactResult.passed.is_(True), 1), else_=0)).label("passed"),
            )
            .join(ExecutionRecord, ExecutionRecord.id == FactResult.execution_id)
            .where(*fact_conditions)
        )
    ).one()

    # Top 失败事实直接在数据库完成「未全通过」过滤 + 通过率排序 + Top5，
    # 不把时间窗内全部事实分组拉回 Python 再排序。
    passed_expr = func.sum(case((FactResult.passed.is_(True), 1), else_=0))
    total_expr = func.count(FactResult.id)
    top_failed_rows = (
        await db.execute(
            select(
                FactResult.fact_id.label("fact_id"),
                FactResult.label.label("label"),
                total_expr.label("total"),
                passed_expr.label("passed"),
                func.max(FactResult.created_at).label("last_run_at"),
            )
            .join(ExecutionRecord, ExecutionRecord.id == FactResult.execution_id)
            .where(*fact_conditions)
            .group_by(FactResult.fact_id, FactResult.label)
            .having(passed_expr < total_expr)
            .order_by((passed_expr * 1.0 / total_expr).asc(), total_expr.desc())
            .limit(5)
        )
    ).all()
    top_failed = _fact_rows(list(top_failed_rows))

    execution_total = int(exec_row.total or 0)
    passed = int(exec_row.passed or 0)
    fact_total = int(fact_row.total or 0)
    fact_passed = int(fact_row.passed or 0)
    result = FactStatsOverview(
        execution_total=execution_total,
        passed=passed,
        pass_rate=_rate(passed, execution_total),
        lucky_pass=int(exec_row.lucky or 0),
        avg_score=round(float(exec_row.avg_score or 0.0), 2),
        fact_total=fact_total,
        fact_passed=fact_passed,
        fact_pass_rate=_rate(fact_passed, fact_total),
        top_failed=top_failed,
    )
    if cache_key is not None:
        await read_cache.set_json(
            cache_key,
            result.model_dump(mode="json"),
            ttl=settings.cache_stats_ttl_seconds,
        )
    return result


@router.get(
    "/batch-failures",
    response_model=BatchFailureAnalyticsOut,
    summary="跨批量任务失败聚合分析",
)
async def batch_failure_analytics(
    range: Literal["24h", "7d", "30d"] = Query(
        default="24h", description="统计时间范围"
    ),
    environment_id: int | None = Query(
        default=None,
        ge=0,
        description="按执行环境筛选；0 表示未绑定环境（UNBOUND）",
    ),
    issue_type: str | None = Query(
        default=None, description="按问题归属筛选，多个用逗号分隔"
    ),
    keyword: str | None = Query(default=None, description="失败特征/用例/任务关键词"),
    db: AsyncSession = Depends(get_db),
) -> BatchFailureAnalyticsOut:
    issue_types = [
        item.strip() for item in (issue_type or "").split(",") if item.strip()
    ]
    keyword_value = (keyword or "").strip() or None

    async def _load() -> dict[str, Any]:
        result = await compute_batch_failure_analytics(
            db,
            range_key=range,
            environment_id=environment_id,
            issue_types=issue_types,
            keyword=keyword_value,
        )
        return result.model_dump(mode="json")

    cache_key = await _stats_cache_key(
        "batch_failures",
        range=range,
        environment_id=environment_id,
        issue_types=sorted(issue_types),
        keyword=keyword_value,
    )
    if cache_key is None:
        payload = await _load()
    else:
        payload = await read_cache.get_or_load(
            cache_key,
            _load,
            ttl=settings.cache_stats_ttl_seconds,
            singleflight=True,
            domain="stats",
        )
    return BatchFailureAnalyticsOut.model_validate(payload)


@router.get("/datasets", response_model=list[DatasetStatItem], summary="数据集分布")
async def dataset_stats(db: AsyncSession = Depends(get_db)) -> list[DatasetStatItem]:
    async def _load() -> list[dict[str, Any]]:
        rows = (
            await db.execute(
                select(
                    TestCase.dataset_version,
                    TestCase.grading_mode,
                    TestCase.review_status,
                    func.count(TestCase.id).label("total"),
                )
                .where(TestCase.deleted_at.is_(None))
                .group_by(
                    TestCase.dataset_version,
                    TestCase.grading_mode,
                    TestCase.review_status,
                )
                .order_by(TestCase.dataset_version.desc().nullslast())
            )
        ).all()
        return [
            DatasetStatItem(
                dataset_version=row.dataset_version,
                grading_mode=row.grading_mode,
                review_status=row.review_status,
                total=int(row.total or 0),
            ).model_dump(mode="json")
            for row in rows
        ]

    cache_key = await _stats_cache_key("datasets")
    if cache_key is None:
        payload = await _load()
    else:
        payload = await read_cache.get_or_load(
            cache_key,
            _load,
            ttl=settings.cache_stats_ttl_seconds,
            singleflight=True,
            domain="stats",
        )
    return [DatasetStatItem.model_validate(item) for item in payload]


@router.get(
    "/owner-analysis",
    response_model=ProjectOwnerAnalysisProgress,
    summary="失败用例责任人分析进度",
)
async def owner_analysis_progress(
    days: int = Query(default=30, ge=1, le=90, description="统计最近 N 天"),
    db: AsyncSession = Depends(get_db),
) -> ProjectOwnerAnalysisProgress:
    """项目大盘：按用例责任人汇总最近 N 天的失败用例分析进度。

    口径与批量任务详情一致：同一任务内同一用例只取最新一次执行，
    只统计失败终态，排除沙盒试跑；人工标记任一字段非空即视为已分析。
    """
    since = datetime.now() - timedelta(days=days)

    async def _load() -> dict[str, Any]:
        progress = await compute_analysis_progress(db, since=since)
        return ProjectOwnerAnalysisProgress(days=days, **progress.to_dict()).model_dump(
            mode="json"
        )

    cache_key = await _stats_cache_key("owner_analysis", days=days)
    if cache_key is None:
        payload = await _load()
    else:
        payload = await read_cache.get_or_load(
            cache_key,
            _load,
            ttl=settings.cache_stats_ttl_seconds,
            singleflight=True,
            domain="stats",
        )
    return ProjectOwnerAnalysisProgress.model_validate(payload)
