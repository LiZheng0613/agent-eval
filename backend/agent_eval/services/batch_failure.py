"""测试大盘：跨批量任务失败聚合分析。

口径：
- 失败执行：FAIL / ERROR / MAX_TURNS_EXCEEDED / REPETITION_ABORT；
- 只统计批量任务（task_id 非空），排除沙盒试跑；
- 问题归属优先取人工标记，其次处理记录，最后 UNKNOWN；
- 聚类按「问题归属 + 首个用例标签 + error_kind/status」聚合；
- 处理压力来自 case_triage，未建立处理记录的失败视为待分派。
"""

from __future__ import annotations

from collections import defaultdict
from datetime import datetime, timedelta

from sqlalchemy import and_, cast, func, or_, select
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncSession

from agent_eval.core.search import json_array_keyword_condition, keyword_condition
from agent_eval.db.base import now
from agent_eval.models.case_triage import CaseTriage
from agent_eval.models.enums import ExecutionSource, ExecutionStatus
from agent_eval.models.environment import Environment
from agent_eval.models.execution import ExecutionRecord
from agent_eval.models.task import BatchTask
from agent_eval.models.test_case import TestCase
from agent_eval.schemas.batch_failure import (
    BatchFailureAnalyticsOut,
    BatchFailureCaseSample,
    BatchFailureCluster,
    BatchFailureCompositionItem,
    BatchFailureDeltas,
    BatchFailureEnvironmentOption,
    BatchFailureNewVsRecurring,
    BatchFailureOwner,
    BatchFailureSummary,
    BatchFailureTask,
    BatchFailureTrendPoint,
)
from agent_eval.services.engine.state_machine import EXECUTION_FINISHED_STATUSES

FAILURE_STATUSES = (
    ExecutionStatus.FAIL.value,
    ExecutionStatus.ERROR.value,
    ExecutionStatus.MAX_TURNS_EXCEEDED.value,
    ExecutionStatus.REPETITION_ABORT.value,
)
# D4-02：失败率分母与 /stats/overview、/executions/pass-rate 同口径——仅已判定终态
# （EXECUTION_FINISHED_STATUSES，不含人工 / 系统终止的 ABORTED）。
TERMINAL_STATUSES = tuple(EXECUTION_FINISHED_STATUSES)
OPEN_STAGES = ("UNASSIGNED", "IN_PROGRESS", "PENDING_VERIFY")
#: R2-D14：未绑定执行环境的筛选哨兵（接口 environment_id=0）。
UNBOUND_ENVIRONMENT_ID = 0
UNBOUND_ENVIRONMENT_NAME = "未绑定环境"

_RANGE_CONFIG: dict[str, tuple[timedelta, str, int]] = {
    "24h": (timedelta(hours=24), "hour", 2),
    "7d": (timedelta(days=7), "day", 1),
    "30d": (timedelta(days=30), "day", 1),
}


def _pct_change(current: float, previous: float) -> float:
    if previous <= 0:
        return 100.0 if current > 0 else 0.0
    return round((current - previous) / previous * 100, 1)


def _issue_label(value: str) -> str:
    return {
        "SYSTEM": "系统问题",
        "ENVIRONMENT": "环境问题",
        "DATA": "数据问题",
        "PROMPT": "Prompt 问题",
        "CASE": "用例问题",
        "UNKNOWN": "待定位",
    }.get(value, value)


