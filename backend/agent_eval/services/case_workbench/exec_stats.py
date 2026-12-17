"""ARCH-010 用例执行态读模型（按环境口径隔离的增量聚合）。"""

from __future__ import annotations

from collections.abc import Iterable
from datetime import timedelta
from typing import Any

from sqlalchemy import and_, case, delete, func, or_, select, text
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from agent_eval.db.base import now
from agent_eval.models.case_workbench import CaseExecutionStat
from agent_eval.models.enums import ExecutionSource, ExecutionStatus
from agent_eval.models.execution import ExecutionRecord
from agent_eval.models.task import BatchTask

_ADVISORY_MOD = 2_147_483_647
_SAMPLE_LIMIT = 50
_TREND_LIMIT = 10

#: D2-03：执行器对这些终态一律写 ``pass_flag=False``，``last_pass_flag`` 永远不会为 NULL；
#: 工作台的 ERROR 桶必须按 ``last_status`` 推导，否则 ERROR 用例会被归入 FAIL。
EXEC_ERROR_STATUSES: tuple[str, ...] = (
    ExecutionStatus.ERROR.value,
    ExecutionStatus.MAX_TURNS_EXCEEDED.value,
    ExecutionStatus.REPETITION_ABORT.value,
)
EXEC_STATUSES: tuple[str, ...] = ("NEVER", "FLAKY", "PASS", "FAIL", "ERROR")


def exec_status_sql(stat: Any) -> Any:
    """用例工作台「执行态」派生表达式（列表筛选 / 分面桶共用同一口径）。

    * NEVER：尚无正式执行；FLAKY：``flaky_score >= 0.3``；
    * PASS / FAIL：稳定用例按 ``last_pass_flag``；
    * ERROR：非判定终态（ERROR / MAX_TURNS_EXCEEDED / REPETITION_ABORT）或 ``last_pass_flag`` 为空。
    """
    stable = or_(stat.flaky_score.is_(None), stat.flaky_score < 0.3)
    has_exec = stat.last_execution_id.is_not(None)
    return case(
        (or_(stat.id.is_(None), stat.last_execution_id.is_(None)), "NEVER"),
        (and_(has_exec, stat.flaky_score >= 0.3), "FLAKY"),
        (and_(has_exec, stable, stat.last_pass_flag.is_(True)), "PASS"),
        (
            and_(
                has_exec,
                stable,
                or_(
                    stat.last_pass_flag.is_(None),
                    stat.last_status.in_(EXEC_ERROR_STATUSES),
                ),
            ),
            "ERROR",
        ),
        else_="FAIL",
    )


def _advisory_keys(project_id: int, case_id: int, scope_key: int) -> tuple[int, int]:
    """生成两个 32 位整数锁键，避免 PG ``pg_advisory_xact_lock(bigint)`` 溢出。"""
    first = int(project_id) % _ADVISORY_MOD
    second = (int(case_id) * 1_000_003 + int(scope_key)) % _ADVISORY_MOD
    return first, second


def _gates(last: Any) -> dict[str, Any] | None:
    grading = getattr(last, "answer_grading", None)
    if isinstance(grading, dict):
        gates = grading.get("gates")
        if isinstance(gates, dict):
            return {
                "safety": bool(gates.get("safety")),
                "behavior": bool(gates.get("behavior")),
                "facts": bool(gates.get("facts")),
                "extras": bool(gates.get("extras")),
            }
    return None


def build_stat_values(rows: list[Any], *, project_id: int, case_id: int, scope_key: int) -> dict[str, Any] | None:
    """把最新的已判定正式执行记录（新→旧）聚合为读模型字段。

    ``rows`` 中每条必须具备 ``id/status/pass_flag/lucky_pass/finished_at/
    latency_ms/ttft_ms/task_id/root_cause/error_kind/answer_grading`` 属性。
    """
    if not rows:
        return None
    last = rows[0]
    sample_20 = rows[:20]
    sample_50 = rows[:_SAMPLE_LIMIT]
    passed_20 = sum(1 for row in sample_20 if bool(row.pass_flag))
    passed_50 = sum(1 for row in sample_50 if bool(row.pass_flag))
    fail_streak = 0
    for row in rows:
        if bool(row.pass_flag):
            break
        fail_streak += 1
    switches = 0
    for previous, current in zip(sample_20[1:], sample_20, strict=False):
        if bool(previous.pass_flag) != bool(current.pass_flag):
            switches += 1
    flaky = round(switches / max(1, len(sample_20) - 1), 4) if sample_20 else None
    latencies = [float(row.latency_ms) for row in sample_20 if row.latency_ms is not None]
    trend = [
        "P" if bool(row.pass_flag) else "F"
        for row in reversed(rows[:_TREND_LIMIT])
    ]
    failure_root = None
    if not bool(last.pass_flag):
        failure_root = (
            str(last.root_cause or last.error_kind or last.status or "")[:256] or None
        )
    return {
        "project_id": int(project_id),
        "case_id": int(case_id),
        "environment_id": int(scope_key) if scope_key else None,
        "env_scope_key": int(scope_key),
        "last_execution_id": int(last.id),
        "last_status": str(last.status) if last.status is not None else None,
        "last_pass_flag": bool(last.pass_flag),
        "last_lucky_pass": bool(getattr(last, "lucky_pass", False)),
        "last_finished_at": last.finished_at,
        "last_latency_ms": float(last.latency_ms) if last.latency_ms is not None else None,
        "last_ttft_ms": float(last.ttft_ms) if last.ttft_ms is not None else None,
        "last_operator": None,
        "last_task_id": int(last.task_id) if last.task_id is not None else None,
        "last_failure_root": failure_root,
        "last_gates_json": _gates(last),
        "pass_rate_20": round(passed_20 / len(sample_20), 4) if sample_20 else None,
        "pass_rate_50": round(passed_50 / len(sample_50), 4) if sample_50 else None,
        "sample_count_20": len(sample_20),
        "fail_streak": fail_streak,
        "flaky_score": flaky,
        "avg_latency_ms": round(sum(latencies) / len(latencies), 3) if latencies else None,
        "coverage_30d": 0,
        "trend": trend,
    }


