"""批量任务接口：创建、启停控制、指标、断点重跑、结果导出。"""

from __future__ import annotations

import asyncio
import contextlib
import math
import os
import re
import tempfile
import uuid
from collections import deque
from collections.abc import AsyncIterator
from datetime import datetime
from typing import Any, Literal, NamedTuple

from fastapi import APIRouter, Depends, Query, Response
from fastapi.responses import FileResponse, StreamingResponse
from sqlalchemy import (
    Integer,
    and_,
    case,
    column,
    delete,
    exists,
    func,
    literal,
    not_,
    or_,
    select,
    union_all,
    values,
)
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased
from starlette.background import BackgroundTask

from agent_eval.api.v1.environments import assert_environment_access
from agent_eval.api.v1.serializers import EXECUTION_ITEM_COLUMNS, task_to_out
from agent_eval.core.asset_scope import resolve_l2_map_by_codes
from agent_eval.core.authz import (
    get_current_project,
    require_module_access,
    require_permission,
)
from agent_eval.core.config import settings
from agent_eval.core.context import (
    CurrentUser,
    current_domain_code_var,
    current_project_id_var,
    current_project_stage_var,
)
from agent_eval.core.control_store import control_store
from agent_eval.core.exceptions import ConflictError, ForbiddenError, NotFoundError, ValidationError
from agent_eval.core.logging import get_logger
from agent_eval.core.schedule_time import normalize_local, normalize_weekdays, parse_time_text
from agent_eval.core.search import json_array_keyword_condition, keyword_condition
from agent_eval.core.security import get_current_operator, get_current_user
from agent_eval.db.base import now
from agent_eval.db.session import (
    SessionLocal,
    current_domain_id,
    current_project_id,
    get_db,
    open_bypass_session,
    temporary_bypass_rls,
)
from agent_eval.models.enums import (
    ControlState,
    ExecutionSource,
    ExecutionStatus,
    TaskScheduleType,
    TaskStatus,
)
from agent_eval.models.environment import Environment
from agent_eval.models.execution import ExecutionRecord, JudgeResult, TurnTrace
from agent_eval.models.gold_query import FactResult
from agent_eval.models.prompt_template import PromptTemplate
from agent_eval.models.task import BatchTask
from agent_eval.models.task_retry import CaseRetryRequest as CaseRetryQueue
from agent_eval.models.telemetry_provider import TelemetryProvider
from agent_eval.models.test_case import TestCase
from agent_eval.models.workspace import AgentDomain, Project
from agent_eval.schemas.case import CaseExecutionItem
from agent_eval.schemas.common import MessageResponse, Page
from agent_eval.schemas.dashboard import TaskAnalysisProgress
from agent_eval.schemas.task import (
    CaseRetryRequest,
    CaseRetryResult,
    CaseRetrySkipped,
    RetryCandidateGroup,
    TaskBatchDeleteRequest,
    TaskBatchDeleteResult,
    TaskBatchDeleteSkipped,
    TaskCreate,
    TaskMetrics,
    TaskOut,
    TaskRetryCandidates,
    TaskRunsPage,
    TaskRunSummary,
    TaskRuntimeUpdate,
    TaskScheduleUpdate,
    TaskTelemetryRefreshResult,
)
from agent_eval.services.analysis_progress import compute_analysis_progress
from agent_eval.services.engine.chain_state import ChainRound, ChainState, derive_chain_state
from agent_eval.services.engine.metrics import (
    compute_task_metrics,
)
from agent_eval.services.engine.queue import request_task_start
from agent_eval.services.engine.schedule import (
    PLAN_TRIGGER_LOCK_SECONDS,
    clone_for_run,
    generate_task_code,
    initial_next_run,
    plan_dispatch_lock_name,
    round_task_name,
)
from agent_eval.services.engine.scheduler import (
    RETRYABLE_STATUSES,
    UNFINISHED_STATUSES,
    scheduler,
)
from agent_eval.services.engine.state_machine import (
    EXECUTION_FINISHED_STATUSES,
    PERIODIC_SCHEDULE_TYPES,
)
from agent_eval.services.io.execution_excel import (
    bool_text,
    case_status_label,
    case_type_label,
    enrich_result_rows,
    error_kind_label,
    format_datetime,
    grading_mode_label,
    input_type_label,
    manual_issue_type_label,
    review_status_label,
    risk_level_label,
    root_cause_label,
    self_check_status_label,
    source_label,
    status_label,
)
from agent_eval.services.io.execution_jsonl import (
    gzip_jsonl_stream,
    iter_task_results_jsonl,
    parse_include_modules,
)
from agent_eval.services.io.multi_round_report import (
    RoundData,
    add_round_summary_row,
    compute_case_stability,
    iter_rounds_jsonl,
    new_round_summary,
    round_aggregates,
    slim_round_row,
    write_rounds_workbook,
)
from agent_eval.services.io.streaming_excel import write_task_results_workbook
from agent_eval.services.storage.hydrate import (
    hydrate_execution_records,
    hydrate_slot,
    plan_hydrate_chunks,
    release_hydrated_records,
)
from agent_eval.services.storage.trace_store import trace_store
from agent_eval.services.telemetry.batch_refresh import (
    enqueue_task_telemetry_refresh,
    select_task_telemetry_targets,
    spawn_task_telemetry_refresh,
)
from agent_eval.services.telemetry.scheduler import is_sync_only_track

logger = get_logger(__name__)

router = APIRouter(
    prefix="/tasks",
    tags=["批量任务"],
    dependencies=[
        Depends(get_current_project),
        Depends(
            require_module_access(
                "task:read",
                (
                    "task:create",
                    "task:stop",
                    "task:delete",
                    "execution:retry",
                ),
            )
        )
    ],
)


def _generate_code() -> str:
    return generate_task_code()


async def _get_task(db: AsyncSession, task_id: int) -> BatchTask:
    task = await db.get(BatchTask, task_id)
    if task is None:
        raise NotFoundError("批量任务不存在")
    return task


ExecutionStatScope = tuple[int, int, list[int]]


async def _purge_task_executions(
    db: AsyncSession, task_id: int, *, batch_size: int = 500
) -> tuple[list[ExecutionStatScope], list[dict[str, Any]]]:
    """删除任务下的执行明细，返回受影响用例范围与待清理冷盘元信息。

    删除仍在调用方事务内完成，保证与任务删除原子；执行态读模型重算与冷盘 Trace
    清理改由调用方在 **``await db.commit()`` 成功之后** 执行，确保事务回滚绝不
    丢失磁盘 Trace，也避免在 ``FOR UPDATE`` 锁内执行磁盘扫描。

    R2-P2-08：删除前对执行行加 ``FOR UPDATE``，并依赖调用方已持有的任务行锁
    阻止新执行入队，消除“最后一次空查询到删除任务之间又插入新执行”的窗口。
    """
    affected: dict[tuple[int, int], set[int]] = {}
    trace_cleanup: list[dict[str, Any]] = []
    while True:
        rows = (
            await db.execute(
                select(
                    ExecutionRecord.id,
                    ExecutionRecord.project_id,
                    ExecutionRecord.case_id,
                    ExecutionRecord.environment_id,
                    ExecutionRecord.trace_blob_ref,
                    ExecutionRecord.project_stage,
                )
                .where(ExecutionRecord.task_id == task_id)
                .order_by(ExecutionRecord.id)
                .limit(batch_size)
                .with_for_update()
            )
        ).all()
        ids = [int(row[0]) for row in rows]
        if not ids:
            return (
                [
                    (project_id, case_id, sorted(envs))
                    for (project_id, case_id), envs in affected.items()
                ],
                trace_cleanup,
            )
        # R1-A25 / SR-14：仅收集冷盘清理元信息，提交成功后再执行磁盘删除。
        project_ids = {
            int(row[1]) for row in rows if row[1] is not None
        }
        domain_by_project: dict[int, str] = {}
        if project_ids:
            domain_rows = (
                await db.execute(
                    select(Project.id, AgentDomain.code)
                    .join(AgentDomain, AgentDomain.id == Project.domain_id)
                    .where(Project.id.in_(project_ids))
                )
            ).all()
            domain_by_project = {
                int(pid): str(code) for pid, code in domain_rows if code
            }
        for row in rows:
            execution_id = int(row[0])
            project_id = int(row[1]) if row[1] is not None else None
            trace_ref = str(row[4]) if row[4] else None
            stage = str(row[5]) if row[5] else current_project_stage_var.get()
            domain_code = (
                domain_by_project.get(project_id) if project_id else None
            ) or current_domain_code_var.get()
            if project_id is None:
                continue
            trace_cleanup.append(
                {
                    "execution_id": execution_id,
                    "project_id": project_id,
                    "trace_ref": trace_ref,
                    "domain_code": domain_code,
                    "stage": stage,
                    "task_id": task_id,
                }
            )
        for row in rows:
            project_id = int(row[1]) if row[1] is not None else None
            case_id = int(row[2]) if row[2] is not None else None
            if project_id is None or case_id is None:
                continue
            envs = affected.setdefault((project_id, case_id), set())
            if row[3] is not None:
                envs.add(int(row[3]))
        await db.execute(delete(TurnTrace).where(TurnTrace.execution_id.in_(ids)))
        await db.execute(delete(JudgeResult).where(JudgeResult.execution_id.in_(ids)))
        await db.execute(delete(FactResult).where(FactResult.execution_id.in_(ids)))
        await db.execute(delete(ExecutionRecord).where(ExecutionRecord.id.in_(ids)))
        await db.flush()


async def _cleanup_purged_traces(targets: list[dict[str, Any]]) -> None:
    """SR-14：事务提交成功后清理冷盘 Trace / journal / .secrets.enc（失败仅告警）。"""
    missing_ref_groups: dict[tuple[int, str | None, str | None], list[int]] = {}
    for item in targets:
        project_id = int(item["project_id"])
        execution_id = int(item["execution_id"])
        trace_ref = item.get("trace_ref")
        task_id = int(item["task_id"])
        if trace_ref:
            try:
                await trace_store.delete_execution_trace(
                    project_id=project_id,
                    ref=str(trace_ref),
                    domain_code=item.get("domain_code"),
                    stage=item.get("stage"),
                )
            except Exception:
                logger.warning(
                    "删除任务时清理冷盘 Trace 失败 task=%s execution=%s ref=%s",
                    task_id,
                    execution_id,
                    trace_ref,
                    exc_info=True,
                )
        else:
            key = (project_id, item.get("domain_code"), item.get("stage"))
            missing_ref_groups.setdefault(key, []).append(execution_id)

    for (project_id, domain_code, stage), exec_ids in missing_ref_groups.items():
        try:
            await trace_store.reset_execution_traces_batch(
                project_id=project_id,
                execution_ids=exec_ids,
                domain_code=domain_code,
                stage=stage,
            )
        except Exception:
            logger.warning(
                "删除任务时批量清理无引用冷盘 Trace 失败 project=%s count=%d",
                project_id,
                len(exec_ids),
                exc_info=True,
            )


async def _refresh_purged_case_stats(
    scopes: list[ExecutionStatScope], *, batch_size: int = 100
) -> None:
    """在独立事务内分批重算删除执行记录后的用例执行态读模型。

    统计是派生读模型：单批失败只回滚该批并记录日志，不影响已提交的任务删除，
    也不会让主请求事务进入 ``InFailedSqlTransaction``。``CancelledError`` 必须
    继续抛出，不能被吞掉。
    """
    if not scopes:
        return
    from agent_eval.services.case_workbench.exec_stats import (
        refresh_case_execution_stat_scopes,
    )

    for start in range(0, len(scopes), batch_size):
        chunk = scopes[start : start + batch_size]
        try:
            # R2-P2-07：执行态读模型在 FORCE RLS 下必须有项目上下文；
            # 独立事务使用受控 bypass，避免无请求上下文时更新 0 行 / 被策略拒绝。
            async with open_bypass_session() as stat_db:
                try:
                    for project_id, case_id, environment_ids in chunk:
                        await refresh_case_execution_stat_scopes(
                            stat_db,
                            project_id=project_id,
                            case_id=case_id,
                            environment_ids=environment_ids,
                            commit=False,
                        )
                    await stat_db.commit()
                except asyncio.CancelledError:
                    raise
                except Exception:
                    await stat_db.rollback()
                    raise
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.warning(
                "重算执行态读模型失败 scopes=%s",
                [(project_id, case_id) for project_id, case_id, _ in chunk],
                exc_info=True,
            )


async def _env_name(db: AsyncSession, env_id: int | None) -> str | None:
    if not env_id:
        return None
    return (
        await db.execute(select(Environment.name).where(Environment.id == env_id))
    ).scalar_one_or_none()


class LatestCaseStatus(NamedTuple):
    """每用例最新一次执行的状态行。

    重跑/重试判定只关心状态，按列裁剪避免整行加载 case_snapshot /
    judge_result 等大 JSON 列。
    """

    case_id: int
    status: str


class ChainRootMeta(NamedTuple):
    """任务列表聚合筛选用的轻量根任务字段。"""

    id: int
    status: str
    schedule_source_id: int | None
    schedule_type: str
    repeat_rounds: int
    schedule_active: bool
    last_run_at: datetime | None


async def _latest_by_case(db: AsyncSession, task_id: int) -> dict[int, LatestCaseStatus]:
    """按用例取最新一次执行（只取判定状态）。"""
    latest_ids = (
        select(
            ExecutionRecord.case_id.label("case_id"),
            func.max(ExecutionRecord.id).label("max_id"),
        )
        .where(ExecutionRecord.task_id == task_id)
        .group_by(ExecutionRecord.case_id)
        .subquery()
    )
    rows = await db.execute(
        select(ExecutionRecord.case_id, ExecutionRecord.status).join(
            latest_ids, ExecutionRecord.id == latest_ids.c.max_id
        )
    )
    return {int(case_id): LatestCaseStatus(case_id, status) for case_id, status in rows.all()}


async def _unfinished_case_ids(db: AsyncSession, task: BatchTask) -> list[int]:
    """未完成用例：从未执行、仍在执行，或执行被终止。

    已有最终判定（通过 / 失败 / 异常 / 熔断）的用例不算未完成，
    续做时保持原结果，不重复执行。
    """
    latest = await _latest_by_case(db, task.id)
    unfinished: list[int] = []
    for case_id in task.case_ids or []:
        record = latest.get(int(case_id))
        if record is None or record.status in UNFINISHED_STATUSES:
            unfinished.append(int(case_id))
    return unfinished


class CaseStatusCounts(NamedTuple):
    unfinished: int
    retry_failed: int
    retry_case: int


async def _case_status_counts(
    db: AsyncSession, tasks: list[BatchTask]
) -> dict[int, CaseStatusCounts]:
    """批量计算未完成/可重跑用例数，避免逐条查询。"""
    if not tasks:
        return {}
    task_by_id = {task.id: task for task in tasks}
    task_ids = list(task_by_id)
    latest_ids = (
        select(func.max(ExecutionRecord.id).label("max_id"))
        .where(ExecutionRecord.task_id.in_(task_ids))
        .group_by(ExecutionRecord.task_id, ExecutionRecord.case_id)
        .subquery()
    )
    rows = (
        await db.execute(
            select(
                ExecutionRecord.task_id,
                ExecutionRecord.case_id,
                ExecutionRecord.status,
            ).where(ExecutionRecord.id.in_(select(latest_ids.c.max_id)))
        )
    ).all()
    statuses: dict[int, dict[int, str]] = {task_id: {} for task_id in task_ids}
    for task_id, case_id, status in rows:
        statuses[int(task_id)][int(case_id)] = status

    counts: dict[int, CaseStatusCounts] = {}
    for task_id, task in task_by_id.items():
        latest = statuses.get(task_id, {})
        unfinished = 0
        retry_failed = 0
        retry_case = 0
        for raw_case_id in task.case_ids or []:
            case_id = int(raw_case_id)
            status = latest.get(case_id)
            if status is None or status in UNFINISHED_STATUSES:
                unfinished += 1
            if (
                status is None
                or status in {"RUNNING", "PENDING", "QUEUED"}
                or status in RETRYABLE_STATUSES
            ):
                retry_failed += 1
            if status is not None and status in RETRYABLE_STATUSES:
                retry_case += 1
        counts[task_id] = CaseStatusCounts(
            unfinished=unfinished,
            retry_failed=retry_failed,
            retry_case=retry_case,
        )
    return counts


