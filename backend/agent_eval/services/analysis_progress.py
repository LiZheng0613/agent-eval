"""按用例责任人聚合批量失败用例的分析进度。

口径：
- 只统计批量任务下的失败执行（``task_id`` 非空，排除 PASS / ABORTED / 未完成）；
- 排除沙盒试跑；
- 同一任务内同一用例按最新一次执行去重：失败后重试通过，则不再计入失败分母；
- 「已分析」沿用现有执行人工标记：问题归属 / 人工根因 / 标记说明任一非空即为已分析；
- 问题归属分布只统计已分析且填写了归属的失败用例，未填写归属的标记归入「未分类」；
- 用例责任人为空时归入「未分配」，保证主管能看到尚未分派的存量。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from sqlalchemy import case, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from agent_eval.models.enums import ExecutionSource, ExecutionStatus
from agent_eval.models.execution import ExecutionRecord
from agent_eval.models.test_case import TestCase

#: 需要人工分析结论的失败终态；ABORTED 通常是批次被人工终止，不算被测结果失败。
_FAILURE_STATUSES = (
    ExecutionStatus.FAIL.value,
    ExecutionStatus.ERROR.value,
    ExecutionStatus.MAX_TURNS_EXCEEDED.value,
    ExecutionStatus.REPETITION_ABORT.value,
)


@dataclass(frozen=True)
class OwnerAnalysisBucket:
    owner: str
    total: int
    analyzed: int
    pending: int
    analyzed_rate: float | None


@dataclass(frozen=True)
class IssueDistributionBucket:
    issue_type: str
    count: int
    rate: float | None


@dataclass(frozen=True)
class AnalysisProgress:
    total: int
    analyzed: int
    pending: int
    analyzed_rate: float | None
    owners: list[OwnerAnalysisBucket] = field(default_factory=list)
    issues: list[IssueDistributionBucket] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "total": self.total,
            "analyzed": self.analyzed,
            "pending": self.pending,
            "analyzed_rate": self.analyzed_rate,
            "owners": [
                {
                    "owner": item.owner,
                    "total": item.total,
                    "analyzed": item.analyzed,
                    "pending": item.pending,
                    "analyzed_rate": item.analyzed_rate,
                }
                for item in self.owners
            ],
            "issues": [
                {
                    "issue_type": item.issue_type,
                    "count": item.count,
                    "rate": item.rate,
                }
                for item in self.issues
            ],
        }


def _annotated_condition():
    """人工标记任一字段非空即视为分析完成；空字符串按未填写处理。"""
    return or_(
        ExecutionRecord.manual_issue_type.is_not(None),
        ExecutionRecord.manual_root_cause.is_not(None),
        func.nullif(ExecutionRecord.manual_note, "").is_not(None),
    )


def _rate(value: int, total: int) -> float | None:
    return round(value / total * 100, 2) if total else None


async def compute_analysis_progress(
    db: AsyncSession,
    *,
    task_id: int | None = None,
    since: datetime | None = None,
) -> AnalysisProgress:
    """聚合失败用例分析进度；``task_id`` 为空表示跨批次统计。"""
    scope_conditions = [
        ExecutionRecord.task_id.is_not(None),
        ExecutionRecord.source != ExecutionSource.SANDBOX,
    ]
    if task_id is not None:
        scope_conditions.append(ExecutionRecord.task_id == task_id)
    if since is not None:
        scope_conditions.append(ExecutionRecord.started_at >= since)

    # 先取每个 (task, case) 的最新一次执行，再筛失败终态：
    # 失败后重试通过时，最新结果已 PASS，不应继续留在待分析清单里。
    latest_ids = (
        select(func.max(ExecutionRecord.id).label("max_id"))
        .where(*scope_conditions)
        .group_by(ExecutionRecord.task_id, ExecutionRecord.case_id)
        .subquery()
    )
    failed_conditions = [
        ExecutionRecord.id.in_(select(latest_ids.c.max_id)),
        ExecutionRecord.status.in_(_FAILURE_STATUSES),
    ]

    owner_expr = func.coalesce(func.nullif(TestCase.owner, ""), "未分配")
    analyzed_expr = case((_annotated_condition(), 1), else_=0)
    rows = (
        await db.execute(
            select(
                owner_expr.label("owner"),
                func.count().label("total"),
                func.sum(analyzed_expr).label("analyzed"),
            )
            .select_from(ExecutionRecord)
            .outerjoin(TestCase, TestCase.id == ExecutionRecord.case_id)
            .where(*failed_conditions)
            .group_by(owner_expr)
        )
    ).all()

    owners: list[OwnerAnalysisBucket] = []
    for row in rows:
        total = int(row.total or 0)
        analyzed = int(row.analyzed or 0)
        owners.append(
            OwnerAnalysisBucket(
                owner=str(row.owner or "未分配"),
                total=total,
                analyzed=analyzed,
                pending=max(0, total - analyzed),
                analyzed_rate=_rate(analyzed, total),
            )
        )
    # 待分析多的排前面，主管打开就能看到需要跟进的责任人。
    owners.sort(key=lambda item: (-item.pending, -item.total, item.owner))

    total = sum(item.total for item in owners)
    analyzed = sum(item.analyzed for item in owners)

    issue_expr = func.coalesce(ExecutionRecord.manual_issue_type, "UNCLASSIFIED")
    issue_rows = (
        await db.execute(
            select(issue_expr.label("issue_type"), func.count().label("count"))
            .where(*failed_conditions, _annotated_condition())
            .group_by(issue_expr)
        )
    ).all()
    issues = [
        IssueDistributionBucket(
            issue_type=str(row.issue_type or "UNCLASSIFIED"),
            count=int(row.count or 0),
            rate=_rate(int(row.count or 0), analyzed),
        )
        for row in issue_rows
    ]
    issues.sort(key=lambda item: (-item.count, item.issue_type))

    return AnalysisProgress(
        total=total,
        analyzed=analyzed,
        pending=max(0, total - analyzed),
        analyzed_rate=_rate(analyzed, total),
        owners=owners,
        issues=issues,
    )
