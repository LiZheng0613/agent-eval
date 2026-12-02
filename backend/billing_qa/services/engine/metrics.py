"""任务级指标聚合：进度、ETA、性能 P95、双轨 Token。"""

from __future__ import annotations

import math
from collections.abc import Sequence
from datetime import datetime
from typing import Any, NamedTuple

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from billing_qa.models.execution import ExecutionRecord
from billing_qa.schemas.task import StatusDistribution, TaskMetrics
from billing_qa.services.engine.state_machine import (
    EXECUTION_FINISHED_STATUSES,
    EXECUTION_TERMINAL_STATUSES,
)

# 已完成判定状态（不含 ABORTED），与 unfinished_cases 严格互补
FINISHED_STATUSES = set(EXECUTION_FINISHED_STATUSES)
# 兼容导出：全部非运行终态（含 ABORTED）
TERMINAL_STATUSES = set(EXECUTION_TERMINAL_STATUSES)


class LatestExecutionSummary(NamedTuple):
    """每用例最新一次执行的统计行。

    只取指标计算需要的标量列；execution_record 上的 case_snapshot /
    judge_result 等大 JSON 列在执行期高频路径（每条用例完成都会重算指标）
    不应随整行 ORM 加载。
    """

    case_id: int
    status: str
    latency_ms: float | None
    ttft_ms: float | None
    turns_used: int
    total_score: float | None
    simulator_tokens: int
    judge_tokens: int
    attempt_no: int


def _percentile(values: list[float], percentile: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    if len(ordered) == 1:
        return round(ordered[0], 2)
    rank = (len(ordered) - 1) * percentile
    lower = math.floor(rank)
    upper = math.ceil(rank)
    if lower == upper:
        return round(ordered[int(rank)], 2)
    weight = rank - lower
    return round(ordered[lower] * (1 - weight) + ordered[upper] * weight, 2)


async def latest_executions(db: AsyncSession, task_id: int) -> list[LatestExecutionSummary]:
    """每个用例取最新一次执行（用于统计，避免重跑重复计数）。

    只加载指标所需标量列，不整行加载大 JSON 列；调用方通过具名字段访问。
    """
    subquery = (
        select(
            ExecutionRecord.case_id.label("case_id"),
            func.max(ExecutionRecord.id).label("max_id"),
        )
        .where(ExecutionRecord.task_id == task_id)
        .group_by(ExecutionRecord.case_id)
        .subquery()
    )
    rows = await db.execute(
        select(
            ExecutionRecord.case_id,
            ExecutionRecord.status,
            ExecutionRecord.latency_ms,
            ExecutionRecord.ttft_ms,
            ExecutionRecord.turns_used,
            ExecutionRecord.total_score,
            ExecutionRecord.simulator_tokens,
            ExecutionRecord.judge_tokens,
            ExecutionRecord.attempt_no,
        ).join(subquery, ExecutionRecord.id == subquery.c.max_id)
    )
    return [LatestExecutionSummary(*row) for row in rows.all()]


def build_distribution(
    records: Sequence[LatestExecutionSummary], total_cases: int
) -> StatusDistribution:
    distribution = StatusDistribution()
    for record in records:
        # 排队中的用例在指标上归入 PENDING，避免运行期状态分布出现空洞。
        if record.status == "QUEUED":
            distribution.PENDING += 1
            continue
        if hasattr(distribution, record.status):
            setattr(distribution, record.status, getattr(distribution, record.status) + 1)
    executed = len(records)
    distribution.PENDING += max(total_cases - executed, 0)
    return distribution


async def compute_task_metrics(db: AsyncSession, task: Any) -> TaskMetrics:
    records = await latest_executions(db, int(task.id))
    total = int(task.total_cases or len(task.case_ids or []))
    finished_records = [r for r in records if r.status in FINISHED_STATUSES]
    finished = len(finished_records)
    distribution = build_distribution(records, total)

    latencies = [float(r.latency_ms) for r in finished_records if r.latency_ms is not None]
    ttfts = [float(r.ttft_ms) for r in finished_records if r.ttft_ms is not None]
    turns = [int(r.turns_used) for r in finished_records if int(r.turns_used or 0) > 0]
    scores = [float(r.total_score) for r in finished_records if r.total_score is not None]
    simulator_tokens = sum(int(r.simulator_tokens or 0) for r in records)
    judge_tokens = sum(int(r.judge_tokens or 0) for r in records)
    retry_count = len([r for r in records if int(r.attempt_no or 1) > 1])
    env_retry_count = retry_count

    current_time = datetime.now()
    started = getattr(task, "started_at", None)
    if started is None:
        elapsed = 0.0
    else:
        ended = (
            current_time
            if str(task.status) == "RUNNING"
            else (getattr(task, "finished_at", None) or current_time)
        )
        elapsed = max((ended - started).total_seconds(), 0.0)

    eta: float | None = None
    if str(task.status) == "RUNNING" and finished > 0 and total > finished and elapsed > 0:
        eta = round(elapsed / finished * (total - finished), 1)
    throughput = round(finished / elapsed * 60, 2) if elapsed > 0 and finished else 0.0

    passed = distribution.PASS
    return TaskMetrics(
        task_id=int(task.id),
        status=str(task.status),
        control_state=str(task.control_state),
        total_cases=total,
        finished_cases=finished,
        progress=round(finished / total * 100, 2) if total else 0.0,
        status_distribution=distribution,
        pass_rate=round(passed / finished * 100, 2) if finished else 0.0,
        avg_score=round(sum(scores) / len(scores), 2) if scores else 0.0,
        avg_ttft_ms=round(sum(ttfts) / len(ttfts), 2) if ttfts else 0.0,
        avg_latency_ms=round(sum(latencies) / len(latencies), 2) if latencies else 0.0,
        p95_latency_ms=_percentile(latencies, 0.95),
        avg_turns=round(sum(turns) / len(turns), 2) if turns else 0.0,
        simulator_tokens=simulator_tokens,
        judge_tokens=judge_tokens,
        total_tokens=simulator_tokens + judge_tokens,
        env_retry_count=env_retry_count,
        retry_count=retry_count,
        eta_seconds=eta,
        elapsed_seconds=round(elapsed, 2),
        throughput_per_minute=throughput,
    )


def apply_metrics_to_task(task: Any, metrics: TaskMetrics) -> None:
    task.finished_cases = metrics.finished_cases
    task.pass_count = metrics.status_distribution.PASS
    task.fail_count = metrics.status_distribution.FAIL + metrics.status_distribution.REPETITION_ABORT
    task.error_count = metrics.status_distribution.ERROR
    task.max_turns_count = metrics.status_distribution.MAX_TURNS_EXCEEDED
    task.summary = metrics.model_dump(mode="json")