def _is_chain_root(task: BatchTask) -> bool:
    """连续多轮链的根任务：立即执行或指定时间的多轮计划。

    周期计划（DAILY/WEEKLY）每次触发都是独立批次，不在这里做跨天聚合；
    指定时间计划在首次触发前仍只是一条计划配置，也不参与链状态。
    """
    if task.schedule_source_id is not None:
        return False
    if max(1, int(task.repeat_rounds or 1)) <= 1:
        return False
    if task.schedule_type == TaskScheduleType.SCHEDULED.value:
        return task.last_run_at is not None
    return task.schedule_type == TaskScheduleType.IMMEDIATE.value


async def _chain_states(
    db: AsyncSession, roots: list[BatchTask]
) -> dict[int, ChainState]:
    """批量计算轮次链聚合状态；只查根任务及其派生轮次。"""
    root_map = {task.id: task for task in roots if _is_chain_root(task)}
    if not root_map:
        return {}
    root_ids = list(root_map)
    rows = (
        await db.execute(
            select(
                BatchTask.id,
                BatchTask.schedule_source_id,
                BatchTask.round_index,
                BatchTask.status,
            ).where(
                or_(
                    BatchTask.id.in_(root_ids),
                    BatchTask.schedule_source_id.in_(root_ids),
                )
            )
        )
    ).all()
    grouped: dict[int, list[ChainRound]] = {root_id: [] for root_id in root_ids}
    for row in rows:
        group_id = (
            int(row.schedule_source_id)
            if row.schedule_source_id is not None
            else int(row.id)
        )
        root = root_map.get(group_id)
        if root is None:
            continue
        # 指定时间多轮计划：根行只是计划配置，不是某一轮；
        # 立即执行多轮：根行本身就是第 1 轮，需要纳入聚合。
        if row.id == root.id and root.schedule_type != TaskScheduleType.IMMEDIATE.value:
            continue
        grouped[group_id].append(
            ChainRound(int(row.id), row.round_index, str(row.status))
        )
    return {
        root_id: derive_chain_state(
            schedule_active=bool(root.schedule_active),
            repeat_rounds=max(1, int(root.repeat_rounds or 1)),
            rounds=grouped[root_id],
        )
        for root_id, root in root_map.items()
    }


async def _active_run_statuses(
    db: AsyncSession, plan_ids: list[int]
) -> dict[int, tuple[int, str]]:
    """计划行当前是否有运行中的派生批次（取最近一条 PENDING/RUNNING 的 (run_id, status)）。"""
    if not plan_ids:
        return {}
    rows = (
        await db.execute(
            select(BatchTask.schedule_source_id, BatchTask.id, BatchTask.status)
            .where(
                BatchTask.schedule_source_id.in_(plan_ids),
                BatchTask.status.in_(
                    [TaskStatus.PENDING.value, TaskStatus.RUNNING.value]
                ),
            )
            .order_by(BatchTask.id)
        )
    ).all()
    return {
        int(source_id): (int(run_id), str(status))
        for source_id, run_id, status in rows
        if source_id is not None
    }


# 可重试用例按此顺序分组展示，与前端状态标签顺序保持一致
RETRY_STATUS_ORDER = (
    "FAIL",
    "ERROR",
    "MAX_TURNS_EXCEEDED",
    "REPETITION_ABORT",
    "ABORTED",
)


def _case_retry_skip_reason(
    task_case_ids: set[int],
    latest: dict[int, LatestCaseStatus],
    retrying: set[int],
    case_id: int,
) -> str | None:
    """返回该用例不能提交重试的原因；可提交时返回 None。"""
    if case_id not in task_case_ids:
        return "该用例不在当前批次中"
    if case_id in retrying:
        return "该用例已提交重试，请等待执行完成"
    record = latest.get(case_id)
    if record is None:
        return "该用例在当前批次尚无执行记录"
    if record.status in {"RUNNING", "PENDING", "QUEUED"}:
        return "该用例正在执行中，请稍后再试"
    if record.status not in RETRYABLE_STATUSES:
        return "该用例最近一次执行不处于可重试状态"
    return None


async def _task_out(db: AsyncSession, task: BatchTask, *, run_count: int = 0) -> TaskOut:
    counts = (await _case_status_counts(db, [task])).get(
        task.id, CaseStatusCounts(0, 0, 0)
    )
    chain = (await _chain_states(db, [task])).get(task.id)
    active_run_id: int | None = chain.active_run_id if chain else None
    active_run_status: str | None = None
    if _is_plan(task) and chain is None:
        active_row = (
            await db.execute(
                select(BatchTask.id, BatchTask.status)
                .where(
                    BatchTask.schedule_source_id == task.id,
                    BatchTask.status.in_(
                        [TaskStatus.PENDING.value, TaskStatus.RUNNING.value]
                    ),
                )
                .order_by(BatchTask.id.desc())
                .limit(1)
            )
        ).first()
        if active_row is not None:
            active_run_id = int(active_row[0])
            active_run_status = str(active_row[1])
    return task_to_out(
        task,
        env_name=await _env_name(db, task.environment_id),
        run_count=run_count,
        unfinished_cases=counts.unfinished,
        retry_failed_targets=counts.retry_failed,
        retry_case_targets=counts.retry_case,
        retrying_cases=await scheduler.retrying_case_ids_db(task.id, db=db),
        chain_status=chain.status if chain else None,
        active_run_id=active_run_id,
        active_run_status=active_run_status,
        chain_finished_rounds=chain.finished_rounds if chain else 0,
    )


@router.get("", response_model=Page[TaskOut], summary="任务列表")
async def list_tasks(
    status: TaskStatus | None = None,
    schedule_type: TaskScheduleType | None = None,
    keyword: str | None = None,
    include_runs: bool = Query(
        default=False, description="是否包含周期计划派生出的执行任务（默认只列顶层任务）"
    ),
    include_case_ids: bool = Query(
        default=False,
        description="是否在列表项中返回完整 case_ids（默认 False，仅返回 total_cases；详情接口始终返回）",
    ),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=200),
    db: AsyncSession = Depends(get_db),
) -> Page[TaskOut]:
    conditions = []
    if schedule_type:
        conditions.append(BatchTask.schedule_type == schedule_type.value)
    keyword_filter = keyword_condition((BatchTask.name, BatchTask.code), keyword)
    if keyword_filter is not None:
        conditions.append(keyword_filter)
    if not include_runs:
        # 周期计划每次触发派生的子任务不再平铺在列表里，统一到计划详情的“历次执行”。
        conditions.append(BatchTask.schedule_source_id.is_(None))
    if include_runs:
        order_by = (BatchTask.id.desc(),)
    else:
        # 最近触发过的计划置顶；从未触发的按创建时间排。
        order_by = (
            func.coalesce(BatchTask.last_run_at, BatchTask.created_at).desc(),
            BatchTask.id.desc(),
        )

    if status is None:
        total = (
            await db.execute(select(func.count()).select_from(BatchTask).where(*conditions))
        ).scalar_one()
        rows = (
            await db.execute(
                select(BatchTask)
                .where(*conditions)
                .order_by(*order_by)
                .offset((page - 1) * page_size)
                .limit(page_size)
            )
        ).scalars().all()
        active_run_statuses = await _active_run_statuses(
            db, [int(item.id) for item in rows]
        )
    else:
        # 状态筛选要按 chain_status 生效：根行 status 可能是 COMPLETED，
        # 但仍有后续轮次在跑。
        #
        # P2-03：非链根任务（绝大多数行）的展示状态可由 SQL 直接判定（自身 status 或
        # 在途派生批次状态），用 CTE 下推过滤与分页；仅多轮链根（少量）在 Python 中
        # 按轮次聚合状态筛选，再把两份 id 合并后统一 ORDER BY + LIMIT/OFFSET 回表。
        target = status.value
        chain_root_sql = and_(
            BatchTask.schedule_source_id.is_(None),
            BatchTask.repeat_rounds > 1,
            or_(
                BatchTask.schedule_type == TaskScheduleType.IMMEDIATE.value,
                and_(
                    BatchTask.schedule_type == TaskScheduleType.SCHEDULED.value,
                    BatchTask.last_run_at.is_not(None),
                ),
            ),
        )
        active_run = aliased(BatchTask, name="active_run")
        active_run_sql = (
            select(literal(1))
            .select_from(active_run)
            .where(
                active_run.schedule_source_id == BatchTask.id,
                active_run.status.in_([TaskStatus.PENDING.value, TaskStatus.RUNNING.value]),
            )
            .exists()
        )
        matching_run = aliased(BatchTask, name="matching_run")
        active_run_with_status = (
            select(literal(1))
            .select_from(matching_run)
            .where(
                matching_run.schedule_source_id == BatchTask.id,
                matching_run.status.in_([TaskStatus.PENDING.value, TaskStatus.RUNNING.value]),
                matching_run.status == target,
            )
            .exists()
        )
        simple_conditions = [
            *conditions,
            not_(chain_root_sql),
            or_(
                and_(not_(active_run_sql), BatchTask.status == target),
                active_run_with_status,
            ),
        ]
        matched_ids_cte = select(BatchTask.id.label("id")).where(*simple_conditions).cte("matched_ids")
        chain_metas = (
            await db.execute(
                select(
                    BatchTask.id,
                    BatchTask.status,
                    BatchTask.schedule_source_id,
                    BatchTask.schedule_type,
                    BatchTask.repeat_rounds,
                    BatchTask.schedule_active,
                    BatchTask.last_run_at,
                )
                .where(*conditions, chain_root_sql)
            )
        ).all()
        metas = [
            ChainRootMeta(
                id=int(row.id),
                status=str(row.status),
                schedule_source_id=(
                    int(row.schedule_source_id)
                    if row.schedule_source_id is not None
                    else None
                ),
                schedule_type=str(row.schedule_type),
                repeat_rounds=max(1, int(row.repeat_rounds or 1)),
                schedule_active=bool(row.schedule_active),
                last_run_at=row.last_run_at,
            )
            for row in chain_metas
        ]
        chain_states_all = await _chain_states(db, metas)
        active_run_statuses = await _active_run_statuses(db, [meta.id for meta in metas])
        chain_matched = [
            meta.id
            for meta in metas
            if (
                chain_states_all[meta.id].status
                if meta.id in chain_states_all
                else (
                    active_run_statuses[meta.id][1]
                    if meta.id in active_run_statuses
                    else meta.status
                )
            )
            == target
        ]
        if chain_matched:
            chain_values = values(column("id", Integer), name="chain_ids").data(
                [(task_id,) for task_id in chain_matched]
            )
            union_ids = union_all(
                select(matched_ids_cte.c.id), select(chain_values.c.id)
            ).subquery("all_matched_ids")
        else:
            union_ids = matched_ids_cte.alias("all_matched_ids")
        total = int(
            (
                await db.execute(select(func.count()).select_from(union_ids))
            ).scalar_one()
            or 0
        )
        page_rows = (
            await db.execute(
                select(BatchTask)
                .join(union_ids, BatchTask.id == union_ids.c.id)
                .order_by(*order_by)
                .offset((page - 1) * page_size)
                .limit(page_size)
            )
        ).scalars().all()
        rows = page_rows
    # 只查当前页任务引用的环境，避免每次列表都整表加载 environment。
    env_ids = {item.environment_id for item in rows if item.environment_id}
    env_names: dict[int, str] = {}
    if env_ids:
        env_names = {
            int(env_id): str(name)
            for env_id, name in (
                await db.execute(
                    select(Environment.id, Environment.name).where(
                        Environment.id.in_(env_ids)
                    )
                )
            ).all()
        }
    run_counts: dict[int, int] = {}
    # 顶层任务可能派生出执行：周期计划每次触发一次，连续多轮任务每轮一次
    plan_ids = [item.id for item in rows]
    if plan_ids:
        count_rows = (
            await db.execute(
                select(BatchTask.schedule_source_id, func.count())
                .where(BatchTask.schedule_source_id.in_(plan_ids))
                .group_by(BatchTask.schedule_source_id)
            )
        ).all()
        run_counts = {
            int(source_id): int(count)
            for source_id, count in count_rows
            if source_id is not None
        }
    status_counts = await _case_status_counts(
        db, [item for item in rows if not _is_plan(item)]
    )
    chain_states = (
        {
            int(item.id): chain_states_all[int(item.id)]
            for item in rows
            if int(item.id) in chain_states_all
        }
        if status is not None
        else await _chain_states(db, list(rows))
    )
    retrying_map = await scheduler.retrying_case_ids_map_db(
        db, [int(item.id) for item in rows]
    )
    return Page[TaskOut](
        items=[
            task_to_out(
                item,
                env_name=env_names.get(item.environment_id or 0),
                run_count=run_counts.get(item.id, 0),
                unfinished_cases=status_counts.get(
                    item.id, CaseStatusCounts(0, 0, 0)
                ).unfinished,
                retry_failed_targets=status_counts.get(
                    item.id, CaseStatusCounts(0, 0, 0)
                ).retry_failed,
                retry_case_targets=status_counts.get(
                    item.id, CaseStatusCounts(0, 0, 0)
                ).retry_case,
                retrying_cases=retrying_map.get(int(item.id), []),
                chain_status=(
                    chain_states[item.id].status if item.id in chain_states else None
                ),
                active_run_id=(
                    chain_states[item.id].active_run_id
                    if item.id in chain_states
                    else (
                        active_run_statuses[item.id][0]
                        if _is_plan(item) and item.id in active_run_statuses
                        else None
                    )
                ),
                chain_finished_rounds=(
                    chain_states[item.id].finished_rounds
                    if item.id in chain_states
                    else 0
                ),
                active_run_status=(
                    active_run_statuses[item.id][1]
                    if _is_plan(item)
                    and item.id not in chain_states
                    and item.id in active_run_statuses
                    else None
                ),
                include_case_ids=include_case_ids,
            )
            for item in rows
        ],
        total=int(total),
        page=page,
        page_size=page_size,
    )