async def _latest_rows(
    db: AsyncSession,
    *,
    project_id: int,
    case_id: int,
    scope_key: int,
) -> list[Any]:
    stmt = (
        select(
            ExecutionRecord.id,
            ExecutionRecord.status,
            ExecutionRecord.pass_flag,
            ExecutionRecord.lucky_pass,
            ExecutionRecord.finished_at,
            ExecutionRecord.latency_ms,
            ExecutionRecord.ttft_ms,
            ExecutionRecord.task_id,
            ExecutionRecord.root_cause,
            ExecutionRecord.error_kind,
            ExecutionRecord.answer_grading,
            ExecutionRecord.marked_by,
        )
        .where(
            ExecutionRecord.project_id == int(project_id),
            ExecutionRecord.case_id == int(case_id),
            ExecutionRecord.source != ExecutionSource.SANDBOX.value,
            ExecutionRecord.pass_flag.is_not(None),
            ExecutionRecord.status != ExecutionStatus.ABORTED.value,
        )
        .order_by(
            ExecutionRecord.finished_at.desc().nullslast(),
            ExecutionRecord.id.desc(),
        )
        .limit(_SAMPLE_LIMIT)
    )
    if scope_key:
        stmt = stmt.where(ExecutionRecord.environment_id == int(scope_key))
    return list((await db.execute(stmt)).all())


async def _coverage_30d(
    db: AsyncSession, *, project_id: int, case_id: int, scope_key: int
) -> int:
    since = now() - timedelta(days=30)
    stmt = (
        select(func.count(ExecutionRecord.id))
        .where(
            ExecutionRecord.project_id == int(project_id),
            ExecutionRecord.case_id == int(case_id),
            ExecutionRecord.source != ExecutionSource.SANDBOX.value,
            ExecutionRecord.pass_flag.is_not(None),
            ExecutionRecord.status != ExecutionStatus.ABORTED.value,
            ExecutionRecord.finished_at.is_not(None),
            ExecutionRecord.finished_at >= since,
        )
    )
    if scope_key:
        stmt = stmt.where(ExecutionRecord.environment_id == int(scope_key))
    return int((await db.execute(stmt)).scalar_one() or 0)


async def _operator_for_task(
    db: AsyncSession, task_id: int | None, *, last: Any = None
) -> str | None:
    if task_id is None:
        # 独立调试没有 BatchTask：回退到最近人工标记人，均无则返回 None。
        marked_by = getattr(last, "marked_by", None) if last is not None else None
        return str(marked_by) if marked_by else None
    return await db.scalar(
        select(BatchTask.created_by).where(BatchTask.id == int(task_id))
    )


async def _fail_streak(
    db: AsyncSession,
    *,
    project_id: int,
    case_id: int,
    scope_key: int,
) -> int:
    """统计“最近一次通过之后的连续失败数”，不受 50 条样本上限影响（P2-01）。"""
    base = [
        ExecutionRecord.project_id == int(project_id),
        ExecutionRecord.case_id == int(case_id),
        ExecutionRecord.source != ExecutionSource.SANDBOX.value,
        ExecutionRecord.pass_flag.is_not(None),
        ExecutionRecord.status != ExecutionStatus.ABORTED.value,
    ]
    if scope_key:
        base.append(ExecutionRecord.environment_id == int(scope_key))
    last_pass = (
        await db.execute(
            select(ExecutionRecord.id, ExecutionRecord.finished_at)
            .where(*base, ExecutionRecord.pass_flag.is_(True))
            .order_by(
                ExecutionRecord.finished_at.desc().nullslast(),
                ExecutionRecord.id.desc(),
            )
            .limit(1)
        )
    ).first()
    conditions = [*base, ExecutionRecord.pass_flag.is_(False)]
    if last_pass is not None:
        last_id, last_finished_at = last_pass
        if last_finished_at is None:
            conditions.append(ExecutionRecord.id > int(last_id))
        else:
            conditions.append(
                or_(
                    ExecutionRecord.finished_at > last_finished_at,
                    and_(
                        ExecutionRecord.finished_at.is_(None),
                        ExecutionRecord.id > int(last_id),
                    ),
                    and_(
                        ExecutionRecord.finished_at == last_finished_at,
                        ExecutionRecord.id > int(last_id),
                    ),
                )
            )
    return int(
        (
            await db.execute(
                select(func.count())
                .select_from(ExecutionRecord)
                .where(*conditions)
            )
        ).scalar_one()
        or 0
    )


