"""按用例责任人聚合批量执行结果的分析进度。

口径：
- 只统计批量任务下的执行（``task_id`` 非空），排除沙盒试跑；
- 同一任务内同一用例按最新一次执行去重，避免重试把样本量刷高；
- 「已分析」沿用现有执行人工标记：问题归属 / 人工根因 / 标记说明任一非空即为已分析；
- 用例责任人为空时归入「未分配」，保证主管能看到尚未分派的存量。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from sqlalchemy import case, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from agent_eval.models.enums import ExecutionSource
from agent_eval.models.execution import ExecutionRecord
from agent_eval.models.test_case import TestCase


@dataclass(frozen=True)
class OwnerAnalysisBucket:
    owner: str
    total: int
    analyzed: int
    pending: int
    analyzed_rate: float | None


@dataclass(frozen=True)
class AnalysisProgress:
    total: int
    analyzed: int
    pending: int
    analyzed_rate: float | None
    owners: list[OwnerAnalysisBucket] = field(default_factory=list)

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
        }


def _annotated_condition():
    """人工标记任一字段非空即视为分析完成；空字符串按未填写处理。"""
    return or_(
        ExecutionRecord.manual_issue_type.is_not(None),
        ExecutionRecord.manual_root_cause.is_not(None),
        func.nullif(ExecutionRecord.manual_note, "").is_not(None),
    )


def _rate(analyzed: int, total: int) -> float | None:
    return round(analyzed / total * 100, 2) if total else None


async def compute_analysis_progress(
    db: AsyncSession,
    *,
    task_id: int | None = None,
    since: datetime | None = None,
) -> AnalysisProgress:
    """聚合责任人分析进度；``task_id`` 为空表示跨批次统计。"""
    conditions = [
        ExecutionRecord.task_id.is_not(None),
        ExecutionRecord.source != ExecutionSource.SANDBOX,
    ]
    if task_id is not None:
        conditions.append(ExecutionRecord.task_id == task_id)
    if since is not None:
        conditions.append(ExecutionRecord.started_at >= since)

    # 每个 (task, case) 只取最新一次执行：重试不会重复计入分析分母。
    latest_ids = (
        select(func.max(ExecutionRecord.id).label("max_id"))
        .where(*conditions)
        .group_by(ExecutionRecord.task_id, ExecutionRecord.case_id)
        .subquery()
    )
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
            .where(ExecutionRecord.id.in_(select(latest_ids.c.max_id)))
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
    return AnalysisProgress(
        total=total,
        analyzed=analyzed,
        pending=max(0, total - analyzed),
        analyzed_rate=_rate(analyzed, total),
        owners=owners,
    )