@router.post(
    "",
    response_model=TaskOut,
    summary="创建批量任务",
    dependencies=[Depends(require_permission("task:create"))],
)
async def create_task(
    payload: TaskCreate,
    db: AsyncSession = Depends(get_db),
    operator: str = Depends(get_current_operator),
    user: CurrentUser = Depends(get_current_user),
) -> TaskOut:
    if payload.case_scope == "ALL_ACTIVE":
        case_ids = list(
            (
                await db.execute(
                    select(TestCase.id)
                    .where(TestCase.deleted_at.is_(None), TestCase.status == "ACTIVE")
                    .order_by(TestCase.id)
                )
            )
            .scalars()
            .all()
        )
        if not case_ids:
            raise ValidationError("用例库中没有启用用例，请先在用例资产中启用后再批量执行")
    else:
        case_ids = list(dict.fromkeys(payload.case_ids))
        if not case_ids:
            raise ValidationError("请至少选择一条用例，或选择“全部启用用例”执行范围")

    cases = (
        await db.execute(
            select(TestCase.id, TestCase.code, TestCase.status).where(
                TestCase.id.in_(case_ids), TestCase.deleted_at.is_(None)
            )
        )
    ).all()
    found = {int(row.id) for row in cases}
    missing = [case_id for case_id in case_ids if case_id not in found]
    if missing:
        raise ValidationError(f"以下用例不存在或已删除: {missing}")
    disabled = [str(row.code) for row in cases if row.status != "ACTIVE"]
    if disabled:
        raise ValidationError(f"以下用例未启用: {', '.join(disabled)}")

    environment_id = payload.environment_id
    if environment_id:
        env = await db.get(Environment, environment_id)
        if env is None or not env.is_active:
            # ARCH-001 §4.4 铁律 1：跨项目不可见但开启了 allow_dev_debug 的 QA 环境 → 显式 403（禁止批量任务借用）
            async with temporary_bypass_rls(db):
                debug_env = (
                    await db.execute(
                        select(Environment.id, Environment.project_id).where(
                            Environment.id == environment_id,
                            Environment.allow_dev_debug.is_(True),
                            Environment.project_id != current_project_id_var.get(),
                        )
                    )
                ).first()
            if debug_env is not None:
                raise ForbiddenError(
                    "开启 allow_dev_debug 的 QA 环境仅供同域 DEV 单条调试代理，禁止被批量任务引用"
                )
            raise ValidationError("指定环境不存在或已停用")
        assert_environment_access(env, user)
        if env.allow_dev_debug and env.project_id != current_project_id_var.get():
            raise ForbiddenError(
                "开启 allow_dev_debug 的 QA 环境仅供同域 DEV 单条调试代理，禁止被批量任务引用"
            )

    # 新字段未传时沿用旧的环境重试配置，保证旧客户端行为不变；
    # 旧字段同步写入，便于旧版本接口与历史导出继续读取。
    retry_on_error = (
        payload.retry_on_error
        if payload.retry_on_error is not None
        else payload.retry_on_env_error
    )
    max_error_retries = (
        payload.max_error_retries
        if payload.max_error_retries is not None
        else payload.max_env_retries
    )

    # 立即执行的连续多轮：任务自身就是第一轮，名称与其他轮次保持一致带上轮次标识；
    # 定时/周期计划的计划行本身不是某一轮，仍保留原名称。
    task_name = payload.name
    if (
        payload.schedule_type == TaskScheduleType.IMMEDIATE
        and payload.repeat_rounds > 1
    ):
        task_name = round_task_name(payload.name, 1, payload.repeat_rounds)

    task = BatchTask(
        code=_generate_code(),
        name=task_name,
        description=payload.description,
        status=(
            TaskStatus.PENDING
            if payload.schedule_type == TaskScheduleType.IMMEDIATE
            else TaskStatus.SCHEDULED
        ),
        task_role="RUN" if payload.schedule_type == TaskScheduleType.IMMEDIATE else "PLAN",
        control_state="RUNNING",
        start_requested_at=(
            now()
            if payload.auto_start
            and payload.schedule_type == TaskScheduleType.IMMEDIATE
            else None
        ),
        environment_id=environment_id,
        case_ids=case_ids,
        total_cases=len(case_ids),
        concurrency=payload.concurrency,
        qps_limit=payload.qps_limit,
        retry_on_env_error=retry_on_error,
        max_env_retries=max_error_retries,
        retry_on_error=retry_on_error,
        max_error_retries=max_error_retries,
        retry_backoff_seconds=payload.retry_backoff_seconds,
        enable_self_check=payload.enable_self_check,
        schedule_type=payload.schedule_type.value,
        scheduled_at=payload.scheduled_at,
        schedule_time=payload.schedule_time,
        schedule_weekdays=payload.schedule_weekdays or None,
        schedule_timezone=payload.schedule_timezone,
        # 仅定时/周期计划或立即多轮需要激活标记；普通单轮 IMMEDIATE 保持 False
        schedule_active=(
            payload.schedule_type != TaskScheduleType.IMMEDIATE
            or payload.repeat_rounds > 1
        ),
        repeat_rounds=payload.repeat_rounds,
        round_index=1,
        next_run_at=initial_next_run(
            schedule_type=payload.schedule_type.value,
            scheduled_at=payload.scheduled_at,
            schedule_time=payload.schedule_time,
            schedule_weekdays=payload.schedule_weekdays,
            schedule_timezone=payload.schedule_timezone,
        ),
        created_by=operator,
    )
    db.add(task)
    # P3-05：编码唯一键碰撞（极端并发）时自动重试，最多 3 次
    for attempt in range(3):
        try:
            await db.commit()
            break
        except IntegrityError as exc:
            await db.rollback()
            if attempt == 2:
                raise ConflictError("任务编码生成冲突，请重试") from exc
            task.code = _generate_code()
            db.add(task)
    await db.refresh(task)
    # 定时/周期计划注册后由后台派发；只有立即执行才在创建时入队
    if payload.auto_start and payload.schedule_type == TaskScheduleType.IMMEDIATE:
        await request_task_start(task.id)
        await db.refresh(task)
    # 新任务（尤其是 PENDING / SCHEDULED）也广播一次，其他已打开的任务列表无需刷新即可出现。
    await scheduler.publish_status(task.id)
    return await _task_out(db, task)


@router.get("/{task_id}", response_model=TaskOut, summary="任务详情")
async def get_task(task_id: int, db: AsyncSession = Depends(get_db)) -> TaskOut:
    task = await _get_task(db, task_id)
    return await _task_out(db, task)


async def _task_delete_block_reason(db: AsyncSession, task: BatchTask) -> str | None:
    """删除前置校验：单删/批删共用，返回不可删除原因（None 表示可删）。"""
    if task.status in {TaskStatus.PENDING.value, TaskStatus.RUNNING.value}:
        return "任务等待启动或正在执行，请先终止后再删除"
    if str(task.control_state) == ControlState.ABORTING.value:
        return "任务正在终止中，请稍后再删除"
    has_retry = await db.scalar(
        select(CaseRetryQueue.id)
        .where(
            CaseRetryQueue.task_id == task.id,
            CaseRetryQueue.status.in_(("QUEUED", "RUNNING")),
        )
        .limit(1)
    )
    if has_retry is not None:
        return "任务仍有排队或执行中的单用例重试，请稍后再删除"
    has_active_derived = await db.scalar(
        select(BatchTask.id)
        .where(
            or_(
                BatchTask.schedule_source_id == task.id,
                BatchTask.round_prev_id == task.id,
            ),
            BatchTask.status.in_(
                (TaskStatus.PENDING.value, TaskStatus.RUNNING.value)
            ),
        )
        .limit(1)
    )
    if has_active_derived is not None:
        return "该任务仍有派生批次在执行或等待启动，请先停止后再删除"
    return None


@router.post(
    "/batch-delete",
    response_model=TaskBatchDeleteResult,
    summary="批量删除批量任务",
    dependencies=[Depends(require_permission("task:delete"))],
)
async def batch_delete_tasks(
    payload: TaskBatchDeleteRequest,
    db: AsyncSession = Depends(get_db),
) -> TaskBatchDeleteResult:
    """批量硬删除任务及其执行明细。

    语义：逐任务独立事务提交（partial success）。不可删除（执行中/等待启动/
    仍有在途重试或派生批次）的任务不会中断整批，单独归入 skipped 并说明原因；
    不存在或查询后被并发删除的 id 归入 missing。调用方应分别处理三类结果。
    """
    task_ids = list(dict.fromkeys(int(task_id) for task_id in payload.ids))
    existing_ids = set(
        (
            await db.execute(
                select(BatchTask.id).where(BatchTask.id.in_(task_ids))
            )
        )
        .scalars()
        .all()
    )
    deleted_ids: list[int] = []
    skipped: list[TaskBatchDeleteSkipped] = []
    missing: list[int] = [
        task_id for task_id in task_ids if task_id not in existing_ids
    ]
    for task_id in task_ids:
        if task_id not in existing_ids:
            continue
        # 逐任务加行锁，避免批量请求长时间持有全部任务锁。
        task = await db.scalar(
            select(BatchTask).where(BatchTask.id == task_id).with_for_update()
        )
        if task is None:
            # R2-P2-07：并发删除导致的“查得到但锁不到”必须计入 missing，
            # 不能静默少删后仍向调用方报告全部成功。
            missing.append(task_id)
            continue
        reason = await _task_delete_block_reason(db, task)
        if reason:
            skipped.append(TaskBatchDeleteSkipped(task_id=task_id, reason=reason))
            await db.rollback()
            continue
        # 先分批清理执行明细，再删任务；派生批次仅解除关联（FK SET NULL），历史保留。
        scopes, trace_targets = await _purge_task_executions(db, task_id)
        await db.execute(
            delete(CaseRetryQueue).where(CaseRetryQueue.task_id == task_id)
        )
        await db.delete(task)
        await db.commit()
        # SR-14：提交成功后再清理冷盘文件，事务回滚绝不丢 Trace。
        await _cleanup_purged_traces(trace_targets)
        # 删除提交后再用独立事务分批重算统计，避免长事务与锁堆积。
        await _refresh_purged_case_stats(scopes)
        deleted_ids.append(task_id)
    for task_id in deleted_ids:
        await control_store.clear(task_id)
    message = f"已删除 {len(deleted_ids)} 个任务"
    if skipped:
        message += f"，{len(skipped)} 个跳过"
    if missing:
        message += f"，{len(missing)} 个不存在或已被并发删除"
    return TaskBatchDeleteResult(
        deleted=len(deleted_ids),
        skipped=skipped,
        missing=missing,
        message=message,
    )


@router.delete(
    "/{task_id}",
    response_model=MessageResponse,
    summary="删除批量任务",
    dependencies=[Depends(require_permission("task:delete"))],
)
async def delete_task(
    task_id: int, db: AsyncSession = Depends(get_db)
) -> MessageResponse:
    """硬删除任务及其执行明细；执行中/等待启动的任务需先终止。"""
    # 行锁防止「检查通过后任务又被调度器拉起」的竞态。
    task = await db.scalar(
        select(BatchTask).where(BatchTask.id == task_id).with_for_update()
    )
    if task is None:
        raise NotFoundError("批量任务不存在")
    reason = await _task_delete_block_reason(db, task)
    if reason:
        raise ConflictError(reason)
    code = task.code
    # 先分批清理执行明细，再删任务；派生批次仅解除关联（FK SET NULL），历史保留。
    scopes, trace_targets = await _purge_task_executions(db, task_id)
    await db.execute(
        delete(CaseRetryQueue).where(CaseRetryQueue.task_id == task_id)
    )
    await db.delete(task)
    await db.commit()
    # SR-14：提交成功后再清理冷盘文件，事务回滚绝不丢 Trace。
    await _cleanup_purged_traces(trace_targets)
    # 删除提交后再用独立事务分批重算统计，避免长事务与锁堆积。
    await _refresh_purged_case_stats(scopes)
    await control_store.clear(task_id)
    return MessageResponse(message=f"任务 {code} 已删除")


def _is_plan(task: BatchTask) -> bool:
    """计划配置行：只保存调度配置，永不执行。

    历史数据在迁移中已回填 task_role；若遇到未回填的行，按旧语义兜底。
    """
    role = getattr(task, "task_role", None)
    if role:
        return role == "PLAN"
    return task.schedule_type != TaskScheduleType.IMMEDIATE.value


def _is_run(task: BatchTask) -> bool:
    return not _is_plan(task)


def _is_plan_root(task: BatchTask) -> bool:
    """可停止的计划根：PLAN 行，或立即执行的连续多轮链根。"""
    if task.schedule_source_id is not None:
        return False
    if _is_plan(task):
        return True
    return max(1, int(task.repeat_rounds or 1)) > 1


async def _plan_inflight_tasks(db: AsyncSession, plan_id: int) -> list[BatchTask]:
    """计划根任务自身或其派生批次中仍在等待/执行的记录。"""
    rows = await db.execute(
        select(BatchTask).where(
            or_(BatchTask.id == plan_id, BatchTask.schedule_source_id == plan_id),
            BatchTask.status.in_([TaskStatus.PENDING, TaskStatus.RUNNING]),
        )
    )
    return list(rows.scalars().all())