def _terminal_cte(
    *,
    since: datetime,
    until: datetime,
    environment_id: int | None,
    issue_types: list[str],
    keyword: str | None,
):
    issue_expr = func.coalesce(
        ExecutionRecord.manual_issue_type, CaseTriage.issue_type, "UNKNOWN"
    )
    tag_expr = func.nullif(
        func.jsonb_extract_path_text(cast(TestCase.tags, JSONB), "0"), ""
    )
    assignee_expr = func.coalesce(CaseTriage.assignee, TestCase.owner)
    error_code_expr = func.coalesce(ExecutionRecord.error_kind, ExecutionRecord.status)
    base = (
        select(
            ExecutionRecord.id.label("execution_id"),
            ExecutionRecord.task_id.label("task_id"),
            ExecutionRecord.case_id.label("case_id"),
            ExecutionRecord.status.label("status"),
            ExecutionRecord.finished_at.label("finished_at"),
            ExecutionRecord.error_kind.label("error_kind"),
            ExecutionRecord.manual_issue_type.label("manual_issue_type"),
            issue_expr.label("issue_type"),
            tag_expr.label("tag"),
            error_code_expr.label("error_code"),
            assignee_expr.label("assignee"),
            CaseTriage.stage.label("stage"),
            CaseTriage.due_at.label("due_at"),
            CaseTriage.closed_at.label("closed_at"),
            TestCase.code.label("case_code"),
            TestCase.name.label("case_name"),
            TestCase.owner.label("case_owner"),
            BatchTask.code.label("task_code"),
            BatchTask.name.label("task_name"),
            BatchTask.status.label("task_status"),
            BatchTask.created_by.label("task_owner"),
            # R2-A33：环境归属取实际执行环境，不使用任务级模板环境。
            ExecutionRecord.environment_id.label("environment_id"),
            Environment.name.label("environment_name"),
            ExecutionRecord.status.in_(FAILURE_STATUSES).label("is_failure"),
        )
        .join(BatchTask, BatchTask.id == ExecutionRecord.task_id)
        .join(TestCase, TestCase.id == ExecutionRecord.case_id)
        .outerjoin(CaseTriage, CaseTriage.execution_id == ExecutionRecord.id)
        .outerjoin(Environment, Environment.id == ExecutionRecord.environment_id)
        .where(
            ExecutionRecord.task_id.is_not(None),
            ExecutionRecord.status.in_(TERMINAL_STATUSES),
            ExecutionRecord.source != ExecutionSource.SANDBOX.value,
            ExecutionRecord.finished_at.is_not(None),
            ExecutionRecord.finished_at >= since,
            ExecutionRecord.finished_at <= until,
        )
    )
    if environment_id == UNBOUND_ENVIRONMENT_ID:
        base = base.where(ExecutionRecord.environment_id.is_(None))
    elif environment_id is not None:
        base = base.where(ExecutionRecord.environment_id == environment_id)
    if issue_types:
        base = base.where(issue_expr.in_(issue_types))
    if keyword:
        keyword_parts = [
            part
            for part in (
                keyword_condition(
                    (
                        ExecutionRecord.error_kind,
                        ExecutionRecord.error_message,
                        TestCase.code,
                        TestCase.name,
                        TestCase.owner,
                        BatchTask.code,
                        BatchTask.name,
                    ),
                    keyword,
                ),
                json_array_keyword_condition(TestCase.tags, keyword),
            )
            if part is not None
        ]
        if keyword_parts:
            base = base.where(or_(*keyword_parts))
    return base.cte("batch_failure_base")


async def _summary_values(
    db: AsyncSession,
    *,
    since: datetime,
    until: datetime,
    environment_id: int | None,
    issue_types: list[str],
    keyword: str | None,
) -> dict[str, float]:
    base = _terminal_cte(
        since=since,
        until=until,
        environment_id=environment_id,
        issue_types=issue_types,
        keyword=keyword,
    )
    failure = base.c.is_failure.is_(True)
    denom_base = base
    if issue_types:
        # 问题归属只标注在失败执行上；失败率分母仍应包含同环境/关键词下的全部终态执行。
        denom_base = _terminal_cte(
            since=since,
            until=until,
            environment_id=environment_id,
            issue_types=[],
            keyword=keyword,
        )
    executions = int(
        (await db.execute(select(func.count()).select_from(denom_base))).scalar_one() or 0
    )
    open_case = or_(base.c.stage.is_(None), base.c.stage.in_(OPEN_STAGES))
    unassigned_case = or_(base.c.stage.is_(None), base.c.assignee.is_(None))
    row = (
        await db.execute(
            select(
                func.count(base.c.execution_id).filter(failure).label("failures"),
                func.count(func.distinct(base.c.case_id)).filter(failure).label("cases"),
                func.count(func.distinct(base.c.task_id)).filter(failure).label("tasks"),
                func.count(func.distinct(base.c.case_id))
                .filter(and_(failure, open_case))
                .label("pending"),
                func.count(func.distinct(base.c.case_id))
                .filter(and_(failure, unassigned_case))
                .label("unassigned"),
            ).select_from(base)
        )
    ).one()
    recurring_sub = (
        select(base.c.case_id)
        .where(failure)
        .group_by(base.c.case_id)
        .having(func.count() >= 2)
        .subquery()
    )
    recurring = int(
        (await db.execute(select(func.count()).select_from(recurring_sub))).scalar_one()
        or 0
    )
    mttr = (
        await db.execute(
            select(
                func.avg(
                    func.extract("epoch", base.c.closed_at - base.c.finished_at)
                )
            ).where(
                failure,
                base.c.stage == "DONE",
                base.c.closed_at.is_not(None),
            )
        )
    ).scalar_one()
    failures = int(row.failures or 0)
    return {
        "failures": float(failures),
        "cases": float(int(row.cases or 0)),
        "tasks": float(int(row.tasks or 0)),
        "failure_rate": round(failures / executions * 100, 2) if executions else 0.0,
        "pending": float(int(row.pending or 0)),
        "unassigned": float(int(row.unassigned or 0)),
        "recurring": float(recurring),
        "mttr_hours": round(float(mttr) / 3600, 1) if mttr is not None else None,
    }