async def _refresh_scope(
    db: AsyncSession,
    *,
    project_id: int,
    case_id: int,
    scope_key: int,
) -> None:
    lock_a, lock_b = _advisory_keys(project_id, case_id, scope_key)
    if db.bind is not None and db.bind.dialect.name == "postgresql":
        await db.execute(
            text("SELECT pg_advisory_xact_lock(:a, :b)"),
            {"a": lock_a, "b": lock_b},
        )
    rows = await _latest_rows(
        db, project_id=project_id, case_id=case_id, scope_key=scope_key
    )
    if not rows:
        await db.execute(
            delete(CaseExecutionStat).where(
                CaseExecutionStat.project_id == int(project_id),
                CaseExecutionStat.case_id == int(case_id),
                CaseExecutionStat.env_scope_key == int(scope_key),
            )
        )
        return
    values = build_stat_values(
        rows, project_id=project_id, case_id=case_id, scope_key=scope_key
    )
    assert values is not None
    values["fail_streak"] = await _fail_streak(
        db, project_id=project_id, case_id=case_id, scope_key=scope_key
    )
    values["last_operator"] = await _operator_for_task(
        db, values["last_task_id"], last=rows[0]
    )
    values["coverage_30d"] = await _coverage_30d(
        db, project_id=project_id, case_id=case_id, scope_key=scope_key
    )
    values["updated_at"] = now()
    if db.bind is not None and db.bind.dialect.name == "postgresql":
        stmt = pg_insert(CaseExecutionStat).values(**values)
        update_columns = {
            key: getattr(stmt.excluded, key)
            for key in values
            if key not in {"project_id", "case_id", "env_scope_key"}
        }
        await db.execute(
            stmt.on_conflict_do_update(
                constraint="uq_case_exec_stat_scope", set_=update_columns
            )
        )
        return
    existing = await db.scalar(
        select(CaseExecutionStat).where(
            CaseExecutionStat.project_id == int(project_id),
            CaseExecutionStat.case_id == int(case_id),
            CaseExecutionStat.env_scope_key == int(scope_key),
        )
    )
    if existing is None:
        db.add(CaseExecutionStat(**values))
    else:
        for key, value in values.items():
            setattr(existing, key, value)


async def refresh_case_execution_stat(
    db: AsyncSession,
    *,
    project_id: int | None,
    case_id: int,
    environment_id: int | None = None,
    commit: bool = True,
) -> None:
    """幂等重算用例的执行态读模型。

    同时刷新全正式环境汇总（``env_scope_key=0``）与具体环境口径（若提供）。
    调用方须自行用 ``try ... except Exception`` 包裹（不得捕获 CancelledError）。
    """
    if project_id is None:
        return
    scopes: list[int] = [0]
    if environment_id:
        scopes.append(int(environment_id))
    for scope_key in dict.fromkeys(scopes):
        await _refresh_scope(
            db,
            project_id=int(project_id),
            case_id=int(case_id),
            scope_key=int(scope_key),
        )
    if commit:
        await db.commit()


async def refresh_case_execution_stat_scopes(
    db: AsyncSession,
    *,
    project_id: int,
    case_id: int,
    environment_ids: Iterable[int | None] = (),
    commit: bool = True,
) -> None:
    scopes = {0}
    scopes.update(int(item) for item in environment_ids if item)
    for scope_key in sorted(scopes):
        await _refresh_scope(
            db,
            project_id=int(project_id),
            case_id=int(case_id),
            scope_key=int(scope_key),
        )
    if commit:
        await db.commit()


async def refresh_case_execution_stat_batch(
    db: AsyncSession,
    *,
    project_id: int,
    targets: Iterable[tuple[int, Iterable[int | None]]],
    commit: bool = True,
) -> int:
    """批量重算同一项目内多个用例的读模型，调用方按 100/批控制事务时长。"""
    count = 0
    for case_id, environment_ids in targets:
        scopes = {0}
        scopes.update(int(item) for item in environment_ids if item)
        for scope_key in sorted(scopes):
            await _refresh_scope(
                db,
                project_id=int(project_id),
                case_id=int(case_id),
                scope_key=int(scope_key),
            )
        count += 1
    if commit:
        await db.commit()
    return count


__all__ = [
    "build_stat_values",
    "refresh_case_execution_stat",
    "refresh_case_execution_stat_batch",
    "refresh_case_execution_stat_scopes",
]