async def _trigger_plan(db: AsyncSession, task: BatchTask) -> BatchTask:
    """立即执行一次计划：任何计划都克隆独立执行行，计划行永不执行（加派发锁与行锁防并发重入）。"""
    lock_name = plan_dispatch_lock_name(int(task.id))
    lock_token = uuid.uuid4().hex
    if not await control_store.acquire_lock(
        lock_name, lock_token, PLAN_TRIGGER_LOCK_SECONDS
    ):
        raise ConflictError("该计划正在派发中，请勿重复点击")
    try:
        # 与后台派发、停止计划共用行锁，避免并发手动触发/派发重复克隆。
        task = await db.scalar(
            select(BatchTask)
            .where(BatchTask.id == task.id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if task is None:
            raise NotFoundError("批量任务不存在")
        if not _is_plan(task):
            raise ConflictError("当前任务不是计划任务")
        # 计划被停止后必须先重新启用，任何类型都不能绕过。
        if not task.schedule_active or task.status == TaskStatus.ABORTED:
            raise ConflictError("计划已停止，请先启用计划再立即执行")
        # 一次性/指定时间计划只允许在待触发状态手动执行一次；周期计划可重复。
        if (
            task.schedule_type != TaskScheduleType.DAILY.value
            and task.schedule_type != TaskScheduleType.WEEKLY.value
            and task.status != TaskStatus.SCHEDULED
        ):
            raise ConflictError("该一次性计划已执行过，请重新创建或调整计划时间")

        # 同一计划同时只允许一个执行链：周期计划 / 连续多轮都不能手动叠加批次。
        inflight = await _plan_inflight_tasks(db, task.id)
        if inflight:
            raise ConflictError("该计划仍有排队/执行中的批次，请等待本次执行完成")
        # 轮次间隙保护：上一轮已 COMPLETED 但尚未跑满 repeat_rounds 时同样禁止手动叠链。
        latest_round_row = (
            await db.execute(
                select(BatchTask.status, BatchTask.round_index, BatchTask.repeat_rounds)
                .where(BatchTask.schedule_source_id == task.id)
                .order_by(BatchTask.id.desc())
                .limit(1)
            )
        ).first()
        if (
            latest_round_row is not None
            and str(latest_round_row[0]) == TaskStatus.COMPLETED.value
            and max(1, int(latest_round_row[1] or 1))
            < max(1, int(latest_round_row[2] or 1))
        ):
            raise ConflictError("该计划上一轮次链尚未跑满，请等待当前链结束或先停止计划")

        total = max(1, int(task.repeat_rounds or 1))
        current = now()
        run = clone_for_run(task, current=current)
        db.add(run)
        await db.flush()
        task.last_run_at = current
        if task.schedule_type == TaskScheduleType.SCHEDULED.value:
            # 指定时间计划触发后收口为配置行；多轮链由派生批次继续表达。
            task.next_run_at = None
            task.schedule_active = total > 1
            task.status = TaskStatus.COMPLETED
            task.control_state = ControlState.FINISHED.value
            task.finished_at = current
        # DAILY/WEEKLY：计划行继续保持在 SCHEDULED，next_run_at 不因手动执行而推进。
        await db.commit()
        await scheduler.publish_status(task.id)
        await db.refresh(run)
        await request_task_start(run.id)
        return run
    finally:
        await control_store.release_lock(lock_name, lock_token)



@router.post(
    "/{task_id}/start",
    response_model=MessageResponse,
    summary="启动任务",
    dependencies=[Depends(require_permission("task:create"))],
)
async def start_task(task_id: int, db: AsyncSession = Depends(get_db)) -> MessageResponse:
    task = await _get_task(db, task_id)
    if _is_plan(task):
        run = await _trigger_plan(db, task)
        return MessageResponse(message=f"已按计划立即执行一次：{run.code}")
    if task.status != TaskStatus.PENDING:
        raise ConflictError("只有等待中的任务可以启动；已完成/已终止任务请使用重跑或续做")
    started = await request_task_start(task_id)
    if not started:
        raise ConflictError("任务已在运行中")
    return MessageResponse(message="任务已启动")


@router.post(
    "/{task_id}/run-now",
    response_model=TaskOut,
    summary="立即执行一次定时计划",
    dependencies=[Depends(require_permission("task:create"))],
)
async def run_task_now(task_id: int, db: AsyncSession = Depends(get_db)) -> TaskOut:
    task = await _get_task(db, task_id)
    if _is_plan(task):
        run = await _trigger_plan(db, task)
    else:
        if task.status != TaskStatus.PENDING:
            raise ConflictError("只有等待中的任务可以立即执行；已完成/已终止任务请使用重跑或续做")
        if not await request_task_start(task.id):
            raise ConflictError("任务已在运行中")
        run = task
    await db.refresh(run)
    return await _task_out(db, run)


@router.put(
    "/{task_id}/schedule",
    response_model=TaskOut,
    summary="调整定时计划",
    dependencies=[Depends(require_permission("task:create"))],
)
async def update_schedule(
    task_id: int,
    payload: TaskScheduleUpdate,
    db: AsyncSession = Depends(get_db),
) -> TaskOut:
    task = await _get_task(db, task_id)
    if not _is_plan(task):
        raise ConflictError("当前任务为立即执行，请新建任务时选择定时执行方式")
    # 与派发共用行锁，避免“调整计划”和“到点派发”交叉。
    task = await db.scalar(
        select(BatchTask)
        .where(BatchTask.id == task.id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if task is None:
        raise NotFoundError("批量任务不存在")
    if scheduler.is_running(task.id) or await control_store.is_locked(
        control_store.lock_key(task.id)
    ):
        raise ConflictError("任务正在运行，无法调整计划")
    inflight = await _plan_inflight_tasks(db, task.id)
    if inflight:
        raise ConflictError("该计划仍有排队/执行中的批次，请先停止计划再调整")
    if (
        task.schedule_type == TaskScheduleType.SCHEDULED.value
        and (task.status == TaskStatus.COMPLETED or task.last_run_at is not None)
    ):
        raise ConflictError("该计划已触发过，请复制任务新建，不支持原地重新排期")

    schedule_type = (
        payload.schedule_type.value if payload.schedule_type else task.schedule_type
    )
    if schedule_type == TaskScheduleType.IMMEDIATE.value:
        raise ValidationError("定时计划不支持调整为立即执行（IMMEDIATE）")
    scheduled_at = task.scheduled_at
    schedule_time = task.schedule_time
    weekdays = list(task.schedule_weekdays or [])

    if schedule_type == TaskScheduleType.SCHEDULED.value:
        moment = normalize_local(payload.scheduled_at) or (
            task.scheduled_at if payload.scheduled_at is None else None
        )
        if moment is None:
            raise ValidationError("指定时间执行必须填写执行时间")
        if moment <= now():
            raise ValidationError("指定执行时间必须晚于当前时间")
        scheduled_at, schedule_time, weekdays = moment, None, []
    else:
        if payload.schedule_time is not None:
            schedule_time = payload.schedule_time
        if not schedule_time:
            raise ValidationError("周期执行必须填写执行时刻")
        try:
            parse_time_text(schedule_time)
        except ValueError as exc:
            raise ValidationError(str(exc)) from exc
        scheduled_at = None
        if schedule_type == TaskScheduleType.WEEKLY:
            if payload.schedule_weekdays is not None:
                weekdays = payload.schedule_weekdays
            try:
                weekdays = normalize_weekdays(weekdays)
            except ValueError as exc:
                raise ValidationError(str(exc)) from exc
        else:
            weekdays = []

    task.schedule_type = schedule_type
    task.scheduled_at = scheduled_at
    task.schedule_time = schedule_time
    task.schedule_weekdays = weekdays or None
    # P2-18：仅周期计划保留时区；一次性 / 立即执行清空。
    # R1-A19：用 model_fields_set 区分「未传」与「显式 null」：
    # 未传时保留原时区（局部更新/启停切换不漂移）；显式 null 或切非周期类型才清空。
    if schedule_type not in PERIODIC_SCHEDULE_TYPES:
        schedule_timezone = None
    elif "schedule_timezone" in payload.model_fields_set:
        schedule_timezone = payload.schedule_timezone
    else:
        schedule_timezone = task.schedule_timezone
    task.schedule_timezone = schedule_timezone
    # 未显式传 active 时保持现状：避免「只编辑时间的调用静默重启已停计划」。
    # 注意 activate 分支要求显式传 active=true（或原本就是激活态的编辑）。
    task.schedule_active = payload.active if payload.active is not None else task.schedule_active
    if task.schedule_active:
        task.next_run_at = initial_next_run(
            schedule_type=schedule_type,
            scheduled_at=scheduled_at,
            schedule_time=schedule_time,
            schedule_weekdays=weekdays,
            schedule_timezone=schedule_timezone,
        )
        task.status = TaskStatus.SCHEDULED
        task.control_state = "RUNNING"
        task.finished_at = None
        task.error_message = None
    else:
        task.next_run_at = None
        if task.status == TaskStatus.SCHEDULED:
            task.status = TaskStatus.ABORTED
            task.control_state = "ABORTED"
    await db.commit()
    await db.refresh(task)
    await control_store.set_state(task.id, str(task.control_state))
    await scheduler.publish_status(task.id)
    return await _task_out(db, task)


@router.put(
    "/{task_id}/runtime-config",
    response_model=TaskOut,
    summary="调整任务运行态配置",
    dependencies=[Depends(require_permission("task:stop"))],
)
async def update_runtime_config(
    task_id: int,
    payload: TaskRuntimeUpdate,
    db: AsyncSession = Depends(get_db),
    operator: str = Depends(get_current_operator),
) -> TaskOut:
    """执行中调整并发、QPS、重试与自检配置；调度器下个刷新周期生效。"""
    task = await _get_task(db, task_id)
    allowed = {
        TaskStatus.RUNNING.value,
        TaskStatus.PENDING.value,
        TaskStatus.SCHEDULED.value,
    }
    active_oneshot_multiround = (
        task.schedule_type == TaskScheduleType.SCHEDULED.value
        and bool(task.schedule_active)
        and max(1, int(task.repeat_rounds or 1)) > 1
    )
    if task.status not in allowed and not active_oneshot_multiround:
        raise ConflictError("只有运行中/等待中的任务可以调整运行态配置")
    changes = payload.model_dump(exclude_unset=True, exclude_none=True)
    if not changes:
        raise ValidationError("没有需要调整的运行态配置")

    def _apply_runtime(target: BatchTask) -> None:
        if "concurrency" in changes:
            target.concurrency = int(changes["concurrency"])
        if "qps_limit" in changes:
            target.qps_limit = float(changes["qps_limit"])
        if "retry_on_error" in changes:
            value = bool(changes["retry_on_error"])
            target.retry_on_error = value
            target.retry_on_env_error = value
        elif "retry_on_env_error" in changes:
            value = bool(changes["retry_on_env_error"])
            target.retry_on_error = value
            target.retry_on_env_error = value
        if "max_error_retries" in changes:
            value = int(changes["max_error_retries"])
            target.max_error_retries = value
            target.max_env_retries = value
        elif "max_env_retries" in changes:
            value = int(changes["max_env_retries"])
            target.max_error_retries = value
            target.max_env_retries = value
        if "retry_backoff_seconds" in changes:
            target.retry_backoff_seconds = float(changes["retry_backoff_seconds"])
        if "enable_self_check" in changes:
            target.enable_self_check = bool(changes["enable_self_check"])

    _apply_runtime(task)
    notified_ids: list[int] = [int(task.id)]
    # 若调整的是计划根（PLAN），同步传播到当前在途（PENDING/RUNNING）派生批次，
    # 确保正在跑的轮次与后续派生轮次立即生效。
    if _is_plan(task):
        active_children = await _plan_inflight_tasks(db, task.id)
        for child in active_children:
            _apply_runtime(child)
            notified_ids.append(int(child.id))

    await db.commit()
    await db.refresh(task)
    for target_id in notified_ids:
        scheduler.notify_runtime_config(target_id)
        await scheduler.publish_status(target_id)
    logger.info(
        "运行态配置调整 task=%s propagated=%s operator=%s changes=%s",
        task_id,
        notified_ids,
        operator,
        changes,
    )
    return await _task_out(db, task)


@router.post(
    "/{task_id}/abort",
    response_model=MessageResponse,
    summary="终止任务",
    dependencies=[Depends(require_permission("task:stop"))],
)
async def abort_task(task_id: int, db: AsyncSession = Depends(get_db)) -> MessageResponse:
    task = await _get_task(db, task_id)
    if _is_plan_root(task):
        # 计划行或连续多轮链根：终止等同于“停止计划”，同时取消后续轮次，
        # 避免出现“当前轮终止但链仍继续”的半停止状态。
        await stop_plan(task_id, db)
        return MessageResponse(message="计划/链已停止，当前批次已终止")
    if task.status not in {TaskStatus.PENDING, TaskStatus.RUNNING}:
        raise ConflictError("任务已结束，无需终止")
    await scheduler.abort(task_id)
    return MessageResponse(message="终止指令已下发")


@router.post(
    "/{task_id}/stop-plan",
    response_model=TaskOut,
    summary="停止计划",
    dependencies=[Depends(require_permission("task:stop"))],
)
async def stop_plan(task_id: int, db: AsyncSession = Depends(get_db)) -> TaskOut:
    """停止计划：终止当前批次，并取消后续触发/剩余轮次。

    计划行或链根会被标记为停止；所有在途（PENDING/RUNNING）派生批次
    都会下发终止指令，避免出现“计划已停止但批次仍在跑”的矛盾。
    """
    task = await _get_task(db, task_id)
    # 与派发共用行锁：先锁计划行，再读在途批次，避免停止与派发交叉。
    task = await db.scalar(
        select(BatchTask)
        .where(BatchTask.id == task.id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if task is None:
        raise NotFoundError("批量任务不存在")
    if not _is_plan_root(task):
        raise ConflictError("当前任务不是计划任务，请在任务运行中使用终止")

    inflight_before = await _plan_inflight_tasks(db, task.id)
    if not task.schedule_active and task.status == TaskStatus.ABORTED and not inflight_before:
        raise ConflictError("计划已停止")
    if (
        task.status in {TaskStatus.COMPLETED, TaskStatus.FAILED}
        and not task.schedule_active
        and not inflight_before
    ):
        raise ConflictError("计划已结束，无需停止")

    # 先持久化关闭 schedule_active 再查在途批次，避免查完与提交之间新派生出下一轮漏停
    task.schedule_active = False
    task.next_run_at = None
    if task.status == TaskStatus.SCHEDULED:
        task.status = TaskStatus.ABORTED
        task.control_state = ControlState.ABORTED.value
        task.finished_at = now()
    elif task.status in {TaskStatus.COMPLETED, TaskStatus.FAILED}:
        # 计划行本身已完成/异常、链或派生批次仍在跑：保留历史状态，标记链已停止。
        task.control_state = ControlState.ABORTED.value
    # 周期多轮计划停止时，将所有尚未派生子轮的尾部轮次（含在途/失败/已终止/刚完成）
    # 截断到当前 round_index，既不破坏已有子轮的历史轮次元数据，也杜绝重新启用周期
    # 计划后复活已停止的历史轮次链（P1-2）。
    if (
        str(task.schedule_type) in {TaskScheduleType.DAILY.value, TaskScheduleType.WEEKLY.value}
        and max(1, int(task.repeat_rounds or 1)) > 1
    ):
        child_alias = aliased(BatchTask)
        has_child = exists(
            select(child_alias.id).where(child_alias.round_prev_id == BatchTask.id)
        )
        incomplete_tail_rounds = (
            await db.execute(
                select(BatchTask).where(
                    BatchTask.schedule_source_id == task.id,
                    BatchTask.repeat_rounds > BatchTask.round_index,
                    ~has_child,
                )
            )
        ).scalars().all()
        for rd in incomplete_tail_rounds:
            rd.repeat_rounds = max(1, int(rd.round_index or 1))
    await db.commit()
    await control_store.set_state(task.id, str(task.control_state))
    await scheduler.publish_status(task.id)

    # D1：停止计划级联终止当前/待执行的批次（含 RUN 链根自身）。
    inflight = await _plan_inflight_tasks(db, task.id)
    for run in inflight:
        try:
            await scheduler.abort(run.id)
        except Exception:
            logger.exception("停止计划时终止派生批次失败 task=%s plan=%s", run.id, task.id)

    await db.refresh(task)
    return await _task_out(db, task)


@router.post(
    "/{task_id}/retry-failed",
    response_model=MessageResponse,
    summary="失败用例断点重跑",
    dependencies=[Depends(require_permission("execution:retry"))],
)
async def retry_failed(task_id: int, db: AsyncSession = Depends(get_db)) -> MessageResponse:
    task = await _get_task(db, task_id)
    if _is_plan(task):
        raise ConflictError("计划配置行不支持失败重跑，请在其历次执行中选择批次")
    if task.status not in {
        TaskStatus.COMPLETED,
        TaskStatus.ABORTED,
        TaskStatus.FAILED,
    }:
        raise ConflictError("仅已结束/已终止/异常结束的任务支持失败重跑")
    if scheduler.is_running(task_id):
        raise ConflictError("任务正在运行，无法发起重跑")
    latest = await _latest_by_case(db, task_id)
    targets: list[int] = []
    for case_id in task.case_ids or []:
        record = latest.get(int(case_id))
        # 没跑过、卡在执行中，以及失败/异常/熔断/已终止的用例都纳入重跑。
        if (
            record is None
            or record.status in {"RUNNING", "PENDING", "QUEUED"}
            or record.status in RETRYABLE_STATUSES
        ):
            targets.append(int(case_id))
    if not targets:
        raise ConflictError("没有可重跑的失败/异常用例")
    # 不在此处预写 RUNNING：状态翻转统一由调度器 worker 执行。若先落库再
    # start，并发终止会落在两者之间（终止端点看到 RUNNING 会放行，而 worker
    # 只拦 ABORTING），导致终止意图丢失、任务照跑；交由 worker 翻转后，
    # 终止端点对「已结束任务」的守卫在所有时序下都成立。
    if not await request_task_start(task_id, retry_failed=True):
        raise ConflictError("任务已在运行中")
    return MessageResponse(
        message=f"已提交 {len(targets)} 条失败/未完成用例的重跑（按用例取最新一次）"
    )


@router.post(
    "/{task_id}/continue-rounds",
    response_model=TaskOut,
    summary="跳过失败轮，继续剩余轮次",
    dependencies=[Depends(require_permission("execution:retry"))],
)
async def continue_rounds(task_id: int, db: AsyncSession = Depends(get_db)) -> TaskOut:
    """用户显式跳过一次 FAILED 轮，派生并启动后续轮次。

    失败轮的结果保留，不重跑；这是 D3 的“默认失败即停 + 显式继续”动作。
    """
    task = await _get_task(db, task_id)
    if _is_plan(task):
        raise ConflictError("请选择失败的具体执行轮次再继续剩余轮次")
    if task.status != TaskStatus.FAILED:
        raise ConflictError("只有 FAILED 轮次支持跳过并继续剩余轮次")
    if max(1, int(task.round_index or 1)) >= max(1, int(task.repeat_rounds or 1)):
        raise ConflictError("已经是最后一轮，没有剩余轮次")
    run_id = await scheduler.continue_failed_round(task_id)
    if run_id is None:
        raise ConflictError("无法继续剩余轮次，请检查计划是否已停止")
    run = await _get_task(db, run_id)
    return await _task_out(db, run)


@router.post(
    "/{task_id}/resume",
    response_model=MessageResponse,
    summary="续做未完成用例",
    dependencies=[Depends(require_permission("execution:retry"))],
)
async def resume_task(task_id: int, db: AsyncSession = Depends(get_db)) -> MessageResponse:
    """终止或异常结束后，从未完成处继续执行。

    与「失败重跑」的区别：续做只补跑未执行 / 执行中 / 被终止的用例，
    已有最终判定的用例（含失败）保持原结果，不会被重新执行。
    """
    task = await _get_task(db, task_id)
    if not _is_run(task):
        raise ConflictError("计划配置行不支持整体续做，请在其历次执行中选择批次续做")
    if scheduler.is_running(task_id):
        raise ConflictError("任务正在运行，无法发起续做")
    if task.status not in {TaskStatus.ABORTED, TaskStatus.FAILED}:
        raise ConflictError("仅已终止或异常结束的任务支持续做")
    unfinished = await _unfinished_case_ids(db, task)
    if not unfinished:
        raise ConflictError(
            "所有用例都已有最终结果，无需续做；如需重跑失败用例请使用「失败重跑」"
        )
    # 同「失败重跑」：不预写 RUNNING，由 worker 统一翻转，保证并发终止意图不丢。
    if not await request_task_start(task_id, resume=True):
        raise ConflictError("任务已在运行中")
    return MessageResponse(
        message=(
            f"已续做 {len(unfinished)} 条未完成用例，"
            "已完成/已判定的用例结果保持不变"
        )
    )


@router.get(
    "/{task_id}/retry-candidates",
    response_model=TaskRetryCandidates,
    summary="可重试用例（按状态分组）",
)
async def retry_candidates(
    task_id: int, db: AsyncSession = Depends(get_db)
) -> TaskRetryCandidates:
    """汇总当前批次中可单用例重试的条目，供前端「按状态勾选」。"""
    task = await _get_task(db, task_id)
    latest = await _latest_by_case(db, task_id)
    retrying = set(await scheduler.retrying_case_ids_db(task_id, db=db))
    buckets: dict[str, list[int]] = {}
    for raw in task.case_ids or []:
        case_id = int(raw)
        record = latest.get(case_id)
        if record is None or case_id in retrying:
            continue
        if record.status not in RETRYABLE_STATUSES:
            continue
        buckets.setdefault(str(record.status), []).append(case_id)
    groups = [
        RetryCandidateGroup(status=status, case_ids=buckets[status])
        for status in RETRY_STATUS_ORDER
        if buckets.get(status)
    ]
    # 兜底：新增状态未列入排序时也要出现在结果里，避免「有候选但勾不到」。
    for status, case_ids in buckets.items():
        if status not in RETRY_STATUS_ORDER:
            groups.append(RetryCandidateGroup(status=status, case_ids=case_ids))
    return TaskRetryCandidates(
        groups=groups,
        total=sum(len(case_ids) for case_ids in buckets.values()),
        retrying_cases=sorted(retrying),
    )


@router.post(
    "/{task_id}/cases/retry",
    response_model=CaseRetryResult,
    summary="批量重试指定用例",
    dependencies=[Depends(require_permission("execution:retry"))],
)
async def retry_cases(
    task_id: int,
    payload: CaseRetryRequest,
    db: AsyncSession = Depends(get_db),
    operator: str = Depends(get_current_operator),
) -> CaseRetryResult:
    """批量提交单用例重试，由调度器按提交顺序排队执行。

    只有最近一次执行处于失败/异常类状态的用例会被受理；不符合条件的用例
    在 ``skipped`` 中返回原因，不影响同批其他用例。
    """
    task = await _get_task(db, task_id)
    if _is_plan(task):
        raise ConflictError("计划配置行不支持单用例重试，请在其历次执行中选择批次操作")
    if scheduler.is_batch_running(task_id):
        raise ConflictError("任务正在运行，无法发起单用例重试")
    retrying = set(await scheduler.retrying_case_ids_db(task_id, db=db))
    if str(task.status) not in {
        TaskStatus.COMPLETED.value,
        TaskStatus.ABORTED.value,
        TaskStatus.FAILED.value,
    } and not (str(task.status) == TaskStatus.RUNNING.value and retrying):
        raise ConflictError("仅已结束/已终止/异常结束或重试排队中的任务支持单用例重试")
    task_case_ids = {int(item) for item in (task.case_ids or [])}
    latest = await _latest_by_case(db, task_id)
    candidates: list[int] = []
    skipped: list[CaseRetrySkipped] = []
    for case_id in dict.fromkeys(int(item) for item in payload.case_ids):
        reason = _case_retry_skip_reason(task_case_ids, latest, retrying, case_id)
        if reason is not None:
            skipped.append(CaseRetrySkipped(case_id=case_id, reason=reason))
            continue
        candidates.append(case_id)

    accepted = (
        await scheduler.retry_cases(task_id, candidates, requested_by=operator)
        if candidates
        else []
    )
    accepted_set = set(accepted)
    for case_id in candidates:
        if case_id not in accepted_set:
            skipped.append(
                CaseRetrySkipped(
                    case_id=case_id,
                    reason="任务正在运行或已终止，无法发起单用例重试",
                )
            )
    if not accepted:
        reason = skipped[0].reason if skipped else "没有可重试的用例"
        raise ConflictError(reason)
    suffix = f"，跳过 {len(skipped)} 条不符合重试条件的用例" if skipped else ""
    return CaseRetryResult(
        accepted=accepted,
        skipped=skipped,
        retrying_cases=await scheduler.retrying_case_ids_db(task_id, db=db),
        message=f"已提交 {len(accepted)} 条用例重试{suffix}",
    )


@router.post(
    "/{task_id}/cases/{case_id}/retry",
    response_model=MessageResponse,
    summary="批次内单用例重试",
    dependencies=[Depends(require_permission("execution:retry"))],
)
async def retry_case(
    task_id: int,
    case_id: int,
    db: AsyncSession = Depends(get_db),
    operator: str = Depends(get_current_operator),
) -> MessageResponse:
    """在当前批次内单独重跑一条用例，作为该用例的最新一次尝试。

    用于自动重试后仍异常、但仍希望每个用例都有最终状态的场景。
    整批执行期间不允许提交；多条单用例重试可连续提交，由调度器排队顺序执行。
    仅当该用例最近一次执行为失败/异常类状态时允许。
    """
    task = await _get_task(db, task_id)
    if _is_plan(task):
        raise ConflictError("计划配置行不支持单用例重试，请在其历次执行中选择批次操作")
    if scheduler.is_batch_running(task_id):
        raise ConflictError("任务正在运行，无法发起单用例重试")
    if int(case_id) not in {int(item) for item in (task.case_ids or [])}:
        raise NotFoundError("该用例不在当前批次中")
    retrying = set(await scheduler.retrying_case_ids_db(task_id, db=db))
    if str(task.status) not in {
        TaskStatus.COMPLETED.value,
        TaskStatus.ABORTED.value,
        TaskStatus.FAILED.value,
    } and not (str(task.status) == TaskStatus.RUNNING.value and retrying):
        raise ConflictError("仅已结束/已终止/异常结束或重试排队中的任务支持单用例重试")
    if int(case_id) in retrying:
        raise ConflictError("该用例已提交重试，请等待执行完成")
    # 只需要最新一次的状态判定；整行加载会附带 selectin 拉取
    # turns/judges 大 JSON，且该查询可走 ix_execution_task_case 索引。
    latest_status = await db.scalar(
        select(ExecutionRecord.status)
        .where(
            ExecutionRecord.task_id == task_id,
            ExecutionRecord.case_id == case_id,
        )
        .order_by(ExecutionRecord.id.desc())
        .limit(1)
    )
    if latest_status is None:
        raise NotFoundError("该用例在当前批次尚无执行记录")
    if latest_status in {"RUNNING", "PENDING", "QUEUED"}:
        raise ConflictError("该用例正在执行中，请稍后再试")
    if latest_status not in RETRYABLE_STATUSES:
        raise ConflictError("该用例最近一次执行不处于可重试状态")
    if not await scheduler.retry_case(task_id, case_id, requested_by=operator):
        raise ConflictError("任务正在运行或已终止，无法发起单用例重试")
    return MessageResponse(message="已提交单用例重试，结果将实时更新")


#: 批量重拉冷却：与单笔重拉一致，按 ``项目:任务`` 固定窗口限流（多实例一致）。
_TASK_TELEMETRY_REFRESH_LIMIT = 1


@router.post(
    "/{task_id}/telemetry/refresh",
    response_model=TaskTelemetryRefreshResult,
    summary="批量重拉外部调用链",
    # 任务路由的模块级写权限不含 execution:annotate，这里与其他任务级写操作对齐，
    # 统一要求 execution:retry。
    dependencies=[Depends(require_permission("execution:retry"))],
)
async def refresh_task_telemetry(
    task_id: int, db: AsyncSession = Depends(get_db)
) -> TaskTelemetryRefreshResult:
    """把批次内所有已结束执行的外部调用链无条件重新拉取并覆盖。

    用于底座延迟上报调用链、阶段 B 有限退避已收敛（ENRICHED / FAILED）之后的
    手工补救：不论此前状态一律重置为 PENDING、attempts=0 重新走完整退避序列；
    仍在执行中的用例跳过。任务未结束也允许操作，只会跳过在途执行。
    """
    task = await _get_task(db, task_id)
    if _is_plan(task):
        raise ConflictError("计划配置行没有执行记录，请在其历次执行中选择具体批次重拉调用链")
    # 与单笔重拉同口径：校验任务环境仍绑定可用底座，避免整批空转收敛 FAILED。
    env = (
        await db.get(Environment, task.environment_id) if task.environment_id else None
    )
    if env is None or env.telemetry_provider_id is None:
        raise ConflictError("任务所属环境未绑定外部调用链底座，无法重拉")
    provider = await db.scalar(
        select(TelemetryProvider).where(
            TelemetryProvider.id == int(env.telemetry_provider_id),
            TelemetryProvider.is_active.is_(True),
            TelemetryProvider.deprecated_at.is_(None),
        )
    )
    if provider is None:
        raise ConflictError("任务所属环境绑定的底座已停用或弃用，无法重拉")

    targets, skipped_inflight = await select_task_telemetry_targets(
        db, task_id=task_id, environment_id=int(env.id)
    )
    if not targets:
        detail = f"（{skipped_inflight} 条用例仍在执行中）" if skipped_inflight else ""
        raise ConflictError(f"该任务下没有可重拉的执行记录{detail}")

    cooldown = max(1, math.ceil(float(settings.telemetry_refresh_cooldown_seconds)))
    allowed = await control_store.consume_rate_limit(
        "task:telemetry_refresh",
        f"{current_project_id()}:{task_id}",
        limit=_TASK_TELEMETRY_REFRESH_LIMIT,
        window_seconds=cooldown,
    )
    if not allowed:
        raise ConflictError("重拉调用链过于频繁，请稍后再试")

    project_id = int(current_project_id() or 0)
    stage = current_project_stage_var.get()
    domain_code = current_domain_code_var.get()
    skip_note = f"，跳过 {skipped_inflight} 条执行中的用例" if skipped_inflight else ""
    if is_sync_only_track(provider, dict(getattr(env, "telemetry_binding", None) or {})):
        # AUDIT-019：仅同步轨道的底座要先写冷盘 pending_sync_fallback 标记，阶段 B
        # 才会真正再次请求底座；逐文件 I/O 交由后台协程分批完成，请求立即返回。
        spawn_task_telemetry_refresh(
            targets,
            task_id=task_id,
            project_id=project_id,
            stage=stage,
            domain_code=domain_code,
        )
        return TaskTelemetryRefreshResult(
            task_id=task_id,
            queued=len(targets),
            skipped_inflight=skipped_inflight,
            background=True,
            message=(
                f"已提交 {len(targets)} 条执行的调用链重拉，正在后台排入回填队列{skip_note}"
            ),
        )
    queued = await enqueue_task_telemetry_refresh(
        targets,
        task_id=task_id,
        sync_only=False,
        project_id=project_id,
        stage=stage,
        domain_code=domain_code,
    )
    return TaskTelemetryRefreshResult(
        task_id=task_id,
        queued=queued,
        skipped_inflight=skipped_inflight,
        background=False,
        message=(
            f"已将 {queued} 条执行重新排入调用链回填队列，"
            f"完成后将以最新调用链覆盖原有数据{skip_note}"
        ),
    )


@router.get(
    "/{task_id}/runs",
    response_model=TaskRunsPage,
    summary="周期计划历次执行",
)
async def list_task_runs(
    task_id: int,
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=10, ge=1, le=200),
    db: AsyncSession = Depends(get_db),
) -> TaskRunsPage:
    """返回计划每次触发/每一轮的批量任务，并附带全量聚合统计。"""
    task = await _get_task(db, task_id)
    conditions = [BatchTask.schedule_source_id == task_id]
    # 立即执行的多轮根任务：第 1 轮就是任务自身，需要一并纳入历次执行（排除子轮次）
    if (
        task.schedule_source_id is None
        and max(1, int(task.repeat_rounds or 1)) > 1
        and task.schedule_type == TaskScheduleType.IMMEDIATE.value
        and task.started_at is not None
    ):
        conditions = [
            or_(BatchTask.schedule_source_id == task_id, BatchTask.id == task_id)
        ]

    total = (
        await db.execute(select(func.count()).select_from(BatchTask).where(*conditions))
    ).scalar_one()
    rows = (
        (
            await db.execute(
                select(BatchTask)
                .where(*conditions)
                .order_by(BatchTask.id.desc())
                .offset((page - 1) * page_size)
                .limit(page_size)
            )
        )
        .scalars()
        .all()
    )
    # 与任务列表同口径：只查当前页轮次实际引用的环境。
    env_ids = {item.environment_id for item in rows if item.environment_id}
    env_names: dict[int, str] = {}
    if env_ids:
        env_names = {
            int(env_id): str(name)
            for env_id, name in (
                await db.execute(
                    select(Environment.id, Environment.name).where(
                        Environment.id.in_(env_ids)
                    )
                )
            ).all()
        }

    status_rows = (
        await db.execute(
            select(
                BatchTask.status,
                func.count(),
                func.coalesce(func.sum(BatchTask.pass_count), 0),
                func.coalesce(func.sum(BatchTask.finished_cases), 0),
                func.coalesce(func.sum(BatchTask.total_cases), 0),
            )
            .where(*conditions)
            .group_by(BatchTask.status)
        )
    ).all()
    summary = TaskRunSummary(total_runs=int(total))
    for status, count, pass_count, finished_cases, total_cases in status_rows:
        key = str(status).upper()
        if key == "COMPLETED":
            summary.completed += int(count)
        elif key == "FAILED":
            summary.failed += int(count)
        elif key == "ABORTED":
            summary.aborted += int(count)
        elif key == "RUNNING":
            summary.running += int(count)
        elif key == "PENDING":
            summary.pending += int(count)
        summary.pass_count += int(pass_count)
        summary.finished_cases += int(finished_cases)
        summary.total_cases += int(total_cases)
    if summary.finished_cases:
        summary.pass_rate = round(
            summary.pass_count / summary.finished_cases * 100, 2
        )

    status_counts = await _case_status_counts(db, list(rows))
    retrying_map = await scheduler.retrying_case_ids_map_db(
        db, [int(item.id) for item in rows]
    )
    return TaskRunsPage(
        items=[
            task_to_out(
                item,
                env_name=env_names.get(item.environment_id or 0),
                unfinished_cases=status_counts.get(
                    item.id, CaseStatusCounts(0, 0, 0)
                ).unfinished,
                retry_failed_targets=status_counts.get(
                    item.id, CaseStatusCounts(0, 0, 0)
                ).retry_failed,
                retry_case_targets=status_counts.get(
                    item.id, CaseStatusCounts(0, 0, 0)
                ).retry_case,
                retrying_cases=retrying_map.get(int(item.id), []),
            )
            for item in rows
        ],
        total=int(total),
        page=page,
        page_size=page_size,
        summary=summary,
    )


@router.get("/{task_id}/metrics", response_model=TaskMetrics, summary="任务实时指标")
async def task_metrics(task_id: int, db: AsyncSession = Depends(get_db)) -> TaskMetrics:
    task = await _get_task(db, task_id)
    # 纯读端点：调度器在任务生命周期各阶段（启动 / 每用例完成 / 轮次结束 /
    # 完成 / 中止）已把指标写入任务行；GET 只做现场聚合，不再写回，
    # 避免轮询端点每次触发「全量聚合 + commit」的写放大。
    return await compute_task_metrics(db, task)


def _task_execution_default_order(task: BatchTask) -> list[Any]:
    """任务执行明细的默认排序（用户未显式选择得分 / 时延排序时生效）。

    - 任务进行中：执行中优先（RUNNING → 队列中 → 终态），组内 id 倒序。
      执行记录在入队时按用例顺序预创建为 QUEUED，Worker 领取后只把同一条记录
      改成 RUNNING，所以执行中的记录 id 往往更小；若仍按 id 倒序分页，重新进入
      详情页时第一页全是排队行，执行中的那条会被挤到后面的页。
    - 任务已结束：保持 id 倒序。终态（PASS / FAIL / ERROR / ABORTED …）不参与
      分组，与历史展示完全一致。
    - 筛选条件（状态 / 关键词 / 得分 / 人工标记）始终在 WHERE 中先应用，排序只
      作用于筛选后的结果集，不会挤掉用户筛选出的行。
    """
    if str(task.status) in {TaskStatus.PENDING.value, TaskStatus.RUNNING.value}:
        return [
            case(
                (ExecutionRecord.status == ExecutionStatus.RUNNING.value, 0),
                (
                    ExecutionRecord.status.in_(
                        [
                            ExecutionStatus.QUEUED.value,
                            ExecutionStatus.PENDING.value,
                        ]
                    ),
                    1,
                ),
                else_=2,
            ),
            ExecutionRecord.id.desc(),
        ]
    return [ExecutionRecord.id.desc()]


@router.get(
    "/{task_id}/executions",
    response_model=Page[CaseExecutionItem],
    summary="任务执行明细",
)
async def task_executions(
    task_id: int,
    status: str | None = None,
    keyword: str | None = None,
    owner: str | None = None,
    mark_status: str | None = Query(
        default=None,
        pattern="^(MARKED|UNMARKED)$",
        description="人工标记状态：MARKED 已标记 / UNMARKED 未标记",
    ),
    min_score: float | None = Query(default=None, ge=0, le=100, description="最低得分"),
    max_score: float | None = Query(default=None, ge=0, le=100, description="最高得分"),
    sort: str | None = Query(
        default=None,
        pattern="^(score_desc|score_asc|latency_desc|latency_asc)$",
        description=(
            "排序：score_desc 得分从高到低 / score_asc 得分从低到高 / "
            "latency_desc 时延从高到低 / latency_asc 时延从低到高"
        ),
    ),
    latest_per_case: bool = Query(
        default=False, description="是否按用例只返回最新一次尝试（批量任务详情用）"
    ),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=50, ge=1, le=200),
    db: AsyncSession = Depends(get_db),
) -> Page[CaseExecutionItem]:
    task = await _get_task(db, task_id)
    if min_score is not None and max_score is not None and min_score > max_score:
        raise ValidationError("最低得分不能大于最高得分")
    attempt_counts: dict[int, int] = {}

    if latest_per_case:
        latest_ids = (
            select(func.max(ExecutionRecord.id).label("max_id"))
            .where(ExecutionRecord.task_id == task_id)
            .group_by(ExecutionRecord.case_id)
            .subquery()
        )
        conditions = [ExecutionRecord.id.in_(select(latest_ids.c.max_id))]
    else:
        conditions = [ExecutionRecord.task_id == task_id]
    if status:
        conditions.append(ExecutionRecord.status == status)
    # 用例筛选与用例库搜索保持同一口径：关键词覆盖编号 / 名称 / 描述 / 负责人 / 标签。
    case_filters: list[Any] = []
    keyword_clauses = [
        clause
        for clause in (
            keyword_condition(
                (TestCase.name, TestCase.code, TestCase.description, TestCase.owner),
                keyword,
            ),
            json_array_keyword_condition(TestCase.tags, keyword),
        )
        if clause is not None
    ]
    if keyword_clauses:
        case_filters.append(or_(*keyword_clauses))
    owner_filter = keyword_condition((TestCase.owner,), owner)
    if owner_filter is not None:
        case_filters.append(owner_filter)
    if case_filters:
        conditions.append(
            ExecutionRecord.case_id.in_(select(TestCase.id).where(*case_filters))
        )
    if min_score is not None:
        conditions.append(ExecutionRecord.total_score >= min_score)
    if max_score is not None:
        conditions.append(ExecutionRecord.total_score <= max_score)
    if mark_status:
        marked_condition = or_(
            ExecutionRecord.manual_issue_type.is_not(None),
            ExecutionRecord.manual_root_cause.is_not(None),
            ExecutionRecord.marked_at.is_not(None),
        )
        conditions.append(
            marked_condition if mark_status == "MARKED" else not_(marked_condition)
        )

    if sort == "score_desc":
        order_by = [ExecutionRecord.total_score.desc().nulls_last(), ExecutionRecord.id.desc()]
    elif sort == "score_asc":
        order_by = [ExecutionRecord.total_score.asc().nulls_last(), ExecutionRecord.id.desc()]
    elif sort == "latency_desc":
        order_by = [ExecutionRecord.latency_ms.desc().nulls_last(), ExecutionRecord.id.desc()]
    elif sort == "latency_asc":
        order_by = [ExecutionRecord.latency_ms.asc().nulls_last(), ExecutionRecord.id.desc()]
    else:
        # 默认排序按任务阶段切换：进行中「执行中优先」，已结束保持 id 倒序。
        order_by = _task_execution_default_order(task)

    total = (
        await db.execute(select(func.count()).select_from(ExecutionRecord).where(*conditions))
    ).scalar_one()
    # 列表序列化只用标量列（见 EXECUTION_ITEM_COLUMNS），按列裁剪避免整行
    # 加载 case_snapshot / judge_result 等大 JSON 列。
    rows = (
        await db.execute(
            select(*EXECUTION_ITEM_COLUMNS)
            .where(*conditions)
            .order_by(*order_by)
            .offset((page - 1) * page_size)
            .limit(page_size)
        )
    ).all()

    if latest_per_case and rows:
        count_rows = (
            await db.execute(
                select(ExecutionRecord.case_id, func.count())
                .where(
                    ExecutionRecord.task_id == task_id,
                    ExecutionRecord.case_id.in_({record.case_id for record in rows}),
                )
                .group_by(ExecutionRecord.case_id)
            )
        ).all()
        attempt_counts = {int(case_id): int(count) for case_id, count in count_rows}

    # 只取展示 / 筛选所需的标量列，避免整行加载 TestCase 的大 JSON 列。
    case_map = {
        int(row.id): {
            "code": row.code,
            "name": row.name,
            "description": row.description,
            "tags": row.tags,
            "owner": row.owner,
        }
        for row in (
            await db.execute(
                select(
                    TestCase.id,
                    TestCase.code,
                    TestCase.name,
                    TestCase.description,
                    TestCase.tags,
                    TestCase.owner,
                ).where(TestCase.id.in_({record.case_id for record in rows}))
            )
        ).all()
    }
    items = []
    for record in rows:
        case_info = case_map.get(record.case_id, {})
        items.append(
            CaseExecutionItem(
                id=record.id,
                task_id=record.task_id,
                case_id=record.case_id,
                case_code=case_info.get("code"),
                case_name=case_info.get("name"),
                case_description=case_info.get("description"),
                case_tags=list(case_info.get("tags") or []),
                owner=case_info.get("owner"),
                source=record.source,
                status=record.status,
                attempt_no=record.attempt_no,
                attempt_count=attempt_counts.get(record.case_id, 1),
                error_kind=record.error_kind,
                pass_flag=record.pass_flag,
                total_score=record.total_score,
                case_version=record.case_version,
                turns_used=record.turns_used,
                latency_ms=record.latency_ms,
                ttft_ms=record.ttft_ms,
                started_at=record.started_at,
                finished_at=record.finished_at,
                manual_issue_type=record.manual_issue_type,
                manual_root_cause=record.manual_root_cause,
                marked_at=record.marked_at,
                first_error_turn=record.first_error_turn,
                trajectory_flags=record.trajectory_flags,
            )
        )
    return Page[CaseExecutionItem](
        items=items, total=int(total), page=page, page_size=page_size
    )


@router.get(
    "/{task_id}/multi-turn-analytics",
    summary="任务多轮质量、稳定性（pass@k/pass^k）与防偏科平衡分析",
)
async def get_task_multi_turn_analytics(
    task_id: int,
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """返回当前批次（及所属连续轮次链）的多轮质量与冷盘风险标聚合视图。"""
    from agent_eval.services.multi_turn_analytics import compute_task_multi_turn_analytics

    task = await _get_task(db, task_id)
    # 收集所属连续轮次链（若 repeat_rounds > 1），用于计算 pass@k / pass^k
    chain_task_ids: list[int] = [int(task.id)]
    root_id = int(task.schedule_source_id or task.id)
    if int(task.repeat_rounds or 1) > 1 or task.schedule_source_id is not None:
        sibling_rows = (
            await db.execute(
                select(BatchTask.id).where(
                    BatchTask.task_role == "RUN",
                    or_(
                        BatchTask.id == root_id,
                        BatchTask.schedule_source_id == root_id,
                    ),
                )
            )
        ).scalars().all()
        if sibling_rows:
            chain_task_ids = sorted({int(tid) for tid in sibling_rows} | {int(task.id)})

    # 当前任务每用例最新一次尝试
    exec_rows = (
        await db.execute(
            select(
                ExecutionRecord.id,
                ExecutionRecord.task_id,
                ExecutionRecord.case_id,
                ExecutionRecord.attempt_no,
                ExecutionRecord.status,
                ExecutionRecord.pass_flag,
                ExecutionRecord.first_error_turn,
                ExecutionRecord.trajectory_flags,
                ExecutionRecord.judge_result,
            ).where(ExecutionRecord.task_id.in_(chain_task_ids))
        )
    ).all()

    case_ids = {int(cid) for cid in (task.case_ids or [])} | {int(r.case_id) for r in exec_rows}
    case_map: dict[int, dict[str, Any]] = {}
    if case_ids:
        c_rows = (
            await db.execute(
                select(
                    TestCase.id,
                    TestCase.code,
                    TestCase.name,
                    TestCase.case_type,
                    TestCase.mt_domain,
                    TestCase.suite_track,
                    TestCase.pair_group_id,
                    TestCase.pair_polarity,
                ).where(TestCase.id.in_(case_ids))
            )
        ).all()
        case_map = {
            int(row.id): {
                "code": row.code,
                "name": row.name,
                "case_type": row.case_type,
                "mt_domain": row.mt_domain,
                "suite_track": row.suite_track,
                "pair_group_id": row.pair_group_id,
                "pair_polarity": row.pair_polarity,
            }
            for row in c_rows
        }

    all_dicts = [
        {
            "id": int(r.id),
            "task_id": int(r.task_id or 0),
            "case_id": int(r.case_id),
            "attempt_no": int(r.attempt_no or 1),
            "status": r.status,
            "pass_flag": r.pass_flag,
            "first_error_turn": r.first_error_turn,
            "trajectory_flags": r.trajectory_flags,
            "judge_result": r.judge_result,
        }
        for r in exec_rows
    ]
    current_latest: dict[int, dict[str, Any]] = {}
    for item in all_dicts:
        if item["task_id"] != int(task.id):
            continue
        cid = item["case_id"]
        prev = current_latest.get(cid)
        if prev is None or item["attempt_no"] >= prev["attempt_no"]:
            current_latest[cid] = item

    return compute_task_multi_turn_analytics(
        cases=case_map,
        current_executions=list(current_latest.values()),
        chain_executions=all_dicts,
        rounds_count=len(chain_task_ids),
    )


@router.get(
    "/{task_id}/analysis-progress",
    response_model=TaskAnalysisProgress,
    summary="批次失败用例分析进度",
)
async def task_analysis_progress(
    task_id: int, db: AsyncSession = Depends(get_db)
) -> TaskAnalysisProgress:
    """按用例责任人汇总本批次失败用例的分析完成情况与问题归属分布。

    同一用例取最新一次执行：失败后重试通过的不再计入待分析；
    已分析沿用执行人工标记口径。
    """
    await _get_task(db, task_id)
    progress = await compute_analysis_progress(db, task_id=task_id)
    return TaskAnalysisProgress(task_id=task_id, **progress.to_dict())


# ---------------------------------------------------------------- 结果导出
def _snapshot_value(snapshot: dict[str, Any], key: str, fallback: Any = None) -> Any:
    value = snapshot.get(key) if isinstance(snapshot, dict) else None
    return fallback if value is None else value


def _join_notes(value: Any) -> str | None:
    if isinstance(value, list):
        items = [str(item).strip() for item in value if item not in (None, "")]
        return "；".join(items) or None
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _judge_notes(record: ExecutionRecord) -> str | None:
    """优先取聚合裁决里的备注，缺失时回退到各裁判归因说明。"""
    result = record.judge_result
    if isinstance(result, dict):
        notes: list[str] = []
        for key in ("notes", "policy_notes"):
            text = _join_notes(result.get(key))
            if text:
                notes.extend(item for item in text.split("；") if item)
        if notes:
            # 去重并保持原有顺序，避免 notes 与 policy_notes 重复。
            return "；".join(dict.fromkeys(notes))
    reasons = [
        judge.reason.strip()
        for judge in record.judges
        if judge.reason and judge.reason.strip()
    ]
    return "；".join(reasons) or None


def _turn_payload(turn: Any) -> dict[str, Any]:
    return {
        "turn": turn.turn_index,
        "input_source": turn.input_source,
        "query": turn.query,
        "simulator_thought": turn.simulator_thought,
        "simulator_status": turn.simulator_status,
        "hidden_context_released": turn.hidden_context_released,
        "rendered_prompt": turn.rendered_prompt,
        "request_payload": turn.request_payload,
        "response_raw": turn.response_raw,
        "final_answer": turn.final_answer,
        "session_id": turn.session_id,
        "intent": turn.intent,
        "generated_sql": turn.generated_sql,
        "api_params": turn.api_params,
        "raw_db_data": turn.raw_db_data,
        "tool_calls": turn.tool_calls,
        "evidence": turn.evidence,
        "ttft_ms": turn.ttft_ms,
        "latency_ms": turn.latency_ms,
        "rule_check": turn.rule_check,
        "simulator_prompt_tokens": turn.simulator_prompt_tokens,
        "simulator_completion_tokens": turn.simulator_completion_tokens,
        "judge_score": getattr(turn, "judge_score", None),
        "judge_pass": getattr(turn, "judge_pass", None),
        "dimension_scores": getattr(turn, "dimension_scores", None),
        "error_tags": getattr(turn, "error_tags", None),
        "judge_reason": getattr(turn, "judge_reason", None),
        "created_at": format_datetime(turn.created_at),
        # ARCH-006：外部底座多轨调用链仅存冷盘，hydrate 后与单笔执行详情对齐导出。
        "telemetry_tracks": getattr(turn, "telemetry_tracks", None),
    }


def _judge_payload(judge: Any) -> dict[str, Any]:
    return {
        "model_config_id": judge.model_config_id,
        "model_name": judge.model_name,
        "pass_flag": judge.pass_flag,
        "total_score": judge.total_score,
        "dimension_scores": judge.dimension_scores,
        "error_tags": judge.error_tags,
        "reason": judge.reason,
        "judge_prompt": judge.judge_prompt,
        "raw_response": judge.raw_response,
        "prompt_tokens": judge.prompt_tokens,
        "completion_tokens": judge.completion_tokens,
        "turn_index": getattr(judge, "turn_index", None),
        "created_at": format_datetime(judge.created_at),
    }


# 多轮 Excel 报表需要多工作表聚合，暂不做 write-only 流式；超过该行数直接引导 JSONL。
ROUNDS_XLSX_MAX_ROWS = 50_000

_HEAVY_RESULT_KEYS = (
    "rule_result",
    "judge_result",
    "answer_grading",
    "fact_results",
    "diagnostics",
    "judges",
    "turns",
    "case_snapshot",
    "self_check_prompt",
    "self_check_request",
    "self_check_response",
    # 冷盘根键 telemetry 同样属于重字段，多轮聚合阶段无需保留。
    "telemetry",
)

_VERDICT_STATUSES = {
    "PASS",
    "FAIL",
    "ERROR",
    "ABORTED",
    "MAX_TURNS_EXCEEDED",
    "REPETITION_ABORT",
    "RUNNING",
    "PENDING",
}
_VERDICT_ALIASES = {
    "lucky_pass": "lucky_pass",
    "lucky-pass": "lucky_pass",
    "lucky": "lucky_pass",
}


def parse_verdict_filter(value: str | None):
    """解析 ``verdict=FAIL,ERROR,lucky_pass`` 并下推到 PG 窄表。"""
    if value is None or not str(value).strip():
        return None
    conditions = []
    unknown: list[str] = []
    for token in str(value).split(","):
        key = token.strip()
        if not key:
            continue
        lowered = key.lower()
        if lowered in _VERDICT_ALIASES:
            conditions.append(ExecutionRecord.lucky_pass.is_(True))
            continue
        status = key.upper()
        if status not in _VERDICT_STATUSES:
            unknown.append(key)
            continue
        conditions.append(ExecutionRecord.status == status)
    if unknown:
        raise ValidationError(f"未知执行结论过滤值: {', '.join(sorted(unknown))}")
    if not conditions:
        return None
    return conditions[0] if len(conditions) == 1 else or_(*conditions)


async def _load_task_records(
    db: AsyncSession,
    task: BatchTask,
    *,
    latest_per_case: bool,
    after_id: int = 0,
    limit: int | None = None,
    verdict_condition: Any = None,
) -> list[ExecutionRecord]:
    if latest_per_case:
        latest_ids = (
            select(func.max(ExecutionRecord.id).label("max_id"))
            .where(ExecutionRecord.task_id == task.id)
            .group_by(ExecutionRecord.case_id)
            .subquery()
        )
        condition = ExecutionRecord.id.in_(select(latest_ids.c.max_id))
    else:
        condition = ExecutionRecord.task_id == task.id
    if after_id:
        condition = condition & (ExecutionRecord.id > after_id)
    if verdict_condition is not None:
        condition = condition & verdict_condition
    query = (
        select(ExecutionRecord)
        .where(condition)
        .order_by(ExecutionRecord.id.asc())
    )
    if limit:
        query = query.limit(limit)
    return list((await db.execute(query)).scalars().all())


class _ResultContext(NamedTuple):
    """一批执行记录共用的只读 lookup（用例 / 尝试次数 / 环境名 / 模板名）。"""

    case_map: dict[int, Any]
    attempt_counts: dict[int, int]
    env_names: dict[int, str]
    template_names: dict[str, str]


async def _build_result_context(
    db: AsyncSession, task: BatchTask, records: list[ExecutionRecord]
) -> _ResultContext:
    """为一批执行记录预先加载行渲染所需的轻量 lookup（与冷盘 Trace 无关）。"""
    case_ids = {record.case_id for record in records}
    case_map = {
        case.id: case
        for case in (
            await db.execute(select(TestCase).where(TestCase.id.in_(case_ids)))
        )
        .scalars()
        .all()
    }
    count_rows = (
        await db.execute(
            select(ExecutionRecord.case_id, func.count())
            .where(
                ExecutionRecord.task_id == task.id,
                ExecutionRecord.case_id.in_(case_ids),
            )
            .group_by(ExecutionRecord.case_id)
        )
    ).all()
    attempt_counts = {int(case_id): int(count) for case_id, count in count_rows}

    env_ids = {record.environment_id for record in records if record.environment_id}
    if task.environment_id:
        env_ids.add(task.environment_id)
    env_names: dict[int, str] = {}
    if env_ids:
        env_names = {
            env_id: name
            for env_id, name in (
                await db.execute(
                    select(Environment.id, Environment.name).where(
                        Environment.id.in_(env_ids)
                    )
                )
            ).all()
        }

    template_codes = {
        str(record.self_check["template_code"])
        for record in records
        if isinstance(record.self_check, dict)
        and record.self_check.get("template_code")
    }
    template_names: dict[str, str] = {}
    if template_codes:
        resolved_templates = await resolve_l2_map_by_codes(
            db,
            PromptTemplate,
            PromptTemplate.code,
            template_codes,
            project_id=current_project_id(),
            domain_id=current_domain_id(),
            active_only=False,
        )
        template_names = {
            str(code): str(template.name)
            for code, template in resolved_templates.items()
        }
    return _ResultContext(case_map, attempt_counts, env_names, template_names)


def _build_result_rows(
    task: BatchTask,
    records: list[ExecutionRecord],
    context: _ResultContext,
    *,
    compact: bool = False,
) -> list[dict[str, Any]]:
    """把已完成冷盘 hydrate 的执行记录整理成 Excel / JSONL 行数据（纯内存渲染）。

    ``records`` 应为一个 hydrate 子批：调用方逐子批调用并在产出后释放，
    避免整批重型字段同时驻留内存。
    """
    case_map = context.case_map
    attempt_counts = context.attempt_counts
    env_names = context.env_names
    template_names = context.template_names
    rows: list[dict[str, Any]] = []
    for record in records:
        snapshot = record.case_snapshot or {}
        case = case_map.get(record.case_id)
        tags = _snapshot_value(snapshot, "tags", case.tags if case else None)
        final_answer = next(
            (
                turn.final_answer
                for turn in reversed(record.turns)
                if turn.final_answer not in (None, "")
            ),
            None,
        )
        env_id = record.environment_id or task.environment_id
        self_check = record.self_check if isinstance(record.self_check, dict) else None
        sc = self_check or {}
        self_check_conclusion = (
            sc.get("conclusion") or sc.get("skip_reason") or sc.get("error")
        )
        template_code = sc.get("template_code")
        template_version = sc.get("template_version")
        template_name = (
            sc.get("template_name")
            or template_names.get(str(template_code))
            or ("用例自定义覆写" if template_code == "PROMPT_OVERRIDE" else template_code)
        )
        self_check_template = None
        if template_name:
            self_check_template = (
                f"{template_name}@v{template_version}"
                if template_version
                else str(template_name)
            )
        self_check_notes = (
            "；".join(str(note) for note in (sc.get("notes") or []) if str(note).strip())
            or None
        )
        rows.append(
            {
                "execution_id": record.id,
                "trace_uid": record.trace_uid,
                "trace_expired": bool(getattr(record, "trace_expired", False)),
                "case_id": record.case_id,
                "case_version": record.case_version,
                "case_code": _snapshot_value(snapshot, "code", case.code if case else None),
                "case_name": _snapshot_value(snapshot, "name", case.name if case else None),
                "case_type": case_type_label(
                    _snapshot_value(snapshot, "case_type", case.case_type if case else None)
                ),
                "priority": _snapshot_value(
                    snapshot, "priority", case.priority if case else None
                ),
                "case_status": case_status_label(
                    _snapshot_value(snapshot, "status", case.status if case else None)
                ),
                "tags": ",".join(tags) if isinstance(tags, list) else tags,
                "owner": _snapshot_value(snapshot, "owner", case.owner if case else None),
                "dataset_version": _snapshot_value(
                    snapshot, "dataset_version", case.dataset_version if case else None
                ),
                "snapshot_id": _snapshot_value(
                    snapshot, "snapshot_id", case.snapshot_id if case else None
                ),
                "as_of": _snapshot_value(snapshot, "as_of", record.as_of),
                "grading_mode": grading_mode_label(
                    record.grading_mode or _snapshot_value(snapshot, "grading_mode")
                ),
                "input_type": input_type_label(_snapshot_value(snapshot, "input_type")),
                "risk_level": risk_level_label(_snapshot_value(snapshot, "risk_level")),
                "review_status": review_status_label(
                    _snapshot_value(snapshot, "review_status")
                ),
                "expected_answer": _snapshot_value(
                    snapshot, "expected_answer", case.expected_answer if case else None
                ),
                "description": _snapshot_value(
                    snapshot, "description", case.description if case else None
                ),
                "query": _snapshot_value(snapshot, "query", case.query if case else None),
                "user_goal": _snapshot_value(
                    snapshot, "user_goal", case.user_goal if case else None
                ),
                "source": source_label(record.source),
                "status": status_label(record.status),
                "status_code": record.status,
                "pass_flag": bool_text(record.pass_flag),
                "total_score": record.total_score,
                "termination_status": status_label(record.termination_status),
                "attempt_no": record.attempt_no,
                "attempt_count": attempt_counts.get(record.case_id, 1),
                "error_kind": error_kind_label(record.error_kind),
                "root_cause": root_cause_label(record.root_cause),
                "manual_issue_type": manual_issue_type_label(record.manual_issue_type),
                "manual_root_cause": record.manual_root_cause,
                "manual_note": record.manual_note,
                "marked_by": record.marked_by,
                "marked_at": format_datetime(record.marked_at),
                "lucky_pass": bool_text(record.lucky_pass),
                "turns_used": record.turns_used,
                "max_turns": record.max_turns,
                "latency_ms": record.latency_ms,
                "ttft_ms": record.ttft_ms,
                "simulator_tokens": record.simulator_tokens,
                "judge_tokens": record.judge_tokens,
                "total_tokens": int(record.simulator_tokens or 0)
                + int(record.judge_tokens or 0),
                "simulator_template_version": record.simulator_template_version,
                "judge_template_version": record.judge_template_version,
                "grader_version": record.grader_version,
                "environment_id": env_id,
                "environment_name": env_names.get(env_id or 0),
                "started_at": format_datetime(record.started_at),
                "finished_at": format_datetime(record.finished_at),
                "error_message": record.error_message,
                "judge_notes": _judge_notes(record),
                "final_answer": final_answer,
                "self_check_status": self_check_status_label(
                    str(sc.get("status")) if sc.get("status") else None
                ),
                # 内部统计用原始状态码（不单独导出为列）
                "self_check_status_code": (
                    str(sc.get("status")) if sc.get("status") else None
                ),
                "self_check_trigger": sc.get("trigger"),
                "self_check_skip_reason": sc.get("skip_reason"),
                "self_check_conclusion": self_check_conclusion,
                "self_check_session_id": sc.get("session_id"),
                "self_check_template": self_check_template,
                "self_check_latency_ms": sc.get("latency_ms"),
                "self_check_performed_at": sc.get("performed_at"),
                "self_check_error": sc.get("error"),
                "self_check_notes": self_check_notes,
                "self_check_prompt": sc.get("prompt"),
                "self_check_request": sc.get("request_payload"),
                "self_check_response": sc.get("response_raw"),
                "rule_result": record.rule_result,
                "judge_result": record.judge_result,
                "answer_grading": record.answer_grading,
                "fact_results": record.fact_results,
                "diagnostics": record.diagnostics,
                "judges": [_judge_payload(judge) for judge in record.judges],
                "turns": [_turn_payload(turn) for turn in record.turns],
                "case_snapshot": snapshot,
                # ARCH-006：冷盘根键 telemetry（错误摘要 / 轨道元数据）hydrate 后原样导出，
                # 与单笔执行详情 / 用例历史导出保持字段一致。
                "telemetry": getattr(record, "telemetry", None),
            }
        )
    # 追加人读派生字段（裁判结论 / 事实命中 / 诊断摘要 / 建议排查方向等），
    # Excel 问题清单与多轮报表共用；JSONL 一并保留。
    rows = enrich_result_rows(rows, borderline_score=settings.report_borderline_score)
    if compact:
        # 多轮聚合只依赖派生字段与少量标量；丢弃轮次 / 裁判 / 快照等大 JSON，
        # 避免跨轮报表把所有原文一次留在内存。裁判模型名需在裁剪前提取为标量。
        for row in rows:
            judges = row.get("judges")
            if isinstance(judges, list) and judges:
                first = judges[0]
                if isinstance(first, dict) and first.get("model_name"):
                    row["judge_model"] = str(first["model_name"])
            for key in _HEAVY_RESULT_KEYS:
                row.pop(key, None)
    return rows


async def _iter_result_row_chunks(
    db: AsyncSession | None,
    task: BatchTask,
    records: list[ExecutionRecord],
    context: _ResultContext,
    *,
    compact: bool,
) -> AsyncIterator[list[dict[str, Any]]]:
    """按冷盘解压体积把一批记录切成 hydrate 子批，逐子批回填 → 建行 → 产出。

    固定条数分批在单条 Trace 十几 MB 时会把数 GB 解压结果同时留在内存；
    这里由 ``plan_hydrate_chunks`` 按 ``export_hydrate_budget_bytes`` 切子批，
    每个子批在产出前即离开待处理队列，调用方消费后内存即可回收。
    ``db is None`` 时每个子批使用短生命周期 Session（仅版本快照回查需要），
    不在流式下载期间长期占用连接。
    """
    pending = deque(records)
    # 解除对整批列表的本地引用：回填值挂在 ORM 对象上，列表活着已产出子批就无法回收。
    records = None  # type: ignore[assignment]
    for size in await plan_hydrate_chunks(pending):
        chunk = [pending.popleft() for _ in range(size)]
        # 多用户并发下载：解压回填 + 建行这段峰值受进程级闸门限制；yield 放在闸门外，
        # 慢客户端的反压不会占住名额。名额覆盖到 release 为止，与内存实际驻留区间一致。
        async with hydrate_slot():
            if db is None:
                async with SessionLocal() as chunk_db:
                    await hydrate_execution_records(chunk_db, chunk)
            else:
                await hydrate_execution_records(db, chunk)
            rows = _build_result_rows(task, chunk, context, compact=compact)
            # 行数据只引用字段值，不再引用 ORM 对象：立即释放子批 ORM 上的重型回填。
            release_hydrated_records(db, chunk)
        chunk = None
        yield rows
        rows = None


async def _collect_task_results(
    db: AsyncSession,
    task: BatchTask,
    *,
    latest_per_case: bool,
    after_id: int = 0,
    limit: int | None = None,
    compact: bool = False,
    verdict: str | None = None,
) -> list[dict[str, Any]]:
    """收集一批执行结果并整理成 Excel / JSONL 行数据（整批行同时驻留内存）。

    供小数据量 / 单元测试使用；大任务流式导出请走 ``iter_task_result_rows``。
    ``verdict`` 先在 PG 窄表过滤目标执行，再回捞 .json.zst 冷数据。
    """
    records = await _load_task_records(
        db,
        task,
        latest_per_case=latest_per_case,
        after_id=after_id,
        limit=limit,
        verdict_condition=parse_verdict_filter(verdict),
    )
    if not records:
        return []
    context = await _build_result_context(db, task, records)
    chunks = _iter_result_row_chunks(db, task, records, context, compact=compact)
    records = []
    rows: list[dict[str, Any]] = []
    async for chunk_rows in chunks:
        rows.extend(chunk_rows)
        chunk_rows = None
    return rows


async def iter_task_result_rows(
    db: AsyncSession | None,
    task: BatchTask,
    *,
    latest_per_case: bool,
    batch_size: int = 100,
    compact: bool = False,
    verdict: str | None = None,
):
    """按 id 游标分批产出任务结果行，供 JSONL / Excel 流式导出使用。

    两级分批：外层按 ``batch_size`` 条游标分页（控制 PG 侧 ORM 对象数量），
    内层按冷盘解压体积切 hydrate 子批（控制同时解压驻留的 Trace 字节），
    因此单条 Trace 十几 MB 的任务导出，内存峰值也不会随条数线性增长。

    ``db is None`` 时每批 / 每子批使用独立的短生命周期 ``SessionLocal``，避免
    HTTP 流式下载期间长时间占用请求级数据库连接与事务。
    """
    after_id = 0
    while True:
        if db is None:
            async with SessionLocal() as batch_db:
                records = await _load_task_records(
                    batch_db,
                    task,
                    latest_per_case=latest_per_case,
                    after_id=after_id,
                    limit=batch_size,
                    verdict_condition=parse_verdict_filter(verdict),
                )
                if not records:
                    return
                context = await _build_result_context(batch_db, task, records)
                # 剥离 ORM 会话：后续子批 hydrate / 建行不再依赖该连接。
                batch_db.expunge_all()
        else:
            records = await _load_task_records(
                db,
                task,
                latest_per_case=latest_per_case,
                after_id=after_id,
                limit=batch_size,
                verdict_condition=parse_verdict_filter(verdict),
            )
            if not records:
                return
            context = await _build_result_context(db, task, records)
        after_id = int(records[-1].id)
        is_last_batch = len(records) < batch_size
        chunks = _iter_result_row_chunks(db, task, records, context, compact=compact)
        # 整批 ORM 对象只允许待处理队列持有，子批产出后才能逐个回收。
        records = None  # type: ignore[assignment]
        async for rows in chunks:
            # 逐个释放已产出行引用：消费方处理完一行后，子批列表不再持有重型 dict。
            for index in range(len(rows)):
                row = rows[index]
                rows[index] = None  # type: ignore[call-overload]
                yield row
                row = None
            rows = None
        # 释放本批 ORM 对象（含已回填的重型字段）后再拉取下一批。
        if is_last_batch:
            return


def _safe_filename_part(value: str | None) -> str:
    text = (value or "task").strip()
    safe = re.sub(r"[^0-9A-Za-z_.-]+", "_", text).strip("._")
    return safe or "task"


async def _case_history_rates(
    db: AsyncSession, case_ids: set[int], *, limit: int
) -> dict[int, str]:
    """「近 N 次通过率(全库)」：该用例在所有任务中的最近 N 次执行通过率。"""
    if not case_ids:
        return {}
    # row_number 窗口下推「每用例近 N 次」：此前把全库历史拉进 Python 再截断，
    # execution_record 是增长最快的表，导出大任务时会线性放大。
    # 结果只按通过次数/条数聚合，与行序无关，行为与原实现一致。
    ranked = (
        select(
            ExecutionRecord.case_id.label("case_id"),
            ExecutionRecord.pass_flag.label("pass_flag"),
            func.row_number()
            .over(
                partition_by=ExecutionRecord.case_id,
                order_by=ExecutionRecord.id.desc(),
            )
            .label("rn"),
        )
        .where(
            ExecutionRecord.case_id.in_(case_ids),
            ExecutionRecord.source != ExecutionSource.SANDBOX,
            ExecutionRecord.pass_flag.is_not(None),
        )
        .subquery()
    )
    rows = (
        await db.execute(
            select(ranked.c.case_id, ranked.c.pass_flag).where(ranked.c.rn <= limit)
        )
    ).all()
    counts: dict[int, list[bool]] = {}
    for case_id, pass_flag in rows:
        counts.setdefault(int(case_id), []).append(bool(pass_flag))
    return {
        case_id: f"{sum(history) / len(history) * 100:.0f}%（{sum(history)}/{len(history)}）"
        for case_id, history in counts.items()
    }


def _is_multi_round_root(task: BatchTask) -> bool:
    """立即执行的连续多轮任务：根本身就是第 1 轮。"""
    return (
        task.schedule_type == TaskScheduleType.IMMEDIATE.value
        and max(1, int(task.repeat_rounds or 1)) > 1
        and task.started_at is not None
    )


def _round_conditions(root: BatchTask) -> list:
    """计划根下的全部轮次批次条件（含立即多轮根本身）。"""
    if _is_multi_round_root(root):
        return [or_(BatchTask.schedule_source_id == root.id, BatchTask.id == root.id)]
    return [BatchTask.schedule_source_id == root.id]


@router.get(
    "/{task_id}/failure-summary",
    summary="批次失败聚合摘要（面向分析 Agent 的轻量入口）",
)
async def task_failure_summary(
    task_id: int,
    latest_per_case: bool = Query(
        default=True, description="是否按用例只统计最新一次尝试"
    ),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """只返回聚合计数，不加载轮次 / 原始报文，供 MCP 两段式分析先查摘要。"""
    task = await _get_task(db, task_id)
    if latest_per_case:
        latest_ids = (
            select(func.max(ExecutionRecord.id).label("max_id"))
            .where(ExecutionRecord.task_id == task.id)
            .group_by(ExecutionRecord.case_id)
            .subquery()
        )
        base_condition = ExecutionRecord.id.in_(select(latest_ids.c.max_id))
    else:
        base_condition = ExecutionRecord.task_id == task.id
    # AUDIT-022：通过率分母统一为「已判定」状态（不含 ABORTED）——人工终止不是被测 Agent
    # 失败，与 TaskMetrics / /executions/pass-rate / 多轮报表口径一致；legacy ABORTED 行
    # 即便仍带 pass_flag=False 也不计入。
    finished_condition = and_(
        base_condition, ExecutionRecord.status.in_(sorted(EXECUTION_FINISHED_STATUSES))
    )

    total_row = (
        await db.execute(
            select(
                func.count(ExecutionRecord.id).label("total"),
            ).where(base_condition)
        )
    ).one()
    measured_row = (
        await db.execute(
            select(
                func.count(ExecutionRecord.id).label("measured"),
                func.sum(
                    case((ExecutionRecord.pass_flag.is_(True), 1), else_=0)
                ).label("passed"),
                func.sum(
                    case((ExecutionRecord.pass_flag.is_(False), 1), else_=0)
                ).label("failed"),
                func.sum(
                    case((ExecutionRecord.lucky_pass.is_(True), 1), else_=0)
                ).label("lucky_pass"),
            ).where(finished_condition)
        )
    ).one()

    async def _group_counts(column: Any) -> dict[str, int]:
        rows = (
            await db.execute(
                select(column, func.count(ExecutionRecord.id))
                .where(finished_condition, ExecutionRecord.pass_flag.is_(False))
                .group_by(column)
                .order_by(func.count(ExecutionRecord.id).desc())
            )
        ).all()
        return {str(value or "UNKNOWN"): int(count) for value, count in rows}

    top_rows = (
        await db.execute(
            select(
                ExecutionRecord.case_id,
                TestCase.code,
                TestCase.name,
                func.count(ExecutionRecord.id).label("failures"),
            )
            .join(TestCase, TestCase.id == ExecutionRecord.case_id)
            .where(finished_condition, ExecutionRecord.pass_flag.is_(False))
            .group_by(ExecutionRecord.case_id, TestCase.code, TestCase.name)
            .order_by(func.count(ExecutionRecord.id).desc())
            .limit(10)
        )
    ).all()

    total = int(total_row.total or 0)
    measured = int(measured_row.measured or 0)
    passed = int(measured_row.passed or 0)
    return {
        "task_id": task.id,
        "task_code": task.code,
        "task_name": task.name,
        "latest_per_case": latest_per_case,
        "total": total,
        "measured": measured,
        "passed": passed,
        "failed": int(measured_row.failed or 0),
        "lucky_pass": int(measured_row.lucky_pass or 0),
        "pass_rate": round(passed / measured * 100, 2) if measured else None,
        "status_counts": await _group_counts(ExecutionRecord.status),
        "error_kind_counts": await _group_counts(ExecutionRecord.error_kind),
        "root_cause_counts": await _group_counts(ExecutionRecord.root_cause),
        "top_failed_cases": [
            {
                "case_id": int(row.case_id),
                "case_code": row.code,
                "case_name": row.name,
                "failures": int(row.failures or 0),
            }
            for row in top_rows
        ],
    }


@router.get(
    "/{task_id}/export",
    summary="导出本次批量执行结果（Excel / JSONL）",
    dependencies=[Depends(require_permission("task:export"))],
)
async def export_task_results(
    task_id: int,
    latest_per_case: bool = Query(
        default=True, description="是否按用例只导出最新一次尝试（false 导出全部尝试）"
    ),
    format: Literal["xlsx", "jsonl"] = Query(
        default="xlsx",
        description=(
            "导出格式：xlsx 受 Excel 单元格 32767 字符上限约束会截断超长字段；"
            "jsonl 不截断，完整保留轮次轨迹等大字段"
        ),
    ),
    include_raw: bool = Query(
        default=False,
        description="xlsx 是否附加「原始明细」页（完整字段 + JSON，含超长文本）",
    ),
    compress: Literal["none", "gzip"] = Query(
        default="none",
        description="JSONL 是否边产出边 gzip 压缩（内存恒定，返回 .jsonl.gz）",
    ),
    verdict: str | None = Query(
        default=None,
        description="逗号分隔过滤执行结论，如 FAIL,ERROR 或 lucky_pass",
    ),
    include: str | None = Query(
        default=None,
        description=(
            "JSONL 按模块裁剪：summary,turns,tools,judge,raw；"
            "默认 summary,turns,tools,judge（不含原始 SSE 帧）"
        ),
    ),
    db: AsyncSession = Depends(get_db),
    operator: str = Depends(get_current_operator),
) -> Response:
    if compress == "gzip" and format != "jsonl":
        raise ValidationError("仅 JSONL 导出支持 gzip 压缩")
    try:
        include_modules = parse_include_modules(include)
    except ValueError as exc:
        raise ValidationError(str(exc)) from exc
    task = await _get_task(db, task_id)
    metrics = await compute_task_metrics(db, task)
    exported_at = now()
    scope_label = (
        "用例最新（每用例只保留最新一次尝试）"
        if latest_per_case
        else "全部尝试（含失败重跑）"
    )
    environment_name = await _env_name(db, task.environment_id)
    row_count = await _count_task_results(
        db, task, latest_per_case=latest_per_case, verdict=verdict
    )
    filename_part = (
        f"task_{_safe_filename_part(task.code)}_results_"
        f"{exported_at:%Y%m%d_%H%M%S}"
    )
    headers = {
        "Content-Disposition": f'attachment; filename="{filename_part}.jsonl"',
        "Access-Control-Expose-Headers": "Content-Disposition",
    }
    if format == "jsonl":
        # 剥离 ORM 快照并提前释放请求级事务，流式下载期间每批使用短生命周期连接。
        db.expunge_all()
        await db.rollback()
        lines = iter_task_results_jsonl(
            task,
            metrics,
            iter_task_result_rows(
                None,
                task,
                latest_per_case=latest_per_case,
                verdict=verdict,
            ),
            environment_name=environment_name,
            scope_label=scope_label,
            exported_by=operator,
            exported_at=exported_at,
            row_count=row_count,
            include=include_modules,
        )
        suffix = ".jsonl.gz" if compress == "gzip" else ".jsonl"
        headers["Content-Disposition"] = (
            f'attachment; filename="{filename_part}{suffix}"'
        )
        body = gzip_jsonl_stream(lines) if compress == "gzip" else lines
        return StreamingResponse(
            body,
            media_type=(
                "application/gzip"
                if compress == "gzip"
                else "application/x-ndjson; charset=utf-8"
            ),
            headers=headers,
        )

    # XLSX 同样不先收集全量行：write-only 逐批写临时文件，响应再流式回传。
    history_rates = await _case_history_rates(
        db,
        {int(case_id) for case_id in (task.case_ids or [])},
        limit=settings.report_near_history_count,
    )
    # 释放请求级数据库事务，write_task_results_workbook 内部按游标短会话分批拉取，
    # 避免长时间 Excel 生成占用连接池。
    db.expunge_all()
    await db.rollback()
    fd, temp_path = tempfile.mkstemp(suffix=".xlsx")
    os.close(fd)
    try:
        await write_task_results_workbook(
            temp_path,
            task,
            metrics,
            iter_task_result_rows(
                None, task, latest_per_case=latest_per_case, verdict=verdict
            ),
            environment_name=environment_name,
            scope_label=scope_label,
            exported_by=operator,
            exported_at=exported_at,
            include_raw=include_raw,
            total_rows=row_count,
            borderline_score=settings.report_borderline_score,
            history_rates=history_rates,
            base_url=settings.report_base_url,
        )
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(temp_path)
        raise
    return FileResponse(
        temp_path,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        filename=f"{filename_part}.xlsx",
        headers={"Access-Control-Expose-Headers": "Content-Disposition"},
        background=BackgroundTask(os.unlink, temp_path),
    )


async def _resolve_plan_rounds(
    db: AsyncSession, task: BatchTask, *, round_scope: str
) -> tuple[BatchTask, list[BatchTask]]:
    """解析计划根与轮次链；round_scope=latest 只取最近一次触发的链。"""
    root = task if task.schedule_source_id is None else await _get_task(
        db, task.schedule_source_id
    )
    rounds = (
        (
            await db.execute(
                select(BatchTask)
                .where(*_round_conditions(root))
                .order_by(BatchTask.id.asc())
            )
        )
        .scalars()
        .all()
    )
    if not rounds:
        raise ValidationError("该计划暂无执行结果，无法导出多轮报表")
    rounds = [item for item in rounds if item.started_at is not None or item.id == root.id]
    if not rounds:
        raise ValidationError("该计划暂无已执行的轮次，无法导出多轮报表")
    if round_scope != "all" and len(rounds) > 1:
        # 按 round_prev_id 分链：无前轮的为链头，取最近触发的一条链。
        by_id = {item.id: item for item in rounds}
        chains: dict[int, list[BatchTask]] = {}
        for item in rounds:
            head = item
            visited = set()
            while head.round_prev_id is not None and head.round_prev_id in by_id:
                if head.id in visited:
                    break
                visited.add(head.id)
                head = by_id[head.round_prev_id]
            chains.setdefault(head.id, []).append(item)
        latest_chain = max(
            chains.values(),
            key=lambda chain: max(
                (item.started_at or item.created_at) for item in chain
            ),
        )
        rounds = sorted(latest_chain, key=lambda item: item.id)
    return root, rounds


async def _count_task_results(
    db: AsyncSession,
    task: BatchTask,
    *,
    latest_per_case: bool,
    verdict: str | None = None,
) -> int:
    """按 _collect_task_results 同一口径统计批次导出行数（只计数，不加载行）。"""
    if latest_per_case:
        latest_ids = (
            select(func.max(ExecutionRecord.id).label("max_id"))
            .where(ExecutionRecord.task_id == task.id)
            .group_by(ExecutionRecord.case_id)
            .subquery()
        )
        condition = ExecutionRecord.id.in_(select(latest_ids.c.max_id))
    else:
        condition = ExecutionRecord.task_id == task.id
    verdict_condition = parse_verdict_filter(verdict)
    if verdict_condition is not None:
        condition = condition & verdict_condition
    return int(
        await db.scalar(
            select(func.count()).select_from(ExecutionRecord).where(condition)
        )
    )


@router.get(
    "/{task_id}/export/rounds",
    summary="导出计划多轮次执行报表（Excel / JSONL）",
    dependencies=[Depends(require_permission("task:export"))],
)
async def export_task_rounds(
    task_id: int,
    format: Literal["xlsx", "jsonl"] = Query(
        default="xlsx",
        description="xlsx=人读报表（概览/轮次对比/问题清单/稳定性/明细/口径说明）；jsonl=程序消费完整数据",
    ),
    round_scope: Literal["latest", "all"] = Query(
        default="latest",
        description="latest=最近一次轮次链；all=计划下全部历次执行（按轮次链分组）",
    ),
    include_raw: bool = Query(
        default=False,
        description="xlsx 是否附加「原始明细」页（完整字段 + JSON，文件显著变大）",
    ),
    include_attempts: bool = Query(
        default=False,
        description="是否展开失败重跑的每次尝试（默认每轮每用例取最新一次尝试）",
    ),
    db: AsyncSession = Depends(get_db),
    operator: str = Depends(get_current_operator),
) -> Response:
    """跨轮聚合报表：轮次对比、用例稳定性、跨轮问题清单与多轮明细。"""
    task = await _get_task(db, task_id)
    root, rounds = await _resolve_plan_rounds(db, task, round_scope=round_scope)

    # 行数上限校验前移到全量加载之前：超限任务不再先把整批执行记录
    # （含轮次轨迹大 JSON）拉进内存后才报错。
    total_estimate = 0
    for item in rounds:
        total_estimate += await _count_task_results(
            db, item, latest_per_case=not include_attempts
        )
    if format == "xlsx" and total_estimate > ROUNDS_XLSX_MAX_ROWS:
        raise ValidationError(
            f"多轮 Excel 报表 {total_estimate} 行超过安全上限 "
            f"{ROUNDS_XLSX_MAX_ROWS}，请改用 JSONL 流式导出"
        )


    round_data: list[RoundData] = []
    case_ids: set[int] = set()
    for chain_index, group in _group_chains(rounds).items():
        for item in group:
            # 流式汇总单轮结果：只保留聚合 / 稳定性所需的精简最新行与全量统计，
            # 不再把整轮 turns/judges 大 JSON 列表驻留内存。
            summary = new_round_summary()
            latest_by_case: dict[int, dict[str, Any]] = {}
            row_count = 0
            async for row in iter_task_result_rows(
                None,
                item,
                latest_per_case=not include_attempts,
                compact=True,
            ):
                row_count += 1
                add_round_summary_row(summary, row)
                case_id = row.get("case_id")
                if case_id is not None:
                    cid = int(case_id)
                    current = latest_by_case.get(cid)
                    if current is None or (row.get("attempt_no") or 0) >= (
                        current.get("attempt_no") or 0
                    ):
                        latest_by_case[cid] = slim_round_row(row)
            if row_count == 0 and item.status in ("PENDING", "RUNNING"):
                continue  # 尚未产生结果的轮次不进入报表
            case_ids.update(int(cid) for cid in summary["case_ids"])
            round_data.append(
                RoundData(
                    task=item,
                    metrics=await compute_task_metrics(db, item),
                    rows=list(latest_by_case.values()),
                    summary=summary,
                    chain_index=chain_index,
                    round_seq=len(round_data) + 1,
                )
            )
    if not round_data:
        raise ValidationError("该计划暂无执行结果，无法导出多轮报表")

    exported_at = now()
    scope_label = (
        "最近一次轮次链（round_scope=latest）"
        if round_scope == "latest"
        else "全部历次执行（round_scope=all，按轮次链分组）"
    )
    environment_name = await _env_name(db, root.environment_id)
    history_rates = await _case_history_rates(
        db, case_ids, limit=settings.report_near_history_count
    )
    aggregates = round_aggregates(round_data)
    stabilities = compute_case_stability(
        round_data, borderline_score=settings.report_borderline_score
    )
    filename_part = (
        f"task_{_safe_filename_part(root.code)}_rounds_"
        f"{exported_at:%Y%m%d_%H%M%S}"
    )

    async def round_rows():
        for rd in round_data:
            async for row in iter_task_result_rows(
                None,
                rd.task,
                latest_per_case=not include_attempts,
            ):
                yield rd, row

    # 提前剥离已加载对象并释放请求级事务，避免慢下载 / 生成期间长时间占用连接池。
    db.expunge_all()
    await db.rollback()
    if format == "jsonl":
        return StreamingResponse(
            iter_rounds_jsonl(
                root,
                round_data,
                aggregates,
                stabilities,
                round_rows(),
                environment_name=environment_name,
                scope_label=scope_label,
                exported_by=operator,
                exported_at=exported_at,
            ),
            media_type="application/x-ndjson; charset=utf-8",
            headers={
                "Content-Disposition": f'attachment; filename="{filename_part}.jsonl"',
                "Access-Control-Expose-Headers": "Content-Disposition",
            },
        )

    fd, temp_path = tempfile.mkstemp(suffix=".xlsx")
    os.close(fd)
    try:
        await write_rounds_workbook(
            temp_path,
            root,
            round_data,
            aggregates,
            stabilities,
            row_stream=round_rows() if include_raw else None,
            environment_name=environment_name,
            scope_label=scope_label,
            exported_by=operator,
            exported_at=exported_at,
            include_raw=include_raw,
            base_url=settings.report_base_url,
            borderline_score=settings.report_borderline_score,
            history_rates=history_rates,
        )
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(temp_path)
        raise
    return FileResponse(
        temp_path,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        filename=f"{filename_part}.xlsx",
        headers={"Access-Control-Expose-Headers": "Content-Disposition"},
        background=BackgroundTask(os.unlink, temp_path),
    )


def _group_chains(rounds: list[BatchTask]) -> dict[int, list[BatchTask]]:
    """按轮次链分组并按触发顺序编号：{链序号: [按轮次顺序的批次]}。"""
    by_id = {item.id: item for item in rounds}
    chains: dict[int, list[BatchTask]] = {}
    for item in rounds:
        head = item
        visited = set()
        while head.round_prev_id is not None and head.round_prev_id in by_id:
            if head.id in visited:
                break
            visited.add(head.id)
            head = by_id[head.round_prev_id]
        chains.setdefault(head.id, []).append(item)
    heads = sorted(
        chains.keys(), key=lambda head_id: by_id[head_id].id
    )
    return {
        index: sorted(chains[head_id], key=lambda item: item.id)
        for index, head_id in enumerate(heads, start=1)
    }