def _bucket_starts(since: datetime, until: datetime, unit: str, size: int) -> list[datetime]:
    if unit == "hour":
        start = since.replace(minute=0, second=0, microsecond=0)
        start = start.replace(hour=start.hour - start.hour % size)
        step = timedelta(hours=size)
    else:
        start = since.replace(hour=0, minute=0, second=0, microsecond=0)
        step = timedelta(days=size)
    buckets: list[datetime] = []
    cursor = start
    while cursor <= until:
        buckets.append(cursor)
        cursor += step
    return buckets


def _bucket_key(value: datetime, unit: str, size: int) -> datetime:
    if unit == "hour":
        return value.replace(
            hour=value.hour - value.hour % size, minute=0, second=0, microsecond=0
        )
    return value.replace(hour=0, minute=0, second=0, microsecond=0)


def _bucket_label(value: datetime, unit: str) -> str:
    return value.strftime("%H:%M" if unit == "hour" else "%m-%d")


async def compute_batch_failure_analytics(
    db: AsyncSession,
    *,
    range_key: str,
    environment_id: int | None = None,
    issue_types: list[str] | None = None,
    keyword: str | None = None,
) -> BatchFailureAnalyticsOut:
    until = now()
    delta, unit, size = _RANGE_CONFIG.get(range_key, _RANGE_CONFIG["24h"])
    since = until - delta
    issue_types = [item for item in (issue_types or []) if item]
    base = _terminal_cte(
        since=since,
        until=until,
        environment_id=environment_id,
        issue_types=issue_types,
        keyword=keyword,
    )
    execution_base = base
    if issue_types:
        execution_base = _terminal_cte(
            since=since,
            until=until,
            environment_id=environment_id,
            issue_types=[],
            keyword=keyword,
        )
    failure = base.c.is_failure.is_(True)

    summary_values = await _summary_values(
        db,
        since=since,
        until=until,
        environment_id=environment_id,
        issue_types=issue_types,
        keyword=keyword,
    )
    previous_until = since
    previous_since = since - (until - since)
    previous_values = await _summary_values(
        db,
        since=previous_since,
        until=previous_until,
        environment_id=environment_id,
        issue_types=issue_types,
        keyword=keyword,
    )
    summary = BatchFailureSummary(
        failures=int(summary_values["failures"]),
        cases=int(summary_values["cases"]),
        tasks=int(summary_values["tasks"]),
        failure_rate=summary_values["failure_rate"],
        pending=int(summary_values["pending"]),
        unassigned=int(summary_values["unassigned"]),
        recurring=int(summary_values["recurring"]),
        mttr_hours=summary_values["mttr_hours"],
        deltas=BatchFailureDeltas(
            failures=_pct_change(summary_values["failures"], previous_values["failures"]),
            cases=_pct_change(summary_values["cases"], previous_values["cases"]),
            tasks=summary_values["tasks"] - previous_values["tasks"],
            failure_rate=round(
                summary_values["failure_rate"] - previous_values["failure_rate"], 1
            ),
            pending=summary_values["pending"] - previous_values["pending"],
            recurring=summary_values["recurring"] - previous_values["recurring"],
        ),
    )
    new_vs_recurring = BatchFailureNewVsRecurring(
        new=max(0, summary.cases - summary.recurring),
        recurring=summary.recurring,
    )

    comp_base = base
    if issue_types:
        # 图例需要保留全部问题归属的计数，便于用户切换筛选；其余面板按选择过滤。
        comp_base = _terminal_cte(
            since=since,
            until=until,
            environment_id=environment_id,
            issue_types=[],
            keyword=keyword,
        )
    comp_failure = comp_base.c.is_failure.is_(True)
    composition_rows = (
        await db.execute(
            select(comp_base.c.issue_type, func.count().label("count"))
            .where(comp_failure)
            .group_by(comp_base.c.issue_type)
            .order_by(func.count().desc())
        )
    ).all()
    composition_total = sum(int(row.count) for row in composition_rows) or 1
    composition = [
        BatchFailureCompositionItem(
            issue_type=str(row.issue_type),
            count=int(row.count),
            ratio=round(int(row.count) / composition_total, 4),
        )
        for row in composition_rows
    ]

    env_base = _terminal_cte(
        since=since,
        until=until,
        environment_id=None,
        issue_types=issue_types,
        keyword=keyword,
    )
    environment_rows = (
        await db.execute(
            select(
                env_base.c.environment_id,
                env_base.c.environment_name,
            )
            .where(env_base.c.is_failure.is_(True))
            .group_by(env_base.c.environment_id, env_base.c.environment_name)
            .order_by(
                env_base.c.environment_id.is_(None),
                env_base.c.environment_name.asc().nulls_last(),
            )
        )
    ).all()
    environments = [
        BatchFailureEnvironmentOption(
            id=(
                UNBOUND_ENVIRONMENT_ID
                if row.environment_id is None
                else int(row.environment_id)
            ),
            name=(
                UNBOUND_ENVIRONMENT_NAME
                if row.environment_id is None
                else str(row.environment_name or f"环境 #{row.environment_id}")
            ),
        )
        for row in environment_rows
    ]

    buckets = _bucket_starts(since, until, unit, size)
    bucket_expr = func.date_trunc(unit, base.c.finished_at)
    trend_failure_rows = (
        await db.execute(
            select(
                bucket_expr.label("bucket"),
                base.c.issue_type,
                func.count().label("count"),
            )
            .where(failure)
            .group_by(bucket_expr, base.c.issue_type)
            .order_by(bucket_expr)
        )
    ).all()
    exec_bucket_expr = func.date_trunc(unit, execution_base.c.finished_at)
    trend_exec_rows = (
        await db.execute(
            select(
                exec_bucket_expr.label("bucket"),
                func.count().label("count"),
            )
            .select_from(execution_base)
            .group_by(exec_bucket_expr)
            .order_by(exec_bucket_expr)
        )
    ).all()
    failure_by_bucket: dict[datetime, dict[str, int]] = defaultdict(dict)
    for row in trend_failure_rows:
        failure_by_bucket[_bucket_key(row.bucket, unit, size)][str(row.issue_type)] = int(
            row.count
        )
    exec_by_bucket = {
        _bucket_key(row.bucket, unit, size): int(row.count or 0) for row in trend_exec_rows
    }
    trend: list[BatchFailureTrendPoint] = []
    for bucket in buckets:
        by_issue = failure_by_bucket.get(bucket, {})
        failures = sum(by_issue.values())
        executions = exec_by_bucket.get(bucket, 0)
        trend.append(
            BatchFailureTrendPoint(
                label=_bucket_label(bucket, unit),
                bucket=bucket,
                failures=failures,
                executions=executions,
                failure_rate=round(failures / executions * 100, 1) if executions else 0.0,
                by_issue=by_issue,
            )
        )

    open_case = or_(base.c.stage.is_(None), base.c.stage.in_(OPEN_STAGES))
    unassigned_case = or_(base.c.stage.is_(None), base.c.assignee.is_(None))
    cluster_rows = (
        await db.execute(
            select(
                base.c.issue_type,
                base.c.tag,
                base.c.error_code,
                func.count().label("failures"),
                func.count(func.distinct(base.c.case_id)).label("cases"),
                func.count(func.distinct(base.c.task_id)).label("tasks"),
                func.count(func.distinct(base.c.case_id))
                .filter(open_case)
                .label("open"),
                func.count(func.distinct(base.c.case_id))
                .filter(unassigned_case)
                .label("unassigned"),
                func.array_agg(func.distinct(base.c.assignee)).label("owners"),
                func.min(base.c.finished_at).label("first_seen"),
                func.max(base.c.finished_at).label("last_seen"),
            )
            .where(failure)
            .group_by(base.c.issue_type, base.c.tag, base.c.error_code)
            .order_by(func.count().desc())
            .limit(12)
        )
    ).all()
    cluster_keys: dict[str, tuple[str, str | None, str | None]] = {}
    for row in cluster_rows:
        cluster_id = f"{row.issue_type}|{row.tag or ''}|{row.error_code or ''}"
        cluster_keys[cluster_id] = (
            str(row.issue_type),
            str(row.tag) if row.tag else None,
            str(row.error_code) if row.error_code else None,
        )
    cluster_trend_rows = (
        await db.execute(
            select(
                base.c.issue_type,
                base.c.tag,
                base.c.error_code,
                bucket_expr.label("bucket"),
                func.count().label("count"),
            )
            .where(failure)
            .group_by(
                base.c.issue_type,
                base.c.tag,
                base.c.error_code,
                bucket_expr,
            )
        )
    ).all()
    cluster_trends: dict[str, list[int]] = defaultdict(list)
    cluster_bucket_map: dict[str, dict[datetime, int]] = defaultdict(dict)
    for row in cluster_trend_rows:
        key = f"{row.issue_type}|{row.tag or ''}|{row.error_code or ''}"
        cluster_bucket_map[key][_bucket_key(row.bucket, unit, size)] = int(row.count)
    for key, values in cluster_bucket_map.items():
        cluster_trends[key] = [values.get(bucket, 0) for bucket in buckets[-7:]]

    sample_group = (
        select(
            base.c.issue_type,
            base.c.tag,
            base.c.error_code,
            base.c.case_id,
            func.max(base.c.execution_id).label("execution_id"),
            func.count().label("failures"),
            func.max(base.c.finished_at).label("last_failed_at"),
            func.max(base.c.case_code).label("case_code"),
            func.max(base.c.case_name).label("case_name"),
            func.max(base.c.task_id).label("task_id"),
            func.max(base.c.task_code).label("task_code"),
            func.max(base.c.task_name).label("task_name"),
            func.max(base.c.assignee).label("owner"),
            func.max(base.c.stage).label("stage"),
        )
        .where(failure)
        .group_by(
            base.c.issue_type,
            base.c.tag,
            base.c.error_code,
            base.c.case_id,
        )
        .subquery()
    )
    ranked = (
        select(
            sample_group,
            func.row_number()
            .over(
                partition_by=(
                    sample_group.c.issue_type,
                    sample_group.c.tag,
                    sample_group.c.error_code,
                ),
                order_by=(
                    sample_group.c.failures.desc(),
                    sample_group.c.last_failed_at.desc(),
                ),
            )
            .label("rank_no"),
        )
        .subquery()
    )
    sample_rows = (
        await db.execute(select(ranked).where(ranked.c.rank_no <= 6))
    ).all()
    samples: dict[str, list[BatchFailureCaseSample]] = defaultdict(list)
    for row in sample_rows:
        key = f"{row.issue_type}|{row.tag or ''}|{row.error_code or ''}"
        samples[key].append(
            BatchFailureCaseSample(
                execution_id=int(row.execution_id),
                case_id=int(row.case_id),
                case_code=row.case_code,
                case_name=row.case_name,
                task_id=int(row.task_id) if row.task_id is not None else None,
                task_code=row.task_code,
                task_name=row.task_name,
                owner=row.owner,
                failures=int(row.failures),
                last_failed_at=row.last_failed_at,
                stage=row.stage or "UNASSIGNED",
            )
        )

    clusters: list[BatchFailureCluster] = []
    for row in cluster_rows:
        cluster_id = f"{row.issue_type}|{row.tag or ''}|{row.error_code or ''}"
        owners = [str(item) for item in (row.owners or []) if item]
        trend_values = cluster_trends.get(cluster_id, [])
        first_half = sum(trend_values[: max(1, len(trend_values) // 2)])
        second_half = sum(trend_values[max(1, len(trend_values) // 2) :])
        trend_pct = _pct_change(second_half, first_half)
        error_code = str(row.error_code) if row.error_code else None
        tag = str(row.tag) if row.tag else None
        clusters.append(
            BatchFailureCluster(
                id=cluster_id,
                issue_type=str(row.issue_type),
                tag=tag,
                title=f"{_issue_label(str(row.issue_type))} · {tag or '未打标签'}",
                signature=f"{error_code or _issue_label(str(row.issue_type))} · {tag or '未打标签'}",
                error_code=error_code,
                failures=int(row.failures),
                cases=int(row.cases),
                tasks=int(row.tasks),
                open=int(row.open or 0),
                unassigned=int(row.unassigned or 0),
                owners=owners,
                trend=trend_values,
                trend_pct=trend_pct,
                first_seen=row.first_seen,
                last_seen=row.last_seen,
                samples=samples.get(cluster_id, []),
            )
        )

    task_rows = (
        await db.execute(
            select(
                base.c.task_id,
                base.c.task_code,
                base.c.task_name,
                base.c.task_status,
                base.c.task_owner,
                base.c.environment_id,
                base.c.environment_name,
                func.count().label("failures"),
                func.max(base.c.finished_at).label("last_failed_at"),
            )
            .where(failure)
            .group_by(
                base.c.task_id,
                base.c.task_code,
                base.c.task_name,
                base.c.task_status,
                base.c.task_owner,
                base.c.environment_id,
                base.c.environment_name,
            )
            .order_by(func.count().desc())
            .limit(12)
        )
    ).all()
    task_exec_rows = (
        await db.execute(
            select(
                execution_base.c.task_id,
                func.count().label("executions"),
            )
            .select_from(execution_base)
            .group_by(execution_base.c.task_id)
        )
    ).all()
    task_executions = {int(row.task_id): int(row.executions or 0) for row in task_exec_rows}
    task_issue_rows = (
        await db.execute(
            select(
                base.c.task_id,
                base.c.issue_type,
                func.count().label("count"),
            )
            .where(failure)
            .group_by(base.c.task_id, base.c.issue_type)
            .order_by(func.count().desc())
        )
    ).all()
    task_top_issue: dict[int, str] = {}
    for row in task_issue_rows:
        task_top_issue.setdefault(int(row.task_id), str(row.issue_type))
    tasks = [
        BatchFailureTask(
            id=int(row.task_id),
            code=str(row.task_code),
            name=str(row.task_name),
            status=str(row.task_status),
            environment_id=int(row.environment_id) if row.environment_id else None,
            environment_name=row.environment_name,
            failures=int(row.failures),
            executions=task_executions.get(int(row.task_id), 0),
            failure_rate=round(
                int(row.failures)
                / max(1, task_executions.get(int(row.task_id), 0))
                * 100,
                2,
            ),
            top_issue_type=task_top_issue.get(int(row.task_id), "UNKNOWN"),
            owner=row.task_owner,
            last_failed_at=row.last_failed_at,
        )
        for row in task_rows
    ]

    owner_rows = (
        await db.execute(
            select(
                base.c.assignee,
                func.count(func.distinct(base.c.case_id))
                .filter(open_case)
                .label("open"),
                func.count(func.distinct(base.c.case_id))
                .filter(base.c.stage == "PENDING_VERIFY")
                .label("pending_verify"),
                func.count(func.distinct(base.c.case_id))
                .filter(base.c.stage == "DONE")
                .label("done"),
                func.count(func.distinct(base.c.case_id))
                .filter(
                    and_(
                        base.c.stage.in_(OPEN_STAGES),
                        base.c.due_at.is_not(None),
                        base.c.due_at < now(),
                    )
                )
                .label("overdue"),
                func.count(func.distinct(base.c.case_id)).label("total"),
            )
            .where(failure, base.c.assignee.is_not(None))
            .group_by(base.c.assignee)
            .order_by(func.count(func.distinct(base.c.case_id)).filter(open_case).desc())
            .limit(10)
        )
    ).all()
    owners = [
        BatchFailureOwner(
            username=str(row.assignee),
            display_name=str(row.assignee),
            open=int(row.open or 0),
            pending_verify=int(row.pending_verify or 0),
            done=int(row.done or 0),
            overdue=int(row.overdue or 0),
            total=int(row.total or 0),
        )
        for row in owner_rows
    ]

    return BatchFailureAnalyticsOut(
        generated_at=until,
        range=range_key,
        environment_id=environment_id,
        issue_types=issue_types,
        summary=summary,
        new_vs_recurring=new_vs_recurring,
        trend=trend,
        composition=composition,
        clusters=clusters,
        tasks=tasks,
        owners=owners,
        environments=environments,
    )
