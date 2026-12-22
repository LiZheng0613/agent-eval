"""Phase 3：用例级抢占队列、租约续期、孤儿回收与批次原子收口。

设计要点（R13 叠加、R4 QUEUED、R14 naive DateTime）：

* API 只负责把待执行用例批量写成 ``execution_record.status = 'QUEUED'`` 并
  发布 Redis 唤醒信号，不再在请求进程内启动长任务；
* Worker 用 ``FOR UPDATE SKIP LOCKED`` 单表原子抢占，抢占成功后立即提交释放
  连接，再切项目上下文执行；
* 每条在途用例由后台协程每 15s 续租 60s；硬超时 1200s 落
  ``ERROR(HARD_TIMEOUT)``；
* 最后一条用例进入终态时按 ``task_id`` 加行锁原子收口 ``batch_task``，
  并复用既有 ``_ensure_next_round`` 派发连续轮次。
"""

from __future__ import annotations

import asyncio
import contextlib
import time
import uuid
from collections import OrderedDict
from dataclasses import dataclass
from datetime import timedelta
from typing import Any

from sqlalchemy import and_, case, delete, exists, func, or_, select, true, tuple_, update
from sqlalchemy.ext.asyncio import AsyncSession

from agent_eval.core.cache import read_cache
from agent_eval.core.config import settings
from agent_eval.core.context import (
    current_project_id_var,
    current_secret_values_var,
    log_context,
    project_context,
)
from agent_eval.core.control_store import ControlStoreError, control_store
from agent_eval.core.logging import get_logger
from agent_eval.core.metrics import record_orphan_reclaim
from agent_eval.db.base import now
from agent_eval.db.session import open_bypass_session
from agent_eval.models.enums import (
    ControlState,
    ExecutionSource,
    ExecutionStatus,
    TaskStatus,
    TerminationStatus,
)
from agent_eval.models.environment import Environment
from agent_eval.models.execution import ExecutionRecord, JudgeResult, TurnTrace
from agent_eval.models.gold_query import FactResult
from agent_eval.models.task import BatchTask
from agent_eval.models.task_retry import CaseRetryRequest
from agent_eval.models.test_case import TestCase
from agent_eval.models.workspace import AgentDomain, Project
from agent_eval.services.capability.placeholders import redact_secrets
from agent_eval.services.case_workbench.exec_stats import refresh_case_execution_stat
from agent_eval.services.engine.error_policy import (
    ERROR_KIND_ENV,
    RETRYABLE_ERROR_KINDS,
)
from agent_eval.services.engine.executor import CaseExecutor
from agent_eval.services.engine.metrics import (
    apply_metrics_to_task,
    compute_task_metrics,
    latest_executions,
)
from agent_eval.services.engine.state_machine import EXECUTION_UNFINISHED_STATUSES
from agent_eval.services.engine.task_state import is_run as task_is_run

logger = get_logger(__name__)

ACTIVE_EXEC_STATUSES = (
    ExecutionStatus.QUEUED.value,
    ExecutionStatus.RUNNING.value,
    ExecutionStatus.PENDING.value,
)

# P1-01：在途用例每 2s 复核一次任务控制面 / 状态，终止后至多 2s 内取消在途执行。
ABORT_POLL_SECONDS = 2.0
#: AUDIT-006：硬超时取消执行协程后等待其收口（释放行锁）的宽限期（秒）。
#: 超过宽限期不再等待，直接落 ERROR(HARD_TIMEOUT)，由运行时 lock_timeout 兜底。
_HARD_TIMEOUT_CANCEL_GRACE_SECONDS = 5.0
#: P3-10：排空重启退出码（区别于显式停机的 0），配合 restart: on-failure 让编排器重新拉起
WORKER_DRAIN_RESTART_EXIT_CODE = 75
#: Worker 进程内只读微缓存（batch_task.qps_limit），最多 512 项、TTL 5s。
_QPS_MICRO_CACHE: OrderedDict[int, tuple[float | None, float]] = OrderedDict()
_QPS_MICRO_MAX_ENTRIES = 512


async def _task_still_active(task_id: int) -> bool:
    """任务是否仍在运行且未带终止意图（控制位优先，其次 DB 状态）。"""
    state = await control_store.get_state(task_id)
    if state in {ControlState.ABORTING.value, ControlState.ABORTED.value}:
        return False
    async with open_bypass_session() as db:
        status = await db.scalar(
            select(BatchTask.status).where(BatchTask.id == task_id)
        )
        control = await db.scalar(
            select(BatchTask.control_state).where(BatchTask.id == task_id)
        )
    if status is None or str(status) != TaskStatus.RUNNING.value:
        return False
    return str(control or "") != ControlState.ABORTING.value


@dataclass(slots=True)
class ClaimedCase:
    """Worker 原子抢占到的一条待执行用例。"""

    id: int
    project_id: int
    task_id: int | None
    case_id: int
    case_version: int
    environment_id: int | None
    attempt_no: int
    source: str
    project_stage: str | None
    domain_id: int | None = None
    domain_code: str | None = None
    project_limit: int = 1
    environment_limit: int = 1
    task_limit: int = 0
    # 抢占时的孤儿回收次数：作为用例级围栏 token（P0-03），回收重排后单调递增。
    reclaim_count: int = 0
    # 任务级开关：是否在判失败后追问自检（P1-03）
    enable_self_check: bool = False


def _stage_for_filter(stage_filter: str) -> str:
    value = (stage_filter or "ALL").strip().upper()
    return value if value in {"QA", "DEV", "ALL"} else "ALL"


# ---------------------------------------------------------------------- #
# 入队
# ---------------------------------------------------------------------- #
async def _locked_task(
    db: AsyncSession, task_id: int
) -> BatchTask | None:
    return await db.scalar(
        select(BatchTask).where(BatchTask.id == task_id).with_for_update()
    )


def _allowed_statuses(
    retry_failed: bool, resume: bool, allow_running: bool = False
) -> set[str]:
    if retry_failed:
        return {
            TaskStatus.COMPLETED.value,
            TaskStatus.ABORTED.value,
            TaskStatus.FAILED.value,
        }
    if resume:
        allowed = {TaskStatus.ABORTED.value, TaskStatus.FAILED.value}
        if allow_running:
            # 仅供队列侧恢复重入（无活跃执行的 RUNNING 任务）：只重新入队未完成用例。
            # API 入口不传此开关，保持「运行中任务不可续做」的既有语义。
            allowed.add(TaskStatus.RUNNING.value)
        return allowed
    # D1-04：普通启动只接受 PENDING（与内联 scheduler.start 同口径）。RUNNING 任务的
    # 「幂等重入」会把在途 QUEUED / RUNNING 行全部终止且不重排 QUEUED 用例，不再允许；
    # 恢复重入必须显式走 resume / retry_failed / allow_running 语义。
    return {TaskStatus.PENDING.value}


async def _enqueue_locked(
    db: AsyncSession,
    task: BatchTask,
    *,
    retry_failed: bool,
    resume: bool,
    source: str | None,
) -> int:
    """在已持有任务行锁的会话内创建 QUEUED 占位行。"""
    # 延迟导入避免 scheduler ↔ queue 的循环依赖。
    from agent_eval.services.engine.scheduler import scheduler

    # A3-05：任何启动路径（含普通 PENDING）都不得把已带终止意图的任务
    # 覆写为 RUNNING 或生成无人认领的 QUEUED 占位行。
    if str(task.control_state or "") == ControlState.ABORTING.value or (
        await control_store.get_state(int(task.id)) == ControlState.ABORTING.value
    ):
        logger.info(
            "任务已带终止意图，拒绝入队 task=%s control_state=%s",
            task.id,
            task.control_state,
        )
        return 0

    case_ids = await scheduler._select_case_ids(
        db, task, retry_failed=retry_failed, resume=resume
    )
    if not case_ids:
        return 0

    attempt_bases = await scheduler._attempt_bases(db, task.id)
    versions = dict(
        (
            await db.execute(
                select(TestCase.id, TestCase.current_version).where(
                    TestCase.id.in_(case_ids)
                )
            )
        ).all()
    )
    stage = await db.scalar(select(Project.stage).where(Project.id == task.project_id))

    # 重新入队前收口上一次中断遗留的在途占位（RUNNING/PENDING），
    # 避免新 QUEUED 与永远 RUNNING 的旧行并存导致批次无法收口。
    await db.execute(
        update(ExecutionRecord)
        .where(
            ExecutionRecord.task_id == task.id,
            ExecutionRecord.status.in_(
                [
                    ExecutionStatus.RUNNING.value,
                    ExecutionStatus.PENDING.value,
                    ExecutionStatus.QUEUED.value,
                ]
            ),
        )
        .values(
            status=ExecutionStatus.ABORTED.value,
            finished_at=now(),
            error_message="重新入队前收口在途占位",
        )
    )

    base_source = source or (
        ExecutionSource.RESUME.value
        if resume
        else ExecutionSource.RETRY.value
        if retry_failed
        else ExecutionSource.BATCH.value
    )
    queue_source = (
        ExecutionSource.RESUME.value
        if resume
        else ExecutionSource.RETRY.value
        if retry_failed
        else base_source
    )
    for case_id in case_ids:
        version = int(versions.get(case_id) or 1)
        db.add(
            ExecutionRecord(
                project_id=task.project_id,
                project_stage=stage,
                trace_uid=str(uuid.uuid7()),
                task_id=task.id,
                case_id=int(case_id),
                case_version=version,
                case_snapshot=None,
                environment_id=task.environment_id,
                source=queue_source,
                status=ExecutionStatus.QUEUED.value,
                attempt_no=attempt_bases.get(int(case_id), 0) + 1,
                started_at=now(),
            )
        )

    task.status = TaskStatus.RUNNING.value
    task.control_state = ControlState.RUNNING.value
    task.started_at = task.started_at or now()
    task.finished_at = None
    task.error_message = None
    task.total_cases = len(task.case_ids or [])
    return len(case_ids)


async def request_task_start(
    task_id: int,
    *,
    retry_failed: bool = False,
    resume: bool = False,
    source: str | None = None,
    allow_running: bool = False,
) -> bool:
    """API 启动入口：生产走 QUEUED 队列，单机/测试复用进程内调度器。

    生产 compose 将 ``INLINE_WORKER_ENABLED=false``，此时只写 QUEUED 并发布
    Redis 唤醒，由 worker-qa/dev 抢占；本地开发与存量测试没有独立 Worker 进程，
    复用既有进程内执行器，保证单机行为与历史断言语义完全一致。

    ``allow_running`` 仅由队列侧恢复（无活跃执行的 RUNNING 任务）使用，允许对
    RUNNING 任务以 ``resume`` 语义重新入队未完成用例；API 入口不应传此开关。
    """
    if settings.inline_worker_enabled:
        from agent_eval.services.engine.scheduler import scheduler

        return await scheduler.start(
            task_id, retry_failed=retry_failed, resume=resume
        )

    queued = 0
    stage: str | None = None
    async with open_bypass_session() as db:
        task = await _locked_task(db, task_id)
        if task is None or not task_is_run(task):
            return False
        if str(task.status) not in _allowed_statuses(
            retry_failed, resume, allow_running
        ):
            return False
        state = await control_store.get_state(task_id)
        # A3-05：所有启动语义（含普通 PENDING）都拒绝 DB/Redis ABORTING，避免把终止意图
        # 覆盖为 RUNNING 或留下 Redis=ABORTING 时无人认领的 QUEUED 卡死任务。
        if (
            state == ControlState.ABORTING.value
            or str(task.control_state or "") == ControlState.ABORTING.value
        ):
            logger.info(
                "任务带终止意图，拒绝启动 task=%s redis_state=%s db_control=%s",
                task_id,
                state,
                task.control_state,
            )
            return False
        # 与内联 ``scheduler.start`` 同口径：普通启动不接受已终止的控制位；
        # 续做 / 失败重跑正是用户在终止后的显式动作，允许从 ABORTED 拉起。
        if not (retry_failed or resume) and (
            state == ControlState.ABORTED.value
            or str(task.control_state or "") == ControlState.ABORTED.value
        ):
            return False
        if task.start_requested_at is None:
            task.start_requested_at = now()
        queued = await _enqueue_locked(
            db, task, retry_failed=retry_failed, resume=resume, source=source
        )
        stage = await db.scalar(
            select(Project.stage).where(Project.id == task.project_id)
        )
        transitioned = False
        if queued and (retry_failed or resume):
            # 控制位同步翻转为 RUNNING，否则 Worker 的 promote / finalize 会把
            # 残留的 ABORTED 当成终止意图直接收口。R3-A13：必须在行锁内、
            # DB 提交前完成条件切换；失败则回滚已写入的 QUEUED/任务状态。
            transitioned = await control_store.transition(
                task_id,
                ControlState.RUNNING.value,
                expected={None, "RUNNING", "FINISHED", "FAILED", "ABORTED"},
            )
            if not transitioned:
                await db.rollback()
                return False
        try:
            await db.commit()
        except Exception:
            await db.rollback()
            if transitioned:
                # R7-A06：条件回滚，仅当控制位仍为 RUNNING 时才清理/恢复旧状态，
                # 避免覆盖并发 abort 写入的 ABORTING。
                if state is None:
                    await control_store.clear_if_state(
                        task_id, expected=ControlState.RUNNING.value
                    )
                else:
                    await control_store.transition(
                        task_id,
                        state,
                        expected={ControlState.RUNNING.value},
                    )
            raise

    if queued:
        await control_store.wake_stage(stage or "ALL", count=queued)
        # 本地开发/测试没有独立 Worker 进程时，允许 API 进程内联消费；
        # 生产 compose 将 INLINE_WORKER_ENABLED=false，仅由 worker-qa/dev 消费。
        if settings.inline_worker_enabled:
            inline_runner.start(task_id, stage or "ALL")
    return bool(queued)


async def promote_retry_requests(
    *,
    stage_filter: str = "ALL",
    task_ids: list[int] | None = None,
    limit: int = 50,
) -> int:
    """把持久化 ``case_retry_request`` 转成 QUEUED 用例，供任意 Worker 抢占。

    生产 API 不启动进程内调度器，单用例重试只落请求行；Worker 在本函数中
    原子领取请求并生成执行占位，随后走同一套 claim/lease/软排空链路。
    """
    stage = _stage_for_filter(stage_filter)
    promoted = 0
    stage_counts: dict[str, int] = {}
    base_filters = [
        CaseRetryRequest.status == "QUEUED",
        BatchTask.status == TaskStatus.RUNNING.value,
        BatchTask.control_state != ControlState.ABORTING.value,
    ]
    if stage != "ALL":
        base_filters.append(Project.stage == stage)
    if task_ids:
        base_filters.append(CaseRetryRequest.task_id.in_(task_ids))

    # R2 FINAL-18：先在不加锁的预览查询里拿到候选任务，锁外批量预检控制位（Redis），
    # 行锁事务内只做 DB 读写，避免 Redis 抖动拖长 FOR UPDATE 持锁时间。
    async with open_bypass_session() as db:
        preview_task_ids = (
            await db.execute(
                select(CaseRetryRequest.task_id)
                .join(BatchTask, CaseRetryRequest.task_id == BatchTask.id)
                .join(Project, BatchTask.project_id == Project.id)
                .where(*base_filters)
                .distinct()
                .limit(limit * 4)
            )
        ).scalars().all()
    aborting_tasks = await _prefetch_aborting_tasks(
        {int(item) for item in preview_task_ids if item is not None}
    )

    async with open_bypass_session() as db:
        stmt = (
            select(
                CaseRetryRequest.id,
                CaseRetryRequest.task_id,
                CaseRetryRequest.case_id,
                CaseRetryRequest.requested_by,
                BatchTask.project_id,
                Project.stage,
            )
            .join(BatchTask, CaseRetryRequest.task_id == BatchTask.id)
            .join(Project, BatchTask.project_id == Project.id)
            .where(*base_filters)
            .order_by(CaseRetryRequest.id.asc())
            .with_for_update(of=CaseRetryRequest, skip_locked=True)
            .limit(limit)
        )
        rows = (await db.execute(stmt)).all()
        if not rows:
            return 0

        for request_id, task_id, case_id, _requested_by, project_id, _stage in rows:
            if int(task_id) in aborting_tasks:
                await db.execute(
                    update(CaseRetryRequest)
                    .where(CaseRetryRequest.id == request_id)
                    .values(
                        status="ABORTED",
                        finished_at=now(),
                        error_message="任务终止，重试请求未执行",
                    )
                )
                continue
            active = await db.scalar(
                select(ExecutionRecord.id)
                .where(
                    ExecutionRecord.task_id == task_id,
                    ExecutionRecord.case_id == case_id,
                    ExecutionRecord.status.in_(ACTIVE_EXEC_STATUSES),
                )
                .limit(1)
            )
            if active is not None:
                continue
            base = int(
                await db.scalar(
                    select(func.max(ExecutionRecord.attempt_no)).where(
                        ExecutionRecord.task_id == task_id,
                        ExecutionRecord.case_id == case_id,
                    )
                )
                or 0
            )
            version = int(
                await db.scalar(
                    select(TestCase.current_version).where(TestCase.id == case_id)
                )
                or 1
            )
            await db.execute(
                update(CaseRetryRequest)
                .where(CaseRetryRequest.id == request_id)
                .values(status="RUNNING", started_at=now())
            )
            db.add(
                ExecutionRecord(
                    project_id=int(project_id),
                    project_stage=str(_stage) if _stage else None,
                    trace_uid=str(uuid.uuid7()),
                    task_id=int(task_id),
                    case_id=int(case_id),
                    case_version=version,
                    case_snapshot=None,
                    environment_id=await db.scalar(
                        select(BatchTask.environment_id).where(
                            BatchTask.id == task_id
                        )
                    ),
                    source=ExecutionSource.RETRY.value,
                    status=ExecutionStatus.QUEUED.value,
                    attempt_no=base + 1,
                    started_at=now(),
                )
            )
            promoted += 1
            stage_key = str(_stage or "ALL")
            stage_counts[stage_key] = stage_counts.get(stage_key, 0) + 1
        await db.commit()

    for item, count in stage_counts.items():
        await control_store.wake_stage(item, count=count)
    if promoted:
        logger.info("单用例重试请求已转 QUEUED count=%d", promoted)
    return promoted


async def complete_retry_request(
    task_id: int | None, case_id: int, execution_id: int
) -> None:
    """执行完成后按执行终态收口对应的 RUNNING 重试请求。"""
    if task_id is None:
        return
    async with open_bypass_session() as db:
        execution_status = await db.scalar(
            select(ExecutionRecord.status).where(ExecutionRecord.id == execution_id)
        )
        final = "ABORTED" if execution_status == "ABORTED" else "DONE"
        await db.execute(
            update(CaseRetryRequest)
            .where(
                CaseRetryRequest.task_id == task_id,
                CaseRetryRequest.case_id == case_id,
                CaseRetryRequest.status == "RUNNING",
            )
            .values(
                status=final,
                finished_at=now(),
                error_message=None if final == "DONE" else "用例执行被终止",
            )
        )
        await db.commit()


async def abort_retry_requests(task_id: int) -> None:
    """终止任务时一并收口尚未执行/执行中的单用例重试请求。"""
    async with open_bypass_session() as db:
        await db.execute(
            update(CaseRetryRequest)
            .where(
                CaseRetryRequest.task_id == task_id,
                CaseRetryRequest.status.in_(["QUEUED", "RUNNING"]),
            )
            .values(
                status="ABORTED",
                finished_at=now(),
                error_message="任务终止，重试请求未完成",
            )
        )
        await db.commit()


async def reconcile_stale_retry_requests(*, limit: int = 200) -> int:
    """队列侧收口僵死的 ``RUNNING`` 单用例重试请求（不依赖任务级锁）。

    生产模式下 cron / API 不再持有任务级 Redis 锁与 DB ``run_token``，
    「能否拿到任务锁」不能作为无人执行的判据。这里只看用例级事实：

    * 该请求对应的 ``(task_id, case_id)`` 已没有任何活跃执行记录
      （QUEUED/RUNNING/PENDING）时，视为 Worker 已完成或丢失；
    * 若最新一次执行已有终态，则按 ``complete_retry_request`` 同口径收口为
      DONE / ABORTED；若从未产生执行记录且已超过宽限期，则重置为 QUEUED
      等待重新 promote。
    """
    stale_grace_seconds = max(60.0, float(settings.case_lease_seconds) * 2)
    reconciled = 0
    task_ids: set[int] = set()
    async with open_bypass_session() as db:
        active_execution_exists = (
            select(ExecutionRecord.id)
            .where(
                ExecutionRecord.task_id == CaseRetryRequest.task_id,
                ExecutionRecord.case_id == CaseRetryRequest.case_id,
                ExecutionRecord.status.in_(ACTIVE_EXEC_STATUSES),
            )
            .correlate(CaseRetryRequest)
            .exists()
        )
        rows = (
            await db.execute(
                select(
                    CaseRetryRequest.id,
                    CaseRetryRequest.task_id,
                    CaseRetryRequest.case_id,
                    CaseRetryRequest.started_at,
                )
                .where(
                    CaseRetryRequest.status == "RUNNING",
                    ~active_execution_exists,
                )
                .order_by(CaseRetryRequest.id.asc())
                .with_for_update(skip_locked=True)
                .limit(limit)
            )
        ).all()
        for request_id, task_id, case_id, started_at in rows:
            latest_status = await db.scalar(
                select(ExecutionRecord.status)
                .where(
                    ExecutionRecord.task_id == task_id,
                    ExecutionRecord.case_id == case_id,
                )
                .order_by(ExecutionRecord.id.desc())
                .limit(1)
            )
            if latest_status is not None:
                # 最新一次执行已有终态：按执行终态收口请求。
                final = (
                    "ABORTED"
                    if str(latest_status) == ExecutionStatus.ABORTED.value
                    else "DONE"
                )
                await db.execute(
                    update(CaseRetryRequest)
                    .where(CaseRetryRequest.id == request_id)
                    .values(
                        status=final,
                        finished_at=now(),
                        error_message=(
                            None if final == "DONE" else "用例执行被终止"
                        ),
                    )
                )
            elif started_at is not None and started_at < now() - timedelta(
                seconds=stale_grace_seconds
            ):
                # 从未产生执行记录（promote 事务丢失或记录已被清理）：放回队列重新领取。
                await db.execute(
                    update(CaseRetryRequest)
                    .where(CaseRetryRequest.id == request_id)
                    .values(status="QUEUED", started_at=None)
                )
            else:
                continue
            task_ids.add(int(task_id))
            reconciled += 1
        if reconciled:
            await db.commit()
        else:
            await db.rollback()

    for stale_task_id in task_ids:
        with contextlib.suppress(Exception):
            await finalize_task(stale_task_id)
    if reconciled:
        logger.warning("队列侧收口僵死单用例重试请求 count=%d", reconciled)
    return reconciled


def _retry_limit_for(task: BatchTask, error_kind: str) -> int:
    """按 batch_task 重试配置返回该错误类型允许的最大尝试次数（attempt_no 上限）。"""
    kind = str(error_kind or "")
    if kind == ERROR_KIND_ENV:
        return max(
            int(task.max_error_retries or 0) if task.retry_on_error else 0,
            int(task.max_env_retries or 0) if task.retry_on_env_error else 0,
        )
    if task.retry_on_error and kind in RETRYABLE_ERROR_KINDS:
        return int(task.max_error_retries or 0)
    return 0


async def enqueue_retry_if_needed(claim: ClaimedCase) -> bool:
    """按 batch_task 的重试配置决定是否为 ERROR 用例再入队一次 RETRY。

    R2 FINAL-17：整段在 ``batch_task`` 行锁内完成，与 :func:`finalize_task` 串行化，
    消除「执行终态已提交 → 另一 Worker 抢先把任务收口 COMPLETED 并派生下一轮 →
    本 Worker 才插入 QUEUED 重试行」的跨事务窗口：

    * 先拿到锁：重试行入队后 ``finalize_task`` 才能看到活跃行，不会提前收口；
    * 后拿到锁且任务已被收口为 COMPLETED：入队重试行并把任务收敛回 RUNNING，
      重试统计不丢失；ABORTED / FAILED 等终态不再追加自动重试。
    """
    if claim.task_id is None:
        return False
    reopened = False
    # 锁外预读控制位（Redis IO 不进入行锁临界区），锁内再以 DB control_state 复核。
    state = await control_store.get_state(claim.task_id)
    async with open_bypass_session() as db:
        task = await _locked_task(db, claim.task_id)
        if task is None or not task_is_run(task):
            return False
        if str(task.status) not in {TaskStatus.RUNNING.value, TaskStatus.COMPLETED.value}:
            return False
        record = await db.scalar(
            select(ExecutionRecord).where(ExecutionRecord.id == claim.id)
        )
        if record is None or str(record.status) != ExecutionStatus.ERROR.value:
            return False
        if state in {ControlState.ABORTING.value, ControlState.ABORTED.value}:
            return False
        if str(task.control_state or "") == ControlState.ABORTING.value:
            return False
        limit = _retry_limit_for(task, str(record.error_kind or ""))
        if limit <= 0 or int(claim.attempt_no) > limit:
            return False

        stage = await db.scalar(
            select(Project.stage).where(Project.id == claim.project_id)
        )
        # P1-03：退避生效——未到 not_before 的重试行不会被 claim_batch 认领
        backoff_seconds = max(0.0, float(getattr(task, "retry_backoff_seconds", 0) or 0))
        db.add(
            ExecutionRecord(
                project_id=claim.project_id,
                project_stage=stage,
                trace_uid=str(uuid.uuid7()),
                task_id=claim.task_id,
                case_id=claim.case_id,
                case_version=claim.case_version,
                case_snapshot=None,
                environment_id=claim.environment_id,
                source=ExecutionSource.RETRY.value,
                status=ExecutionStatus.QUEUED.value,
                attempt_no=int(claim.attempt_no) + 1,
                started_at=now(),
                not_before=(now() + timedelta(seconds=backoff_seconds)) if backoff_seconds > 0 else None,
            )
        )
        if str(task.status) == TaskStatus.COMPLETED.value:
            # 收口先于重试判定：任务重新收敛回 RUNNING，交由重试行完成后再次收口。
            task.status = TaskStatus.RUNNING.value
            task.control_state = ControlState.RUNNING.value
            task.finished_at = None
            task.error_message = None
            reopened = True
            logger.warning(
                "任务已被提前收口，自动重试入队后收敛回 RUNNING task=%s exec=%s",
                claim.task_id,
                claim.id,
            )
        await db.commit()
    if reopened:
        await control_store.set_state(claim.task_id, ControlState.RUNNING.value)
    await control_store.wake_stage(stage or "ALL")
    if settings.inline_worker_enabled:
        inline_runner.start(claim.task_id, stage or "ALL")
    return True


# ---------------------------------------------------------------------- #
# 抢占
# ---------------------------------------------------------------------- #
async def _eligible_projects(
    db: AsyncSession, stage_filter: str, task_ids: list[int] | None
) -> list[tuple[int, str, int, int | None, str | None]]:
    """返回 (project_id, stage, max_concurrency, domain_id, domain_code)。"""
    stmt = (
        select(
            Project.id,
            Project.stage,
            Project.max_concurrency,
            Project.domain_id,
            AgentDomain.code,
        )
        .join(AgentDomain, AgentDomain.id == Project.domain_id)
        .where(
            Project.is_active.is_(True),
            AgentDomain.is_active.is_(True),
        )
    )
    if stage_filter != "ALL":
        stmt = stmt.where(Project.stage == stage_filter)
    projects = (await db.execute(stmt)).all()
    if not projects:
        return []
    project_ids = [int(row[0]) for row in projects]
    running_stmt = (
        select(ExecutionRecord.project_id, func.count(ExecutionRecord.id))
        .where(
            ExecutionRecord.status == ExecutionStatus.RUNNING.value,
            ExecutionRecord.project_id.in_(project_ids),
        )
        .group_by(ExecutionRecord.project_id)
    )
    if task_ids:
        running_stmt = running_stmt.where(ExecutionRecord.task_id.in_(task_ids))
    running = {
        int(project_id): int(count)
        for project_id, count in (await db.execute(running_stmt)).all()
    }
    return [
        (
            int(pid),
            str(stage or "DEV"),
            int(max_conc or 1),
            int(domain_id) if domain_id is not None else None,
            str(domain_code) if domain_code is not None else None,
        )
        for pid, stage, max_conc, domain_id, domain_code in projects
        if running.get(int(pid), 0) < int(max_conc or 1)
    ]


async def _eligible_environments(
    db: AsyncSession, project_ids: list[int]
) -> dict[int, int]:
    """返回有可用并发余量的环境：``env_id -> max_concurrency``（ARCH-008）。

    DB 侧 ``RUNNING`` 数已达到环境自身 ``max_concurrency`` 的环境直接排除；
    Redis 槽位预检在锁外再进行一次精确余量过滤。
    """
    if not project_ids:
        return {}
    env_rows = (
        await db.execute(
            select(Environment.id, Environment.max_concurrency).where(
                Environment.project_id.in_(project_ids)
            )
        )
    ).all()
    if not env_rows:
        return {}
    env_limits = {
        int(env_id): max(1, int(max_conc or 1)) for env_id, max_conc in env_rows
    }
    rows = (
        await db.execute(
            select(ExecutionRecord.environment_id, func.count(ExecutionRecord.id))
            .where(
                ExecutionRecord.status == ExecutionStatus.RUNNING.value,
                ExecutionRecord.environment_id.in_(list(env_limits)),
            )
            .group_by(ExecutionRecord.environment_id)
        )
    ).all()
    used = {int(env_id): int(count) for env_id, count in rows if env_id is not None}
    return {
        env_id: limit
        for env_id, limit in env_limits.items()
        if used.get(env_id, 0) < limit
    }


async def _db_running_counts(
    db: AsyncSession,
    *,
    project_ids: list[int],
    env_ids: list[int],
    task_ids: list[int],
) -> tuple[dict[int, int], dict[int, int], dict[int, int]]:
    """按项目 / 环境 / 任务三个维度统计 DB 侧 ``RUNNING`` 执行数（AUDIT-024）。

    Valkey 重启（无持久化或 flush）后并发槽位 ZSET 成员全丢，而 DB 中的在途
    用例仍为 RUNNING；认领前以 DB 计数作为硬上限兜底，避免重启窗口内超卖。
    """
    running = ExecutionRecord.status == ExecutionStatus.RUNNING.value

    async def _group(column: Any, ids: list[int]) -> dict[int, int]:
        if not ids:
            return {}
        rows = (
            await db.execute(
                select(column, func.count(ExecutionRecord.id))
                .where(running, column.in_(ids))
                .group_by(column)
            )
        ).all()
        return {int(key): int(count) for key, count in rows if key is not None}

    return (
        await _group(ExecutionRecord.project_id, project_ids),
        await _group(ExecutionRecord.environment_id, env_ids),
        await _group(ExecutionRecord.task_id, task_ids),
    )


async def _release_holder_slots(
    slots: list[tuple[str, int, str]], holder: str
) -> None:
    """释放某持有者已借出的全部并发槽位（用于抢占中途放弃）。"""
    for item in list(slots):
        scope, key, slot_holder = item
        if slot_holder != holder:
            continue
        await control_store.release_concurrency_slot(scope, key, holder)
        slots.remove(item)


def _claim_candidates_stmt(
    filters: list[Any],
    project_ids: list[int],
    *,
    per_project_cap: int,
    scan_limit: int,
    project_order: dict[int, int] | None = None,
    env_budget: dict[int, int] | None = None,
):
    """构建 LATERAL 抢占候选查询（独立函数便于单测编译 SQL）。

    ARCH-008：先按 ``(project_id, environment_id)`` 计算环境级轮询序号
    ``env_rn``，再在项目内按 ``env_rn/env_id/id`` 计算项目级轮询序号
    ``project_rn``。外层先按 ``project_rn`` 排序，保证每一轮每个项目恰好贡献
    一条候选（跨项目公平）；再按 ``env_rn`` 排序，保证项目内各环境交错，
    互不队头阻塞。

    R2-P1-1：当活跃项目数大于 ``scan_limit`` 时，仅靠 ``project_rn`` 仍会让
    固定的一批低 ``env_id`` 项目长期占据窗口。``project_order`` 给出本批项目
    轮转顺序（``claim_batch`` / Worker 每批推进游标），外层按 ``project_rn``
    后立即按 ``proj_order`` 排序，使窗口逐批覆盖不同项目。

    R2-P1-1（env_budget）：在 SQL 层直接按环境剩余额度截断 ``env_rn``，避免
    Python 侧二次丢弃导致 ``LIMIT scan_limit`` 被低额度环境浪费；``None`` 表示
    不限制（降级/无环境队列）。
    """
    projects = (
        select(Project.id.label("pid"))
        .where(Project.id.in_(project_ids))
        .cte("claim_projects")
    )
    ranked = (
        select(
            ExecutionRecord.id.label("id"),
            ExecutionRecord.project_id.label("pid"),
            ExecutionRecord.environment_id.label("env_id"),
            ExecutionRecord.task_id.label("task_id"),
            func.row_number()
            .over(
                partition_by=(
                    ExecutionRecord.project_id,
                    ExecutionRecord.environment_id,
                ),
                order_by=ExecutionRecord.id.asc(),
            )
            .label("env_rn"),
        )
        .where(*filters, ExecutionRecord.project_id == projects.c.pid)
        .correlate(projects)
        .subquery("ranked_queue")
    )
    scoped = ranked
    if env_budget:
        budget = case(env_budget, value=ranked.c.env_id, else_=0)
        scoped = (
            select(
                ranked.c.id,
                ranked.c.pid,
                ranked.c.env_id,
                ranked.c.task_id,
                ranked.c.env_rn,
            )
            .where(
                or_(
                    ranked.c.env_id.is_(None),
                    ranked.c.env_rn <= budget,
                )
            )
            .subquery("budgeted_queue")
        )
    order_column = None
    if project_order:
        order_column = case(
            project_order,
            value=scoped.c.pid,
            else_=len(project_order),
        ).label("proj_order")
    per_project_columns: list[Any] = [
        scoped.c.id,
        scoped.c.pid,
        scoped.c.env_id,
        scoped.c.task_id,
        scoped.c.env_rn,
        func.row_number()
        .over(
            partition_by=scoped.c.pid,
            order_by=(
                scoped.c.env_rn.asc(),
                scoped.c.env_id.asc().nulls_first(),
                scoped.c.id.asc(),
            ),
        )
        .label("project_rn"),
    ]
    if order_column is not None:
        per_project_columns.append(order_column)
    per_project = (
        select(*per_project_columns)
        .select_from(scoped)
        .order_by(
            scoped.c.env_rn.asc(),
            scoped.c.env_id.asc().nulls_first(),
            scoped.c.id.asc(),
        )
        .limit(per_project_cap)
        .lateral("claim_queue")
    )
    outer_order: list[Any] = [per_project.c.project_rn.asc()]
    if order_column is not None:
        outer_order.append(per_project.c.proj_order.asc())
    outer_order.extend(
        [
            per_project.c.env_rn.asc(),
            per_project.c.env_id.asc().nulls_first(),
            per_project.c.id.asc(),
        ]
    )
    return (
        select(
            per_project.c.id,
            per_project.c.pid,
            per_project.c.env_id,
            per_project.c.task_id,
            per_project.c.env_rn,
            per_project.c.project_rn,
        )
        .select_from(projects.join(per_project, true()))
        .order_by(*outer_order)
        .limit(scan_limit)
    )


#: R2-P1-1：跨批次项目轮转游标（按 Worker 隔离），保证 ``项目数 > scan_limit``
#: 时窗口逐批滑动，而不是固定一批低 env_id 项目长期独占。
_project_rotation_cursor: dict[str, int] = {}


def _rotated_project_order(
    project_ids: list[int], rotation_key: str
) -> dict[int, int]:
    """按游标旋转 ``sorted(project_ids)``，返回 ``pid -> 本批排序位次``。"""
    ordered = sorted({int(pid) for pid in project_ids})
    if not ordered:
        return {}
    cursor = _project_rotation_cursor.get(rotation_key, 0)
    _project_rotation_cursor[rotation_key] = (cursor + 1) % len(ordered)
    offset = cursor % len(ordered)
    rotated = ordered[offset:] + ordered[:offset]
    return {pid: index for index, pid in enumerate(rotated)}


async def _claim_candidates(
    db: AsyncSession,
    filters: list[Any],
    project_ids: list[int],
    *,
    per_project_cap: int,
    scan_limit: int,
    env_budget: dict[int, int] | None = None,
    rotation_key: str = "_global",
) -> list[tuple[int, int, int | None, int | None]]:
    """按项目 + 环境公平取候选（ARCH-008）。

    返回 ``(execution_id, project_id, task_id, environment_id)``。当提供
    ``env_budget`` 时，每个环境的候选行数不超过其当前可用余量，防止低并发
    环境造成 ``QUEUED → RUNNING → QUEUED`` 的软抢占写放大；该约束已下推到
    SQL，``LIMIT scan_limit`` 不再被无效行浪费。

    ``rotation_key`` 用于跨批次项目轮转：同一 Worker 每调用一次推进一次游标，
    在活跃项目数大于 ``scan_limit`` 时逐批覆盖不同项目子集。
    """
    project_order = _rotated_project_order(project_ids, rotation_key)
    rows = (
        await db.execute(
            _claim_candidates_stmt(
                filters,
                project_ids,
                per_project_cap=per_project_cap,
                scan_limit=scan_limit,
                project_order=project_order,
                env_budget=env_budget,
            )
        )
    ).all()
    result: list[tuple[int, int, int | None, int | None]] = []
    env_counts: dict[int, int] = {}
    for row in rows:
        env_id = int(row.env_id) if row.env_id is not None else None
        if env_id is not None and env_budget is not None:
            budget = int(env_budget.get(env_id, 0))
            if budget <= 0 or env_counts.get(env_id, 0) >= budget:
                continue
            env_counts[env_id] = env_counts.get(env_id, 0) + 1
        result.append(
            (
                int(row.id),
                int(row.pid),
                int(row.task_id) if row.task_id is not None else None,
                env_id,
            )
        )
        if len(result) >= scan_limit:
            break
    return result


async def _prefetch_aborting_tasks(task_ids: set[int]) -> set[int]:
    """锁外批量预检任务控制位：返回已带终止意图（ABORTING/ABORTED）的任务 ID。

    ARCH-008 P3-7：使用 ``control_store.get_states`` 一次 ``MGET`` 批量读取，
    不再按 task_id 串行访问 Valkey。
    """
    if not task_ids:
        return set()
    states = await control_store.get_states(task_ids)
    return {
        task_id
        for task_id, state in states.items()
        if state in {ControlState.ABORTING.value, ControlState.ABORTED.value}
    }


async def _release_claims(execution_ids: list[int], worker_id: str) -> None:
    """把本 Worker 软抢占但最终未执行的行按围栏回滚为 QUEUED（R2 FINAL-18）。"""
    if not execution_ids:
        return
    async with open_bypass_session() as db:
        # m-01：先取当前租约代数，再把 (id, reclaim_count) 一起作为围栏条件；
        # 若期间被 reclaim_orphans 回收重排，reclaim_count 已变化，本次释放不会误伤新租约。
        rows = (
            await db.execute(
                select(ExecutionRecord.id, ExecutionRecord.reclaim_count)
                .where(
                    ExecutionRecord.id.in_(execution_ids),
                    ExecutionRecord.status == ExecutionStatus.RUNNING.value,
                    ExecutionRecord.claimed_by_worker_id == worker_id,
                )
                .order_by(ExecutionRecord.id.asc())
                .with_for_update()
            )
        ).all()
        if not rows:
            return
        fenced_pairs = [
            (int(row.id), int(row.reclaim_count or 0)) for row in rows
        ]
        cleared_ids = [pair[0] for pair in fenced_pairs]
        # AUDIT-061：SLOT_LOSS_POLICY=YIELD 让回 QUEUED 时，本次被中止尝试写入的
        # 轮次 / 裁判 / 事实结果必须同事务清理，避免下一持有方接管时残留旧轮次。
        # 不递增 reclaim_count：YIELD 不是故障重试，不得消耗故障重试额度。
        await db.execute(
            delete(TurnTrace).where(TurnTrace.execution_id.in_(cleared_ids))
        )
        await db.execute(
            delete(JudgeResult).where(JudgeResult.execution_id.in_(cleared_ids))
        )
        await db.execute(
            delete(FactResult).where(FactResult.execution_id.in_(cleared_ids))
        )
        await db.execute(
            update(ExecutionRecord)
            .where(
                tuple_(
                    ExecutionRecord.id, ExecutionRecord.reclaim_count
                ).in_(fenced_pairs),
                ExecutionRecord.status == ExecutionStatus.RUNNING.value,
                ExecutionRecord.claimed_by_worker_id == worker_id,
            )
            .values(
                status=ExecutionStatus.QUEUED.value,
                claimed_by_worker_id=None,
                lease_until=None,
                turns_used=0,
            )
        )
        await db.commit()


def standalone_worker_requires_redis() -> bool:
    """AUDIT-025：独立 Worker 模式是否强制要求 Redis 控制面。

    ``INLINE_WORKER_ENABLED=false`` 即生产独立 Worker 形态：项目 / 环境 / 任务配额
    与 QPS 令牌全部依赖跨进程共享的 Redis 槽位，各 Worker 进程内的本地字典彼此不可见，
    一旦静默降级就会按 ``N × max_concurrency`` 超卖。仅显式配置
    ``WORKER_ALLOW_LOCAL_CONTROL_STORE=true``（单测 / 内存测试基座）时放行。
    """
    if settings.inline_worker_enabled:
        return False
    return not bool(settings.worker_allow_local_control_store)


async def _control_plane_available() -> bool:
    """控制面是否以 Redis 运行；瞬断时主动 ping 一次以刷新连接态。"""
    if control_store.using_redis:
        return True
    return await control_store.ping()


async def claim_batch(
    worker_id: str,
    *,
    stage_filter: str = "ALL",
    limit: int = 1,
    task_ids: list[int] | None = None,
    stats: dict[str, int] | None = None,
) -> list[ClaimedCase]:
    """原子抢占 QUEUED 用例；抢占后立即提交，执行阶段使用项目作用域会话。

    R2 FINAL-18：Redis 控制位预检与并发槽位申请全部移出 ``FOR UPDATE SKIP LOCKED``
    临界区。行锁事务内只做「锁定候选 → 标记 RUNNING → 提交」两条 SQL，持锁时间
    不再受 Redis 抖动影响；槽位申请失败的行在锁外按围栏回滚为 QUEUED。

    ARCH-005 Fix-3：进入行锁前先只读预检项目/环境 Redis 槽位余量，过滤 ``0``
    余量作用域并把锁定行数收敛到 ``min(limit, sum_avail)+1``，消除紧配额下
    ``QUEUED → RUNNING → QUEUED`` 的软抢占写放大；预检遇 Redis 瞬断则保守回退旧路径。

    AUDIT-025：独立 Worker 模式下 Redis 控制面不可达时拒绝认领（fail-closed），
    绝不退化为进程内槽位无限认领；本地 inline 模式与单测基座不受影响。
    """
    if limit <= 0:
        return []
    if standalone_worker_requires_redis() and not await _control_plane_available():
        logger.error(
            "CONTROL_PLANE_UNAVAILABLE 独立 Worker 模式下 Redis 控制面不可用，"
            "拒绝认领 worker=%s（fail-closed，等待编排器 / 重连恢复）",
            worker_id,
        )
        return []
    stage = _stage_for_filter(stage_filter)
    async with open_bypass_session() as db:
        projects = await _eligible_projects(db, stage, task_ids)
        if not projects:
            return []
        env_limits = await _eligible_environments(
            db, [pid for pid, _, _, _, _ in projects]
        )
        env_ids = set(env_limits)

        # ---- AUDIT-024：DB 侧 RUNNING 计数作为三维配额的硬上限兜底 ----
        # Valkey 重启后槽位 ZSET 清空，仅凭 Redis 余量会按满额再认领；项目 / 环境 /
        # 任务三个维度均以 ``limit - db_running`` 封顶，重启窗口内不再超卖。
        task_ids_for_count = list(task_ids or [])
        project_running, env_running, task_running = await _db_running_counts(
            db,
            project_ids=[pid for pid, _, _, _, _ in projects],
            env_ids=sorted(env_ids),
            task_ids=task_ids_for_count,
        )

        # ---- ARCH-005 Fix-3：锁外只读预检槽位余量（零行锁、零无效 RUNNING 写入）----
        # ARCH-008：环境槽位使用每个环境自身的 max_concurrency。
        precheck_degraded = False
        project_avail: dict[int, int] = {}
        filtered_projects: list[tuple[int, str, int, int | None, str | None]] = []
        for pid, pstage, max_conc, did, dcode in projects:
            avail = await control_store.available_concurrency_slots(
                "project", pid, int(max_conc or 1)
            )
            if avail is None:
                precheck_degraded = True
                avail = int(max_conc or 1)
            db_headroom = max(0, int(max_conc or 1) - int(project_running.get(pid, 0)))
            avail = min(avail, db_headroom)
            if avail <= 0:
                continue
            project_avail[pid] = avail
            filtered_projects.append((pid, pstage, max_conc, did, dcode))
        if not filtered_projects:
            return []
        projects = filtered_projects
        project_ids = [pid for pid, _, _, _, _ in projects]
        domain_by_project = {pid: did for pid, _, _, did, _ in projects}
        code_by_project = {pid: code for pid, _, _, _, code in projects}
        env_avail: dict[int, int] = {}
        if env_ids:
            available_env_ids: set[int] = set()
            for env_id in env_ids:
                env_limit = int(env_limits.get(env_id, settings.environment_concurrency_limit))
                avail = await control_store.available_concurrency_slots(
                    "environment", env_id, env_limit
                )
                if avail is None:
                    precheck_degraded = True
                    avail = env_limit
                avail = min(avail, max(0, env_limit - int(env_running.get(env_id, 0))))
                if avail > 0:
                    available_env_ids.add(env_id)
                    env_avail[env_id] = avail
            env_ids = available_env_ids

        filters = [
            ExecutionRecord.status == ExecutionStatus.QUEUED.value,
            ExecutionRecord.project_id.in_(project_ids),
            # P1-03：自动重试退避，未到 not_before 的行不可认领
            or_(
                ExecutionRecord.not_before.is_(None),
                ExecutionRecord.not_before <= now(),
            ),
            # P1-01：只抢占「任务仍在运行且未带终止意图」的用例；调试执行（task_id 为空）不受限。
            or_(
                ExecutionRecord.task_id.is_(None),
                exists().where(
                    BatchTask.id == ExecutionRecord.task_id,
                    BatchTask.status == TaskStatus.RUNNING.value,
                    or_(
                        BatchTask.control_state.is_(None),
                        BatchTask.control_state.not_in(
                            [ControlState.ABORTING.value, ControlState.ABORTED.value]
                        ),
                    ),
                ),
            ),
        ]
        if stage != "ALL":
            filters.append(ExecutionRecord.project_stage == stage)
        if task_ids:
            filters.append(ExecutionRecord.task_id.in_(task_ids))
        if env_ids:
            filters.append(
                (ExecutionRecord.environment_id.is_(None))
                | (ExecutionRecord.environment_id.in_(env_ids))
            )
        else:
            filters.append(ExecutionRecord.environment_id.is_(None))

        # 按项目 + 环境公平抢占：每个活跃项目的每个环境按行号轮询取候选，
        # 再按各环境当前可用余量截断，避免低并发环境造成队头阻塞与写放大。
        if not env_limits:
            # 纯无环境队列：保持历史公式，避免改变既有单机/调试语义。
            if precheck_degraded:
                per_project_cap = max(2, limit)
                scan_limit = max(limit * 4, 8)
            else:
                total_avail = max(1, sum(project_avail.values()))
                per_project_cap = max(
                    1, min(limit, max(project_avail.values(), default=1))
                )
                scan_limit = min(limit, total_avail) + 1
            env_budget = None
        elif precheck_degraded:
            per_project_cap = max(2, limit * max(1, len(env_limits)))
            scan_limit = max(limit * 4, 8)
            env_budget = dict(env_limits)
        else:
            total_project_avail = max(1, sum(project_avail.values()))
            total_env_avail = sum(env_avail.values())
            effective_avail = min(total_project_avail, total_env_avail + limit)
            per_project_cap = max(1, min(limit * 4, effective_avail + 1))
            scan_limit = min(limit, effective_avail) + 1
            env_budget = dict(env_avail)
        candidates = await _claim_candidates(
            db,
            filters,
            project_ids,
            per_project_cap=per_project_cap,
            scan_limit=scan_limit,
            env_budget=env_budget,
            rotation_key=f"worker:{worker_id}",
        )
        if not candidates:
            return []
        row_task_ids = {item[2] for item in candidates if item[2] is not None}

        task_limits: dict[int, int] = {}
        task_self_check: dict[int, bool] = {}
        if row_task_ids:
            rows_limits = (
                await db.execute(
                    select(BatchTask.id, BatchTask.concurrency, BatchTask.enable_self_check).where(
                        BatchTask.id.in_(row_task_ids)
                    )
                )
            ).all()
            task_limits = {int(tid): int(conc or 0) for tid, conc, _ in rows_limits}
            task_self_check = {int(tid): bool(flag) for tid, _, flag in rows_limits}
            # AUDIT-024：任务维度同样以 DB RUNNING 计数兜底（此前仅有 Redis 槽位）
            _, _, task_running = await _db_running_counts(
                db, project_ids=[], env_ids=[], task_ids=sorted(row_task_ids)
            )
            # 任务级并发预检：候选必须在进入行锁前按任务剩余余量裁剪，避免任务并发已满时
            # 仍把多余 QUEUED 行软抢占为 RUNNING 再回滚，导致界面瞬时看到超过并发上限的
            # 执行中记录（以及每次轮询重复写放大）。
            task_remaining = {
                tid: max(0, int(limit_) - int(task_running.get(tid, 0)))
                for tid, limit_ in task_limits.items()
            }
            budgeted_candidates: list[tuple[int, int, int | None, int | None]] = []
            used_by_task: dict[int, int] = {}
            for item in candidates:
                task_id = item[2]
                if task_id is not None and int(task_limits.get(task_id, 0)) > 0:
                    remaining = int(task_remaining.get(task_id, 0))
                    if used_by_task.get(task_id, 0) >= remaining:
                        continue
                    used_by_task[task_id] = used_by_task.get(task_id, 0) + 1
                budgeted_candidates.append(item)
            candidates = budgeted_candidates
            if not candidates:
                return []

    # ---- 锁外：批量预检控制位（Redis IO 不进入行锁临界区）----
    aborting_tasks = await _prefetch_aborting_tasks(row_task_ids)
    eligible_ids = [
        exec_id
        for exec_id, _, task_id, _ in candidates
        if task_id not in aborting_tasks
    ]
    if not eligible_ids:
        return []

    # ---- 临界区：锁定候选并立即标记 RUNNING（软抢占），随后提交释放行锁 ----
    async with open_bypass_session() as db:
        rows = (
            await db.execute(
                select(
                    ExecutionRecord.id,
                    ExecutionRecord.project_id,
                    ExecutionRecord.task_id,
                    ExecutionRecord.case_id,
                    ExecutionRecord.case_version,
                    ExecutionRecord.environment_id,
                    ExecutionRecord.attempt_no,
                    ExecutionRecord.source,
                    ExecutionRecord.project_stage,
                    ExecutionRecord.reclaim_count,
                )
                .where(
                    ExecutionRecord.id.in_(eligible_ids),
                    ExecutionRecord.status == ExecutionStatus.QUEUED.value,
                )
                .order_by(ExecutionRecord.id.asc())
                .with_for_update(skip_locked=True)
            )
        ).all()
        if not rows:
            return []
        locked_ids = [int(row.id) for row in rows]
        lease_until = now() + timedelta(seconds=max(5, settings.case_lease_seconds))
        await db.execute(
            update(ExecutionRecord)
            .where(
                ExecutionRecord.id.in_(locked_ids),
                ExecutionRecord.status == ExecutionStatus.QUEUED.value,
            )
            .values(
                status=ExecutionStatus.RUNNING.value,
                claimed_by_worker_id=worker_id,
                lease_until=lease_until,
                started_at=now(),
            )
        )
        await db.commit()

    # FOR UPDATE 查询为了稳定加锁使用了 id 顺序；这里按窗口函数的跨项目/环境
    # 轮询顺序重排，保证单批 limit 不会再次退化为「先到项目/环境吃满」。
    poll_order = {
        exec_id: index for index, (exec_id, _, _, _) in enumerate(candidates)
    }
    rows.sort(key=lambda row: poll_order.get(int(row.id), len(poll_order)))

    # ---- 锁外：申请 Redis 并发槽位；失败或超出 limit 的行回滚为 QUEUED ----
    # AUDIT-024：DB RUNNING 计数在本批行标记 RUNNING 之前取得；逐行按三个维度扣减
    # 「DB 余量」，任一维度耗尽即释放该行——即便 Valkey 刚重启、ZSET 为空也不会超卖。
    claimed: list[ClaimedCase] = []
    acquired_slots: list[tuple[str, int, str]] = []
    released_ids: list[int] = []
    project_budget = {
        pid: max(0, int(max_conc) - int(project_running.get(pid, 0)))
        for pid, _, max_conc, _, _ in projects
    }
    env_budget = {
        env_id: max(0, int(limit_) - int(env_running.get(env_id, 0)))
        for env_id, limit_ in env_limits.items()
    }
    task_budget = {
        tid: max(0, int(limit_) - int(task_running.get(tid, 0)))
        for tid, limit_ in task_limits.items()
    }
    for row in rows:
        exec_id = int(row.id)
        if len(claimed) >= limit:
            released_ids.append(exec_id)
            continue
        pid = int(row.project_id)
        env_id = int(row.environment_id) if row.environment_id is not None else None
        task_id = int(row.task_id) if row.task_id is not None else None
        if task_id in aborting_tasks:
            released_ids.append(exec_id)
            continue
        project_limit = next(
            (max_conc for p, _, max_conc, _, _ in projects if p == pid), 1
        )
        task_limit = int(task_limits.get(task_id, 0)) if task_id is not None else 0
        env_limit = (
            int(env_limits.get(env_id, settings.environment_concurrency_limit))
            if env_id is not None
            else settings.environment_concurrency_limit
        )
        if project_budget.get(pid, 0) <= 0:
            released_ids.append(exec_id)
            continue
        if env_id is not None and env_budget.get(env_id, 0) <= 0:
            released_ids.append(exec_id)
            continue
        if task_id is not None and task_limit > 0 and task_budget.get(task_id, 0) <= 0:
            released_ids.append(exec_id)
            continue
        holder = f"{worker_id}:{exec_id}"
        if not await control_store.acquire_concurrency_slot(
            "project",
            pid,
            project_limit,
            settings.concurrency_slot_ttl_seconds,
            holder,
        ):
            released_ids.append(exec_id)
            continue
        acquired_slots.append(("project", pid, holder))
        project_budget[pid] = int(project_budget.get(pid, 0)) - 1
        if env_id is not None and not await control_store.acquire_concurrency_slot(
            "environment",
            env_id,
            env_limit,
            settings.concurrency_slot_ttl_seconds,
            holder,
        ):
            await _release_holder_slots(acquired_slots, holder)
            project_budget[pid] += 1
            released_ids.append(exec_id)
            continue
        if env_id is not None:
            acquired_slots.append(("environment", env_id, holder))
            env_budget[env_id] = int(env_budget.get(env_id, 0)) - 1
        if (
            task_id is not None
            and task_limit > 0
            and not await control_store.acquire_concurrency_slot(
                "task",
                task_id,
                task_limit,
                settings.concurrency_slot_ttl_seconds,
                holder,
            )
        ):
            await _release_holder_slots(acquired_slots, holder)
            project_budget[pid] += 1
            if env_id is not None:
                env_budget[env_id] += 1
            released_ids.append(exec_id)
            continue
        if task_id is not None and task_limit > 0:
            acquired_slots.append(("task", task_id, holder))
            task_budget[task_id] = int(task_budget.get(task_id, 0)) - 1
        claimed.append(
            ClaimedCase(
                id=exec_id,
                project_id=pid,
                task_id=task_id,
                case_id=int(row.case_id),
                case_version=int(row.case_version),
                environment_id=env_id,
                attempt_no=int(row.attempt_no or 1),
                source=str(row.source or ExecutionSource.BATCH.value),
                project_stage=str(row.project_stage) if row.project_stage else None,
                domain_id=domain_by_project.get(pid),
                domain_code=code_by_project.get(pid),
                project_limit=project_limit,
                environment_limit=env_limit,
                task_limit=task_limit,
                reclaim_count=int(row.reclaim_count or 0),
                enable_self_check=task_self_check.get(task_id, False)
                if task_id is not None
                else False,
            )
        )

    if released_ids:
        try:
            await _release_claims(released_ids, worker_id)
        except Exception:
            # 回滚失败：行仍带本 Worker 租约，由 reclaim_orphans 按租约过期回收。
            logger.exception("释放未执行抢占行失败 worker=%s ids=%s", worker_id, released_ids)

    if stats is not None:
        stats["claim_success_total"] = stats.get("claim_success_total", 0) + len(claimed)
        stats["claim_rollback_total"] = (
            stats.get("claim_rollback_total", 0) + len(released_ids)
        )

    for item in claimed:
        logger.info(
            "Worker 抢占用例 worker=%s exec=%s project=%s case=%s",
            worker_id,
            item.id,
            item.project_id,
            item.case_id,
        )
    return claimed


async def renew_lease(
    execution_id: int, worker_id: str, reclaim_count: int
) -> bool:
    """续租用例级执行行（ARCH-005 Fix-2 跨代际围栏）。

    除 ``(worker_id, status=RUNNING)`` 外强制校验 ``reclaim_count``：同一 Worker ID
    假死恢复或容器重启后重新领取同一行时，旧代际协程的续租必须失败（返回 False），
    从根源阻断旧协程误续新代际租约与脑裂写回。
    """
    async with open_bypass_session() as db:
        result = await db.execute(
            update(ExecutionRecord)
            .where(
                ExecutionRecord.id == execution_id,
                ExecutionRecord.status == ExecutionStatus.RUNNING.value,
                ExecutionRecord.claimed_by_worker_id == worker_id,
                ExecutionRecord.reclaim_count == int(reclaim_count),
            )
            .values(
                lease_until=now()
                + timedelta(seconds=max(5, settings.case_lease_seconds))
            )
        )
        await db.commit()
        return bool(result.rowcount)


async def renew_leases_batch(
    worker_id: str, items: list[tuple[int, int]], *, busy: set[int] | None = None
) -> set[int]:
    """Worker 级批量续租（ARCH-008 §3.3）。

    单条 SQL 按 ``(id, reclaim_count)`` 围栏批量更新本 Worker 全部在途用例的
    ``lease_until``，并返回实际续租成功的执行 id 集合。未命中的 id 表示租约
    已被回收 / 任务已终止 / 代际已变化，调用方必须立即取消对应在途协程，
    保留与单条 :func:`renew_lease` 100% 一致的 fencing 语义。

    AUDIT-006：先 ``SELECT id ... FOR UPDATE SKIP LOCKED`` 筛出当前未被其他事务
    锁定的在途行，再只对筛出的 id 批量 UPDATE。单条慢锁（如另一事务正持有某行）
    不再把同 Worker 其余在途用例的租约一起拖死。调用方传入 ``busy`` 集合时，
    「围栏仍匹配但本轮因行锁被跳过」的 id 会被收集进去——这类行租约并未丢失，
    不应据此取消在途执行；未续租且不在 ``busy`` 中的 id 才是真正的围栏失配。
    """
    if not items:
        return set()
    pairs = [(int(exec_id), int(reclaim)) for exec_id, reclaim in items]
    fence = (
        tuple_(ExecutionRecord.id, ExecutionRecord.reclaim_count).in_(pairs),
        ExecutionRecord.status == ExecutionStatus.RUNNING.value,
        ExecutionRecord.claimed_by_worker_id == worker_id,
    )
    renewed: set[int] = set()
    async with open_bypass_session() as db:
        lockable_ids = [
            int(item)
            for item in (
                await db.execute(
                    select(ExecutionRecord.id)
                    .where(*fence)
                    .order_by(ExecutionRecord.id.asc())
                    .with_for_update(skip_locked=True)
                )
            ).scalars().all()
        ]
        if lockable_ids:
            result = await db.execute(
                update(ExecutionRecord)
                .where(ExecutionRecord.id.in_(lockable_ids), *fence)
                .values(
                    lease_until=now()
                    + timedelta(seconds=max(5, settings.case_lease_seconds))
                )
                .returning(ExecutionRecord.id)
            )
            renewed = {int(row[0]) for row in result.all()}
        if busy is not None:
            unresolved = {exec_id for exec_id, _ in pairs} - renewed
            if unresolved:
                still_fenced = await db.execute(
                    select(ExecutionRecord.id).where(
                        ExecutionRecord.id.in_(unresolved), *fence
                    )
                )
                busy.update(int(item) for item in still_fenced.scalars().all())
        await db.commit()
        return renewed


async def release_slots(claim: ClaimedCase, worker_id: str) -> None:
    holder = f"{worker_id}:{claim.id}"
    await control_store.release_concurrency_slot(
        "project", claim.project_id, holder
    )
    if claim.environment_id is not None:
        await control_store.release_concurrency_slot(
            "environment", claim.environment_id, holder
        )
    if claim.task_id is not None and claim.task_limit > 0:
        await control_store.release_concurrency_slot(
            "task", claim.task_id, holder
        )


def _fence_filter(claim: ClaimedCase | None, worker_id: str | None):
    """用例级围栏条件：只允许当前持有者（且未被回收重排）的 Worker 改写状态。"""
    if claim is None or worker_id is None:
        return true()
    return and_(
        ExecutionRecord.claimed_by_worker_id == worker_id,
        ExecutionRecord.reclaim_count == int(claim.reclaim_count or 0),
    )


async def _mark_execution_error(
    execution_id: int,
    *,
    kind: str,
    message: str,
    claim: ClaimedCase | None = None,
    worker_id: str | None = None,
    allow_aborted: bool = False,
) -> bool:
    """按围栏把在途执行收口为 ERROR。

    ``allow_aborted=True`` 仅用于硬超时收口（AUDIT-006）：取消执行协程与落
    ERROR 终态不再同事务，期间行可能已被写成 ABORTED，需允许 ABORTED -> ERROR。
    """
    safe_message = redact_secrets(message, current_secret_values_var.get())
    statuses = list(ACTIVE_EXEC_STATUSES)
    if allow_aborted:
        statuses.append(ExecutionStatus.ABORTED.value)
    async with open_bypass_session() as db:
        result = await db.execute(
            update(ExecutionRecord)
            .where(
                ExecutionRecord.id == execution_id,
                ExecutionRecord.status.in_(statuses),
                _fence_filter(claim, worker_id),
            )
            .values(
                status=ExecutionStatus.ERROR.value,
                # D4-03：与执行器 _mark_error / 调试超时路径同口径——ERROR 终态是
                # 被测失败判定，pass_flag=False 且 termination_status=ERROR，
                # 否则工作台 / 趋势 / 失败摘要按 pass_flag 过滤时该执行会「消失」。
                # 例外：kind="ABORTED"（Worker 进程退出 / 外部取消）是基础设施中断而非
                # 被测 Agent 失败，按 AUDIT-022 口径保持 pass_flag=NULL，不计入失败统计。
                pass_flag=None if kind == "ABORTED" else False,
                termination_status=(
                    None if kind == "ABORTED" else TerminationStatus.ERROR.value
                ),
                error_kind=kind,
                error_message=str(safe_message)[:2000],
                finished_at=now(),
            )
            .returning(
                ExecutionRecord.project_id,
                ExecutionRecord.case_id,
                ExecutionRecord.environment_id,
                ExecutionRecord.source,
            )
        )
        closed = result.first()
        await db.commit()
        if closed is not None:
            await _refresh_stat_after_queue_error(db, closed)
        else:
            logger.warning(
                "STALE_RESULT_DISCARDED exec=%s reason=mark_error_after_fence_loss", execution_id
            )
        return closed is not None


async def _refresh_stat_after_queue_error(db: Any, closed: Any) -> None:
    """D4-03：队列侧收口 ERROR 后同步重算用例执行态读模型（沙盒试跑除外，失败不阻断）。"""
    project_id, case_id, environment_id, source = closed
    if project_id is None or case_id is None:
        return
    if str(source or "") == ExecutionSource.SANDBOX.value:
        return
    try:
        async with db.begin_nested():
            await refresh_case_execution_stat(
                db,
                project_id=int(project_id),
                case_id=int(case_id),
                environment_id=int(environment_id) if environment_id is not None else None,
            )
        await db.commit()
    except Exception:  # 读模型刷新失败不得影响已提交的执行终态
        logger.warning(
            "队列侧 ERROR 收口后刷新用例执行态失败 case=%s", case_id, exc_info=True
        )


async def _mark_hard_timeout(
    execution_id: int,
    claim: ClaimedCase | None = None,
    worker_id: str | None = None,
    *,
    allow_aborted: bool = False,
) -> None:
    await _mark_execution_error(
        execution_id,
        kind="HARD_TIMEOUT",
        message=(
            f"用例执行超过硬超时 {settings.case_hard_timeout_seconds}s，"
            "已保留全部已完成轮次 Trace"
        ),
        claim=claim,
        worker_id=worker_id,
        allow_aborted=allow_aborted,
    )


async def _mark_missing_case(claim: ClaimedCase, worker_id: str) -> None:
    async with open_bypass_session() as db:
        result = await db.execute(
            update(ExecutionRecord)
            .where(ExecutionRecord.id == claim.id, _fence_filter(claim, worker_id))
            .values(
                status=ExecutionStatus.ERROR.value,
                pass_flag=False,
                termination_status=TerminationStatus.ERROR.value,
                error_kind="BUSINESS",
                error_message="用例不存在或已删除",
                finished_at=now(),
            )
            .returning(
                ExecutionRecord.project_id,
                ExecutionRecord.case_id,
                ExecutionRecord.environment_id,
                ExecutionRecord.source,
            )
        )
        closed = result.first()
        await db.commit()
        if closed is not None:
            # C-04：缺失用例终态 ERROR 同样刷新 case_execution_stat 读模型。
            await _refresh_stat_after_queue_error(db, closed)
        else:
            logger.warning(
                "STALE_RESULT_DISCARDED exec=%s reason=missing_case_after_fence_loss",
                claim.id,
            )


class _ExecutionSkipped(Exception):
    """任务在限流等待期间被终止：本次执行跳过，由终止流程收口记录。"""


async def _cached_task_qps_limit(task_id: int) -> float | None:
    """Worker 进程内有界 qps_limit 微缓存（TTL 5s，最多 512 项，ARCH-005 §4.3 域 4）。"""
    ttl = max(0.0, float(settings.worker_micro_cache_ttl_seconds))
    now_mono = time.monotonic()
    entry = _QPS_MICRO_CACHE.get(task_id)
    if entry is not None and entry[1] > now_mono:
        _QPS_MICRO_CACHE.move_to_end(task_id)
        return entry[0]
    async with open_bypass_session() as db:
        value = await db.scalar(
            select(BatchTask.qps_limit).where(BatchTask.id == task_id)
        )
    result = float(value) if value is not None else None
    _QPS_MICRO_CACHE[task_id] = (result, now_mono + ttl)
    _QPS_MICRO_CACHE.move_to_end(task_id)
    while len(_QPS_MICRO_CACHE) > _QPS_MICRO_MAX_ENTRIES:
        _QPS_MICRO_CACHE.popitem(last=False)
    return result


async def _acquire_task_qps_token(task_id: int | None) -> bool:
    """按任务最新 qps_limit 获取令牌（感知运行态 update_runtime_config）。

    拿不到令牌时按 ``1/qps`` 间隔重试，直到成功；任务已终止时返回 False（放弃本次执行）。
    ``qps_limit`` 命中 Worker 进程内 5s 微缓存，运行时调大/调小最多 5 秒内生效。
    """
    if task_id is None:
        return True
    qps_limit = await _cached_task_qps_limit(task_id)
    if not qps_limit or float(qps_limit) <= 0:
        return True
    interval = 1.0 / max(float(qps_limit), 0.001)
    while True:
        if await control_store.acquire_qps_token(task_id, float(qps_limit)):
            return True
        # 限流等待期间任务可能被终止：终止后放弃本次执行，由终止流程收口
        if not await _task_still_active(task_id):
            logger.warning("任务已终止，放弃等待 QPS 令牌 task=%s", task_id)
            return False
        await asyncio.sleep(min(interval, 0.5))


async def _run_claimed_case(
    claim: ClaimedCase,
    worker_id: str,
    stats: dict[str, int] | None = None,
    *,
    cancel_event: asyncio.Event | None = None,
    runner: WorkerRunner | None = None,
) -> None:
    """执行单条已抢占用例（绑定 worker/task/execution 日志上下文）。"""
    with log_context(
        worker_id=worker_id,
        task_id=claim.task_id,
        execution_id=claim.id,
    ):
        await _run_claimed_case_inner(
            claim,
            worker_id,
            stats,
            cancel_event=cancel_event,
            runner=runner,
        )


async def _run_claimed_case_inner(
    claim: ClaimedCase,
    worker_id: str,
    stats: dict[str, int] | None = None,
    *,
    cancel_event: asyncio.Event | None = None,
    runner: WorkerRunner | None = None,
) -> None:
    """执行单条已抢占用例：续租、硬超时、自动重试与终态收口。

    围栏（P0-03）：执行器以 ``(claimed_by_worker_id, reclaim_count)`` 作为 fencing
    token，租约被回收或任务终止后晚到的结果一律丢弃；续租失败或任务带终止意图时
    立即取消在途执行协程（P1-01）。
    """
    from agent_eval.services.engine.scheduler import scheduler

    if stats is not None and int(claim.reclaim_count or 0) > 0:
        stats["reclaim_takeover_total"] = (
            stats.get("reclaim_takeover_total", 0) + 1
        )

    stop_renew = asyncio.Event()
    exec_task: asyncio.Task[int] | None = None
    cancel_reason: str | None = None
    yield_for_slot_loss = asyncio.Event()
    # AUDIT-006：硬超时取消标记——执行器据此跳过 CancelledError 分支的 ABORTED 收口，
    # 终态由本协程在行锁释放后统一落 ERROR(HARD_TIMEOUT)。
    hard_timeout_event = asyncio.Event()

    def _cancel_exec(reason: str) -> None:
        nonlocal cancel_reason
        if cancel_reason is not None:
            return
        if exec_task is not None and exec_task.done():
            # ARCH-008 P1-2：终态已提交 / 执行协程已收口后不得再注入取消，
            # 否则执行器会把晚到的 CancelledError 当作人工终止处理。
            return
        cancel_reason = reason
        logger.warning(
            "取消在途用例执行 exec=%s worker=%s reason=%s", claim.id, worker_id, reason
        )
        if exec_task is not None:
            exec_task.cancel()

    async def _renew_loop() -> None:
        # ARCH-008：数据库租约续期与任务终止态轮询已上移到 WorkerRunner 的
        # 进程级控制面（批量续租 + 去重 task_id 轮询）；这里只保留并发槽位续期，
        # 让 200+ 在途用例的常驻 DB 开销不再随并发线性增长。
        interval = max(1.0, float(settings.case_lease_renew_seconds))
        holder = f"{worker_id}:{claim.id}"
        slot_lost_streak = 0

        async def _renew_scope(scope: str, key: int, limit: int) -> bool:
            renewed = await control_store.renew_concurrency_slot(
                scope,
                key,
                settings.concurrency_slot_ttl_seconds,
                holder,
                raise_on_error=True,
            )
            if not renewed:
                # AUDIT-024：ZSET 成员丢失（Valkey 重启 / flush）时立即按当前配额重借，
                # 不静默丢槽；配额已被其他 Worker 借满时才按 SLOT_LOSS_POLICY 处置。
                logger.warning(
                    "并发槽位成员丢失，立即重借 exec=%s scope=%s:%s",
                    claim.id,
                    scope,
                    key,
                )
                renewed = await control_store.acquire_concurrency_slot(
                    scope,
                    key,
                    limit,
                    settings.concurrency_slot_ttl_seconds,
                    holder,
                    raise_on_error=True,
                )
            return renewed

        while not stop_renew.is_set():
            try:
                await asyncio.wait_for(stop_renew.wait(), timeout=interval)
                return
            except TimeoutError:
                pass
            try:
                # 并发槽位与数据库租约同步续期：长耗时用例不会跑过槽位 TTL；
                # 进程崩溃后成员按 score 过期，由下一次抢占自动剪除。
                # ARCH-005 Fix-4：ControlStoreError 视为瞬断容忍；仅「可达但连续
                # >=3 次丢失槽位」才按 SLOT_LOSS_POLICY 分级处置。
                lost_scopes: list[str] = []
                try:
                    scopes: list[tuple[str, int, int]] = [
                        ("project", claim.project_id, claim.project_limit)
                    ]
                    if claim.environment_id is not None:
                        scopes.append(
                            (
                                "environment",
                                claim.environment_id,
                                claim.environment_limit,
                            )
                        )
                    if claim.task_id is not None and claim.task_limit > 0:
                        scopes.append(("task", claim.task_id, claim.task_limit))
                    for scope, key, scope_limit in scopes:
                        if not await _renew_scope(scope, key, scope_limit):
                            lost_scopes.append(f"{scope}:{key}")
                except ControlStoreError:
                    logger.warning(
                        "并发槽位续期遇 Valkey/Redis 瞬断，保持长耗时用例执行 exec=%s",
                        claim.id,
                    )
                    continue
                if lost_scopes:
                    slot_lost_streak += 1
                    logger.warning(
                        "并发槽位丢失且无法重新获取 exec=%s scopes=%s streak=%d",
                        claim.id,
                        ",".join(lost_scopes),
                        slot_lost_streak,
                    )
                    if slot_lost_streak >= 3:
                        if stats is not None:
                            stats["slot_loss_events"] = (
                                stats.get("slot_loss_events", 0) + 1
                            )
                        policy = settings.normalized_slot_loss_policy
                        logger.error(
                            "CONCURRENCY_SLOT_LOST exec=%s worker=%s policy=%s "
                            "scopes=%s streak=%d",
                            claim.id,
                            worker_id,
                            policy,
                            ",".join(lost_scopes),
                            slot_lost_streak,
                        )
                        if policy == "YIELD":
                            # 严格限流：取消在途协程并让主流程按围栏安全让回 QUEUED。
                            # 回滚动作必须由主协程执行，避免 renew 协程被 finally
                            # cancel() 打断到一半造成行永久停留 RUNNING。
                            yield_for_slot_loss.set()
                            _cancel_exec("slot_loss_yield")
                            return
                        slot_lost_streak = 0
                else:
                    slot_lost_streak = 0
            except Exception:
                logger.exception("用例租约续期异常 exec=%s", claim.id)


    renew_task = asyncio.create_task(_renew_loop())
    cancel_event = cancel_event or asyncio.Event()

    async def _cancel_watch() -> None:
        await cancel_event.wait()
        reason = (
            runner.cancel_reason(claim.id) if runner is not None else "task_aborted"
        )
        _cancel_exec(reason)

    cancel_task = asyncio.create_task(_cancel_watch())
    with project_context(
        claim.project_id,
        claim.project_stage,
        False,
        domain_id=claim.domain_id,
        domain_code=claim.domain_code,
    ):
        token = current_project_id_var.set(claim.project_id)
        try:
            snapshot, version = await scheduler._load_case_snapshot(claim.case_id)
            if snapshot is None:
                await _mark_missing_case(claim, worker_id)
            else:
                if not await _acquire_task_qps_token(claim.task_id):
                    raise _ExecutionSkipped("任务已终止，跳过本次执行")
                # 与进程内调度路径对齐：抢占成功后立即广播「用例开始执行」，
                # 批量任务详情页才能先行插入一条 RUNNING 记录并播放执行中动效。
                if claim.task_id is not None:
                    try:
                        await scheduler._publish_case_started(claim.task_id, claim.id)
                    except Exception:
                        logger.debug(
                            "队列执行开始事件推送失败 exec=%s", claim.id, exc_info=True
                        )
                executor = CaseExecutor()
                exec_task = asyncio.create_task(
                    executor.execute(
                        execution_id=claim.id,
                        case_id=claim.case_id,
                        case_version=version or claim.case_version,
                        snapshot=snapshot,
                        task_id=claim.task_id,
                        source=claim.source,
                        environment_id=claim.environment_id,
                        attempt_no=claim.attempt_no,
                        claimed_worker_id=worker_id,
                        expected_reclaim_count=claim.reclaim_count,
                        # P1-03：任务级自检开关在队列路径同样生效
                        enable_self_check=claim.enable_self_check,
                        # R2-P2-1：区分 slot-loss 让回与真实终止，避免执行器
                        # 抢先写 ABORTED 导致回滚 QUEUED 失效。
                        yield_event=yield_for_slot_loss,
                        # AUDIT-006：硬超时取消不写 ABORTED，由队列统一落 ERROR。
                        timeout_event=hard_timeout_event,
                    )
                )
                if cancel_reason is not None:
                    # 抢占到创建执行协程之间已收到终止/续租失败信号：立即取消。
                    exec_task.cancel()
                done, _ = await asyncio.wait(
                    {exec_task},
                    timeout=max(1, int(settings.case_hard_timeout_seconds)),
                )
                if not done:
                    logger.error(
                        "用例硬超时 exec=%s timeout=%ss",
                        claim.id,
                        settings.case_hard_timeout_seconds,
                    )
                    # AUDIT-006：先取消执行协程并短超时等待其收口，让执行器持有的
                    # PG 行锁随 session 回滚释放，再落 ERROR(HARD_TIMEOUT) 终态；
                    # 旧顺序「先 UPDATE 同一行再 cancel」会被该行锁永久阻塞。
                    # 仅吞掉对子任务 exec_task 取消产生的 CancelledError；
                    # 外层协程被取消时 wait_for 抛出的 CancelledError 原样上抛。
                    hard_timeout_event.set()
                    exec_task.cancel()
                    try:
                        await asyncio.wait_for(
                            asyncio.gather(exec_task, return_exceptions=True),
                            timeout=_HARD_TIMEOUT_CANCEL_GRACE_SECONDS,
                        )
                    except TimeoutError:
                        logger.warning(
                            "硬超时取消后执行协程未在 %ss 内收口，交由 lock_timeout 兜底 exec=%s",
                            _HARD_TIMEOUT_CANCEL_GRACE_SECONDS,
                            claim.id,
                        )
                    # CancelledError 分支可能已写 ABORTED；硬超时语义必须最终是 ERROR。
                    await _mark_hard_timeout(claim.id, claim, worker_id, allow_aborted=True)
                elif exec_task.cancelled():
                    # 续租失败 / 任务终止 / 槽位丢失让出触发的主动取消：执行行已由
                    # 回收方或终止方收口；槽位丢失让出需要主流程按围栏回滚为 QUEUED。
                    if yield_for_slot_loss.is_set():
                        try:
                            await _release_claims([claim.id], worker_id)
                        except Exception:
                            logger.exception(
                                "槽位丢失让出后回滚占位行失败 exec=%s", claim.id
                            )
                    logger.warning(
                        "用例执行已被取消 exec=%s reason=%s", claim.id, cancel_reason
                    )
                else:
                    exc = exec_task.exception()
                    if exc is not None:
                        logger.exception("用例执行任务异常 exec=%s", claim.id, exc_info=exc)
                        await _mark_execution_error(
                            claim.id,
                            kind="BUSINESS",
                            message=f"{type(exc).__name__}: {exc}",
                            claim=claim,
                            worker_id=worker_id,
                        )
        except _ExecutionSkipped as skipped:
            logger.info("跳过用例执行 exec=%s task=%s: %s", claim.id, claim.task_id, skipped)
        except asyncio.CancelledError:
            # 进程退出/外部取消：尽力把占位收口为 ERROR（围栏内），避免永久 RUNNING。
            await _mark_execution_error(
                claim.id,
                kind="ABORTED",
                message="Worker 进程取消在途用例",
                claim=claim,
                worker_id=worker_id,
            )
            raise
        except Exception as exc:
            logger.exception("用例执行异常 exec=%s", claim.id)
            await _mark_execution_error(
                claim.id,
                kind="BUSINESS",
                message=f"{type(exc).__name__}: {exc}",
                claim=claim,
                worker_id=worker_id,
            )
        finally:
            stop_renew.set()
            renew_task.cancel()
            cancel_task.cancel()
            await asyncio.gather(
                renew_task, cancel_task, return_exceptions=True
            )
            await release_slots(claim, worker_id)
            # 队列模式下每个用例收口后主动广播一次进度：此前只有整批 finalize 时
            # 才推送任务快照，导致运行期用例状态/进度条长时间不更新（无「执行中」
            # 动效），只能等批次结束一次性刷新。放在 retry 入队与 finalize 之前，
            # 指标按当前终态计算，避免重试占位行把已完成为数拉低。
            if claim.task_id is not None:
                try:
                    await scheduler._publish_progress(
                        claim.task_id, claim.id, claim.case_id, claim.case_version
                    )
                except Exception:
                    logger.debug(
                        "队列执行进度事件推送失败 exec=%s", claim.id, exc_info=True
                    )
            current_project_id_var.reset(token)

    try:
        await enqueue_retry_if_needed(claim)
    except Exception:
        logger.exception("自动重试入队失败 exec=%s", claim.id)
    try:
        await complete_retry_request(claim.task_id, claim.case_id, claim.id)
    except Exception:
        logger.exception("重试请求收口失败 exec=%s", claim.id)
    if claim.task_id is not None:
        try:
            await finalize_task(claim.task_id)
        except Exception:
            logger.exception("批次原子收口失败 task=%s", claim.task_id)


# ---------------------------------------------------------------------- #
# 批次原子收口与孤儿回收
# ---------------------------------------------------------------------- #
async def abort_queued(task_id: int) -> int:
    """终止流程：把尚未被抢占的 QUEUED 行收口为 ABORTED。"""
    async with open_bypass_session() as db:
        result = await db.execute(
            update(ExecutionRecord)
            .where(
                ExecutionRecord.task_id == task_id,
                ExecutionRecord.status == ExecutionStatus.QUEUED.value,
            )
            .values(
                status=ExecutionStatus.ABORTED.value,
                error_message="任务终止，排队用例未执行",
                finished_at=now(),
            )
        )
        await db.commit()
        await abort_retry_requests(task_id)
        return int(result.rowcount or 0)


async def _case_retry_origin_status(
    db: AsyncSession, task_id: int
) -> str | None:
    """返回该任务最近一条单用例重试请求记录的「重试前任务状态」。"""
    return await db.scalar(
        select(CaseRetryRequest.origin_task_status)
        .where(
            CaseRetryRequest.task_id == task_id,
            CaseRetryRequest.origin_task_status.is_not(None),
        )
        .order_by(CaseRetryRequest.id.desc())
        .limit(1)
    )


async def _unfinished_case_count(db: AsyncSession, task: BatchTask) -> int:
    """按「每用例最新一次执行」统计仍未有最终判定的用例数（与内联路径同口径）。"""
    latest = {
        int(record.case_id): str(record.status)
        for record in await latest_executions(db, task.id)
    }
    return sum(
        1
        for raw in (task.case_ids or [])
        if int(raw) not in latest or latest[int(raw)] in EXECUTION_UNFINISHED_STATUSES
    )


async def _publish_task_status(db: AsyncSession, task: BatchTask) -> None:
    """事件发布使用非 bypass 会话，必须显式带项目上下文，否则 RLS 读不到任务。"""
    from agent_eval.services.engine.scheduler import scheduler

    task_domain_id = await db.scalar(
        select(Project.domain_id).where(Project.id == task.project_id)
    )
    task_domain_code = await db.scalar(
        select(AgentDomain.code)
        .join(Project, Project.domain_id == AgentDomain.id)
        .where(Project.id == task.project_id)
    )
    with project_context(
        task.project_id,
        None,
        False,
        domain_id=task_domain_id,
        domain_code=task_domain_code,
    ):
        await scheduler._publish_status(task)


async def _pending_retry_request_exists(db: AsyncSession, task_id: int) -> bool:
    """D1-03：任务下是否仍有 QUEUED / RUNNING 的单用例重试请求（尚未提升或执行中）。"""
    found = await db.scalar(
        select(CaseRetryRequest.id)
        .where(
            CaseRetryRequest.task_id == task_id,
            CaseRetryRequest.status.in_(["QUEUED", "RUNNING"]),
        )
        .limit(1)
    )
    return found is not None


async def _reopen_if_active_rows(task_id: int) -> bool:
    """COMPLETED 任务若仍有活跃重试行（QUEUED/RUNNING/PENDING），收敛回 RUNNING。

    R2 FINAL-17 的最后一道闸：``finalize_task`` 收口提交后、派生下一轮前，
    另一 Worker 可能刚好为 ERROR 用例补入重试行；此时不得派生下一轮。
    返回 ``True`` 表示已收敛回 RUNNING，调用方必须跳过后续动作。
    """
    async with open_bypass_session() as db:
        task = await _locked_task(db, task_id)
        if task is None or str(task.status) != TaskStatus.COMPLETED.value:
            return False
        # M-06：持任务行锁期间先读控制面终止意图；ABORTING/ABORTED 一律不得复活，
        # 否则会把并发 abort 的终止意图覆盖回 RUNNING，Worker 继续执行。
        control_state = await control_store.get_state(task_id)
        if control_state in {
            ControlState.ABORTING.value,
            ControlState.ABORTED.value,
        } or str(task.control_state) in {
            ControlState.ABORTING.value,
            ControlState.ABORTED.value,
        }:
            logger.warning(
                "任务已带终止意图，跳过复活 task=%s control=%s",
                task_id,
                control_state,
            )
            return False
        remaining = await db.scalar(
            select(func.count(ExecutionRecord.id)).where(
                ExecutionRecord.task_id == task_id,
                ExecutionRecord.status.in_(ACTIVE_EXEC_STATUSES),
            )
        )
        if int(remaining or 0) == 0:
            return False
        task.status = TaskStatus.RUNNING.value
        task.control_state = ControlState.RUNNING.value
        task.finished_at = None
        task.error_message = None
        await db.commit()
    await control_store.set_state(task_id, ControlState.RUNNING.value)
    logger.warning("任务收口后仍出现活跃重试行，已收敛回 RUNNING task=%s", task_id)
    return True


async def finalize_task(task_id: int) -> str | None:
    """最后一条用例完成后原子推进 batch_task 终态（行锁 + 无活跃行）。

    与内联路径共享 ``resolve_case_retry_outcome``：若仍有未完成用例（如对
    ABORTED 任务只重试了其中 1 条），保留重试触发前的任务终态，禁止伪造
    COMPLETED 锁死「续做/重试失败」按钮或误派生下一轮。
    """
    from agent_eval.services.engine.scheduler import scheduler
    from agent_eval.services.engine.state_machine import resolve_case_retry_outcome

    # R4-A05：控制面状态必须在任务行锁临界区内读取，与 request_task_start 的
    # 行锁内重建 RUNNING / 控制面切换原子互斥；否则延迟 finalize 会用锁外预读的
    # 旧 ABORTED 覆盖已成功 resume 的新 QUEUED 执行。
    async with open_bypass_session() as db:
        task = await _locked_task(db, task_id)
        if task is None or not task_is_run(task):
            return None
        state = await control_store.get_state(task_id)
        if str(task.status) != TaskStatus.RUNNING.value:
            if (
                str(task.status) == TaskStatus.COMPLETED.value
                and state not in {ControlState.ABORTING.value, ControlState.ABORTED.value}
                and str(task.control_state) != ControlState.ABORTING.value
                and await _pending_retry_request_exists(db, task_id)
            ):
                # D1-03 兜底：任务已收口但仍残留排队重试请求（历史窗口 / 进程异常），
                # 收敛回 RUNNING 等待 Worker 提升，避免请求永久滞留且重新提交被唯一索引拒绝。
                # 持行锁期间条件同步 Redis，避免释放行锁后覆盖并发 abort 终态。
                task.status = TaskStatus.RUNNING.value
                task.control_state = ControlState.RUNNING.value
                task.finished_at = None
                task.error_message = None
                previous_state = await control_store.get_state(task_id)
                transitioned = await control_store.transition(
                    task_id,
                    ControlState.RUNNING.value,
                    expected={None, "RUNNING", "FINISHED", "FAILED", "ABORTED"},
                )
                try:
                    await db.commit()
                except Exception:
                    await db.rollback()
                    if transitioned and previous_state != ControlState.RUNNING.value:
                        try:
                            if previous_state is None:
                                await control_store.clear_if_state(
                                    task_id, expected=ControlState.RUNNING.value
                                )
                            else:
                                await control_store.transition(
                                    task_id,
                                    previous_state,
                                    expected={ControlState.RUNNING.value},
                                )
                        except Exception:
                            logger.warning(
                                "重开 RUNNING DB 提交失败后恢复控制面失败 task=%s",
                                task_id,
                                exc_info=True,
                            )
                    raise
                logger.warning("任务收口后仍有排队重试请求，已收敛回 RUNNING task=%s", task_id)
                return TaskStatus.RUNNING.value
            if str(task.status) == TaskStatus.ABORTED.value:
                # P1-01：终止时快照的指标可能早于最后一条在途执行的收口；
                # 活跃执行归零后补算一次最终汇总，保证任务汇总与执行明细一致。
                remaining = await db.scalar(
                    select(func.count(ExecutionRecord.id)).where(
                        ExecutionRecord.task_id == task_id,
                        ExecutionRecord.status.in_(ACTIVE_EXEC_STATUSES),
                    )
                )
                if int(remaining or 0) == 0:
                    # AUDIT-027：终止 N 条在途用例会触发 N 次 finalize_task。只有在
                    # 「终止快照之后仍有执行收口」时才补算汇总；补算后把 finished_at
                    # 推进到本次收口时刻，后续重复调用发现无新收口即直接返回，
                    # 不再全表重算。终态通知另由确定性 event_uid 幂等去重兜底。
                    changed_since_snapshot = (
                        task.finished_at is None
                        or int(
                            await db.scalar(
                                select(func.count(ExecutionRecord.id)).where(
                                    ExecutionRecord.task_id == task_id,
                                    ExecutionRecord.finished_at > task.finished_at,
                                )
                            )
                            or 0
                        )
                        > 0
                    )
                    if changed_since_snapshot:
                        metrics = await compute_task_metrics(db, task)
                        apply_metrics_to_task(task, metrics)
                        task.finished_at = now()
                        await db.commit()
                        from agent_eval.services.engine.scheduler import (
                            emit_task_terminal_notification,
                        )

                        await emit_task_terminal_notification(task, metrics)
                        await _publish_task_status(db, task)
                    else:
                        await db.commit()
            return str(task.status)
        aborted = (
            state in {ControlState.ABORTING.value, ControlState.ABORTED.value}
            or str(task.control_state) == ControlState.ABORTING.value
        )
        if aborted:
            await db.execute(
                update(ExecutionRecord)
                .where(
                    ExecutionRecord.task_id == task_id,
                    ExecutionRecord.status == ExecutionStatus.QUEUED.value,
                )
                .values(
                    status=ExecutionStatus.ABORTED.value,
                    error_message="任务终止，排队用例未执行",
                    finished_at=now(),
                )
            )
        remaining = await db.scalar(
            select(func.count(ExecutionRecord.id)).where(
                ExecutionRecord.task_id == task_id,
                ExecutionRecord.status.in_(ACTIVE_EXEC_STATUSES),
            )
        )
        if int(remaining or 0) > 0:
            await db.commit()
            if aborted:
                await abort_retry_requests(task_id)
            return None
        if not aborted and await _pending_retry_request_exists(db, task_id):
            # D1-03：仍有 QUEUED / RUNNING 的单用例重试请求（Worker 饱和时 promote 会被
            # 推迟），此时收口 COMPLETED 会让 promote_retry_requests（仅接受 RUNNING 任务）
            # 永远无法提升它，且 ux_case_retry_active 会拒绝任何重新提交。保持 RUNNING 等待。
            await db.commit()
            return None

        unfinished_cases = 0
        if aborted:
            task.status = TaskStatus.ABORTED.value
            task.control_state = ControlState.ABORTED.value
            task.error_message = None
        else:
            unfinished_cases = await _unfinished_case_count(db, task)
            previous_status = await _case_retry_origin_status(db, task_id)
            if unfinished_cases > 0 or previous_status is not None:
                task.status, task.control_state = resolve_case_retry_outcome(
                    aborted=False,
                    unfinished_cases=unfinished_cases,
                    previous_status=previous_status,
                )
            else:
                task.status = TaskStatus.COMPLETED.value
                task.control_state = ControlState.FINISHED.value
            task.error_message = (
                "单用例重试后仍有未完成用例，请继续执行"
                if unfinished_cases > 0
                else None
            )
        task.finished_at = now()
        metrics = await compute_task_metrics(db, task)
        apply_metrics_to_task(task, metrics)
        # A3-06 / R1-09：在持有 BatchTask FOR UPDATE 行锁期间条件迁移 Redis 控制面，
        # 避免释放行锁后再写 Redis 覆盖并发 request_task_start(resume / retry_failed)。
        # 非 ABORTED 终态排除 ABORTING 与 ABORTED，保留并发终止意图。
        final_control_state = str(task.control_state)
        if final_control_state == ControlState.ABORTED.value:
            allowed_states: set[str | None] = {
                None,
                "RUNNING",
                "ABORTING",
                "ABORTED",
                "FINISHED",
                "FAILED",
            }
        else:
            allowed_states = {None, "RUNNING", "FINISHED", "FAILED"}
        previous_state = await control_store.get_state(task_id)
        transitioned = await control_store.transition(
            task_id,
            final_control_state,
            expected=allowed_states,
        )
        if not transitioned:
            logger.warning(
                "控制面终态条件迁移未生效（保留并发控制状态） task=%s target=%s current=%s",
                task_id,
                final_control_state,
                await control_store.get_state(task_id),
            )
        try:
            await db.commit()
        except Exception:
            await db.rollback()
            if transitioned and previous_state != final_control_state:
                try:
                    if final_control_state == ControlState.ABORTED.value:
                        # R1-09：ABORTED 提交失败绝不回退为旧 RUNNING；若原态为 ABORTING 则恢复 ABORTING。
                        if previous_state == ControlState.ABORTING.value:
                            await control_store.transition(
                                task_id,
                                ControlState.ABORTING.value,
                                expected={ControlState.ABORTED.value},
                            )
                    elif previous_state is None:
                        await control_store.clear_if_state(
                            task_id, expected=final_control_state
                        )
                    else:
                        await control_store.transition(
                            task_id,
                            previous_state,
                            expected={final_control_state},
                        )
                except Exception:
                    logger.warning(
                        "终态 DB 提交失败后恢复控制面失败 task=%s",
                        task_id,
                        exc_info=True,
                    )
            raise
        from agent_eval.services.engine.scheduler import (
            emit_task_terminal_notification,
        )

        await emit_task_terminal_notification(task, metrics)
        if aborted:
            await abort_retry_requests(task_id)
        await _publish_task_status(db, task)

    if task.project_id is not None:
        await read_cache.bump_epoch("stats_p", task.project_id)
    await read_cache.bump_epoch("overview", "global")
    if not aborted and unfinished_cases == 0:
        if str(task.status) != TaskStatus.COMPLETED.value:
            logger.warning(
                "任务未以 COMPLETED 收口，不派生连续轮次 task=%s status=%s",
                task_id,
                task.status,
            )
            return task.status
        # R2 FINAL-17：收口提交到派生下一轮之间仍可能有自动重试行入队；
        # 派生前在行锁内复核，存在活跃重试行则收敛回 RUNNING 且不派生下一轮。
        if await _reopen_if_active_rows(task_id):
            return TaskStatus.RUNNING.value
        try:
            next_id = await scheduler._ensure_next_round(task_id)
        except Exception:
            logger.exception("连续轮次派生失败 task=%s", task_id)
            next_id = None
        if next_id is not None and await scheduler._round_status(next_id) == TaskStatus.PENDING.value:
            # D1-04：仅在子轮仍为 PENDING（刚派生或等待自愈）时启动；对已 RUNNING 的子轮
            # 再次 request_task_start 会终止其在途 / 排队执行且不重排 QUEUED 用例。
            await request_task_start(next_id)
    return task.status


async def reclaim_orphans(
    *, limit: int = 200, max_reclaims: int | None = None
) -> list[int]:
    """回收过期 RUNNING 租约：重排 QUEUED 或收口 ERROR(WORKER_LOST)。

    Worker 队列模式额外兜底 ``lease_until IS NULL`` 的异常遗留记录（历史上由
    API/cron 进程内联执行产生，重启后无人推进）：超过硬超时仍 RUNNING 的，
    按同样的回收计数重排 QUEUED，由 Worker 重新领取，避免任务永久卡死。
    """
    max_reclaims = (
        settings.case_max_reclaims if max_reclaims is None else max_reclaims
    )
    expired_lease = ExecutionRecord.lease_until < now()
    if not settings.inline_worker_enabled:
        expired_lease = or_(
            expired_lease,
            and_(
                ExecutionRecord.lease_until.is_(None),
                ExecutionRecord.started_at
                < now() - timedelta(seconds=max(1, int(settings.case_hard_timeout_seconds))),
            ),
        )
    async with open_bypass_session() as db:
        rows = (
            await db.execute(
                select(
                    ExecutionRecord.id,
                    ExecutionRecord.task_id,
                    ExecutionRecord.reclaim_count,
                    ExecutionRecord.project_stage,
                    ExecutionRecord.claimed_by_worker_id,
                    ExecutionRecord.project_id,
                    ExecutionRecord.case_id,
                    ExecutionRecord.environment_id,
                    ExecutionRecord.source,
                )
                .where(
                    ExecutionRecord.status == ExecutionStatus.RUNNING.value,
                    expired_lease,
                )
                .order_by(ExecutionRecord.id.asc())
                .with_for_update(skip_locked=True)
                .limit(limit)
            )
        ).all()
        reclaimed: list[int] = []
        task_ids: set[int] = set()
        stage_counts: dict[str, int] = {}
        lost_workers: list[tuple[str, int | None]] = []
        terminal_closed: list[tuple[Any, ...]] = []
        for (
            execution_id,
            task_id,
            reclaim_count,
            project_stage,
            claimed_worker_id,
            project_id,
            case_id,
            environment_id,
            source,
        ) in rows:
            count = int(reclaim_count or 0)
            if task_id is not None:
                task_ids.add(int(task_id))
            if count < max_reclaims:
                await db.execute(
                    update(ExecutionRecord)
                    .where(ExecutionRecord.id == execution_id)
                    .values(
                        status=ExecutionStatus.QUEUED.value,
                        claimed_by_worker_id=None,
                        lease_until=None,
                        reclaim_count=count + 1,
                    )
                )
                stage_key = str(project_stage or "ALL")
                stage_counts[stage_key] = stage_counts.get(stage_key, 0) + 1
            else:
                await db.execute(
                    update(ExecutionRecord)
                    .where(ExecutionRecord.id == execution_id)
                    .values(
                        status=ExecutionStatus.ERROR.value,
                        # D4-03：与 _mark_execution_error 同口径
                        pass_flag=False,
                        termination_status=TerminationStatus.ERROR.value,
                        error_kind="WORKER_LOST",
                        error_message=(
                            f"Worker 租约过期且已回收 {count} 次，判定 Worker 丢失"
                        ),
                        claimed_by_worker_id=None,
                        lease_until=None,
                        finished_at=now(),
                    )
                )
                # R1-A28：终态行提交后刷新 case_execution_stat 读模型，避免工作台
                # 执行态/ERROR 桶停留在旧值；终态 ERROR 不再参与 RUNNING 回收扫描。
                terminal_closed.append(
                    (project_id, case_id, environment_id, source)
                )
                if claimed_worker_id:
                    lost_workers.append((str(claimed_worker_id), project_id))
            reclaimed.append(int(execution_id))
        if reclaimed:
            await db.commit()
        else:
            await db.rollback()
        for closed in terminal_closed:
            await _refresh_stat_after_queue_error(db, closed)

    for task_id in task_ids:
        with contextlib.suppress(Exception):
            await finalize_task(task_id)
    for stage_key, count in stage_counts.items():
        await control_store.wake_stage(stage_key, count=count)
    for worker_id, project_id in dict.fromkeys(lost_workers):
        try:
            from agent_eval.services.notifications.emitter import emit_notification_event

            await emit_notification_event(
                "ops.worker_offline",
                project_id=project_id,
                actor_username="cron",
                resource_type="worker",
                resource_id=worker_id,
                title="Worker 离线告警",
                message=f"Worker {worker_id} 心跳 / 租约超时，已被判定离线并回收",
                level="warning",
                payload={"worker_id": worker_id},
            )
        except Exception:
            logger.exception("Worker 离线通知埋点异常（已忽略）")
    if reclaimed:
        record_orphan_reclaim(len(reclaimed))
        logger.warning("孤儿租约回收 %d 条执行记录", len(reclaimed))
    return reclaimed


# ---------------------------------------------------------------------- #
# Worker 主循环：注册心跳、并发抢占、软排空
# ---------------------------------------------------------------------- #
class WorkerRunner:
    """单进程 Worker：抢占 → 并发执行 → 续租 → 软排空退出。"""

    def __init__(
        self,
        *,
        worker_id: str | None = None,
        stage_filter: str | None = None,
        max_concurrency: int | None = None,
        task_ids: list[int] | None = None,
        register: bool = True,
        effective_capacity: int | None = None,
        capacity_source: str | None = None,
        memory_limit_mb: int | None = None,
        per_case_memory_mb: int | None = None,
        db_pool_size: int | None = None,
    ) -> None:
        self.worker_id = worker_id or settings.worker_id or (
            f"worker-{uuid.uuid4().hex[:12]}"
        )
        self.stage_filter = _stage_for_filter(
            stage_filter or settings.worker_stage_filter
        )
        capacity = (
            effective_capacity
            or max_concurrency
            or settings.worker_fallback_concurrency
        )
        # P3-2：构造器必须再次以配置硬上限封顶，避免公开 API 被传入超大值绕过
        # 生产入口（worker_main）的封顶逻辑。
        self.hard_max_concurrency = max(1, int(settings.worker_max_concurrency))
        self.max_concurrency = max(
            1, min(int(capacity), self.hard_max_concurrency)
        )
        self.capacity_source = capacity_source or "fixed"
        self.memory_limit_mb = (
            int(memory_limit_mb)
            if memory_limit_mb is not None
            else self._detect_memory_limit_mb()
        )
        self.per_case_memory_mb = int(
            per_case_memory_mb or settings.worker_per_case_memory_mb
        )
        self.db_pool_size = int(db_pool_size or settings.postgres_pool_size)
        self.task_ids = list(task_ids) if task_ids else None
        self.register = register
        self._in_flight: dict[int, asyncio.Task[None]] = {}
        self._claims: dict[int, ClaimedCase] = {}
        self._cancel_events: dict[int, asyncio.Event] = {}
        self._cancel_reasons: dict[int, str] = {}
        self._control_task: asyncio.Task[None] | None = None
        self._drain = asyncio.Event()
        self._drain_reason = "stop"
        self._stopped = False
        self._started_at = now().isoformat(timespec="seconds")
        self._heartbeat_task: asyncio.Task[None] | None = None
        self._claim_stats: dict[str, int] = {
            "claim_success_total": 0,
            "claim_rollback_total": 0,
            "reclaim_takeover_total": 0,
            "slot_loss_events": 0,
        }
        self.exit_code: int | None = None

    @staticmethod
    def _detect_memory_limit_mb() -> int:
        """尽力读取 cgroup 内存上限（MB）；读不到返回 0（观测用途，不阻断启动）。"""
        try:
            from agent_eval.services.engine.capacity import detect_cgroup_memory_limit_mb

            detected = detect_cgroup_memory_limit_mb()
        except Exception:
            return 0
        return int(detected[0] or 0)

    # -- 生命周期 ------------------------------------------------------ #
    def request_drain(self, reason: str = "stop") -> None:
        """进入软排空：停止抢占，但绝不 cancel 在途用例。

        ``reason`` 决定排空后的退出码（P3-10）：
        - ``stop``（默认，SIGTERM/SIGINT）：显式停机，以 0 退出，编排器不再拉起；
        - ``restart``（SIGUSR1 / 运维 DRAINING）：排空后以 75 退出，配合
          ``restart: on-failure`` 让编排器重新拉起实例，避免算力池被永久缩减。
        """
        if not self._drain.is_set():
            self._drain_reason = reason
            logger.info(
                "Worker %s 收到排空指令（%s），等待在途用例自然终态", self.worker_id, reason
            )
            self._drain.set()

    @property
    def drain_reason(self) -> str:
        return self._drain_reason

    @property
    def draining(self) -> bool:
        return self._drain.is_set()

    @property
    def in_flight(self) -> int:
        return len(self._in_flight)

    def signal_cancel(self, execution_id: int, reason: str) -> None:
        """向单条在途用例发出取消信号（控制面批量轮询 / 批量续租失败共用）。"""
        handle = self._in_flight.get(execution_id)
        if handle is not None and handle.done():
            # ARCH-008 P1-2：用例协程已结束（含终态已提交后的收尾窗口）时不再投递
            # 取消信号，避免取消竞态覆盖已落库终态。
            return
        event = self._cancel_events.get(execution_id)
        if event is None or event.is_set():
            return
        self._cancel_reasons[execution_id] = reason
        event.set()

    def _forget_claim(self, execution_id: int) -> None:
        self._in_flight.pop(execution_id, None)
        self._claims.pop(execution_id, None)
        self._cancel_events.pop(execution_id, None)
        self._cancel_reasons.pop(execution_id, None)

    def cancel_reason(self, execution_id: int) -> str:
        return self._cancel_reasons.get(execution_id, "task_aborted")

    async def _poll_task_control(self) -> None:
        """按去重 ``task_id`` 批量复核任务终止态（ARCH-008 §4.4）。

        先查 Valkey 控制位，再对剩余活跃任务用单条
        ``SELECT id, status, control_state FROM batch_task WHERE id = ANY(...)``
        复核；命中终止态时只取消该任务名下的在途协程。
        """
        task_ids = {
            int(claim.task_id)
            for claim in list(self._claims.values())
            if claim.task_id is not None
        }
        if not task_ids:
            return
        inactive = await _prefetch_aborting_tasks(task_ids)
        remaining = task_ids - inactive
        if remaining:
            async with open_bypass_session() as db:
                rows = (
                    await db.execute(
                        select(
                            BatchTask.id,
                            BatchTask.status,
                            BatchTask.control_state,
                        ).where(BatchTask.id.in_(remaining))
                    )
                ).all()
            for task_id, status, control in rows:
                if str(status) != TaskStatus.RUNNING.value or str(
                    control or ""
                ) in {
                    ControlState.ABORTING.value,
                    ControlState.ABORTED.value,
                }:
                    inactive.add(int(task_id))
            # 已消失的任务同样视为终止。
            inactive |= remaining - {int(row[0]) for row in rows}
        if not inactive:
            return
        for claim in list(self._claims.values()):
            if claim.task_id in inactive:
                logger.warning(
                    "任务已终止，取消在途用例执行 exec=%s task=%s",
                    claim.id,
                    claim.task_id,
                )
                self.signal_cancel(claim.id, "task_aborted")

    async def _renew_claims_batch(self) -> None:
        """批量续租本 Worker 全部在途用例；未命中的执行立即取消（围栏语义）。

        AUDIT-006：``renew_leases_batch`` 改为 SKIP LOCKED 预筛后，某行若恰被其他
        事务（含本 Worker 自己的短事务）持有行锁，本轮会被跳过但租约并未丢失；
        这类 ``busy`` 行只记日志，绝不误发取消信号。
        """
        claims = list(self._claims.values())
        if not claims:
            return
        items = [(claim.id, int(claim.reclaim_count or 0)) for claim in claims]
        busy: set[int] = set()
        renewed = await renew_leases_batch(self.worker_id, items, busy=busy)
        for claim in claims:
            if claim.id in renewed:
                continue
            if claim.id in busy:
                logger.info(
                    "用例行锁被其他事务持有，本轮跳过续租（租约未丢失） exec=%s worker=%s",
                    claim.id,
                    self.worker_id,
                )
                continue
            logger.warning(
                "用例租约批量续期失败（可能已被回收），取消在途执行 exec=%s worker=%s",
                claim.id,
                self.worker_id,
            )
            self.signal_cancel(claim.id, "lease_renew_failed")

    async def _poll_loop(self) -> None:
        """控制面轮询协程：仅负责按去重 ``task_id`` 复核任务终止态。"""
        poll_interval = max(0.5, float(ABORT_POLL_SECONDS))
        event = getattr(self, "_stopped_event", None)
        while not self._stopped:
            try:
                if self._claims:
                    await self._poll_task_control()
            except Exception:
                logger.exception("Worker 终止态轮询异常 worker=%s", self.worker_id)
            if event is None:
                await asyncio.sleep(poll_interval)
                continue
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(event.wait(), timeout=poll_interval)

    async def _renew_loop(self) -> None:
        """批量续租协程：独立于终止态轮询，任一方阻塞不再拖停另一方。"""
        renew_interval = max(1.0, float(settings.case_lease_renew_seconds))
        event = getattr(self, "_stopped_event", None)
        while not self._stopped:
            try:
                if self._claims:
                    await self._renew_claims_batch()
            except Exception:
                logger.exception("Worker 批量续租异常 worker=%s", self.worker_id)
            if event is None:
                await asyncio.sleep(renew_interval)
                continue
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(event.wait(), timeout=renew_interval)

    async def _control_poll_loop(self) -> None:
        """进程级控制面：2s 去重终止态轮询 + 15s 批量续租。

        AUDIT-006：两者拆分为两个独立后台协程——续租被单行锁阻塞时终止态轮询
        照常进行，终止轮询变慢也不会让在途用例的租约过期。
        """
        poll_task = asyncio.create_task(self._poll_loop())
        renew_task = asyncio.create_task(self._renew_loop())
        try:
            await asyncio.gather(poll_task, renew_task)
        finally:
            poll_task.cancel()
            renew_task.cancel()
            await asyncio.gather(poll_task, renew_task, return_exceptions=True)

    def _registry_payload(self, status: str) -> dict[str, Any]:
        try:
            from agent_eval.services.storage.trace_store import (
                trace_write_metrics,
            )

            trace_metrics = trace_write_metrics()
        except Exception:
            trace_metrics = {"inflight": 0, "wait_ms_avg": 0.0, "total": 0}
        return {
            "status": status,
            "stage": self.stage_filter,
            "version": settings.app_version,
            "in_flight": len(self._in_flight),
            "started_at": self._started_at,
            "worker_id": self.worker_id,
            "heartbeat_at": now().isoformat(timespec="seconds"),
            "claim_success_total": self._claim_stats["claim_success_total"],
            "claim_rollback_total": self._claim_stats["claim_rollback_total"],
            "reclaim_takeover_total": self._claim_stats["reclaim_takeover_total"],
            "slot_loss_events": self._claim_stats["slot_loss_events"],
            # ARCH-008：容量推导与 Trace 写入实时观测。
            "max_concurrency": self.hard_max_concurrency,
            "effective_capacity": self.max_concurrency,
            "capacity_source": self.capacity_source,
            "memory_limit_mb": self.memory_limit_mb,
            "per_case_memory_mb": self.per_case_memory_mb,
            "db_pool_size": self.db_pool_size,
            "trace_write_concurrency": int(settings.trace_write_concurrency),
            "trace_write_inflight": int(trace_metrics.get("inflight") or 0),
            "trace_write_wait_ms_avg": float(
                trace_metrics.get("wait_ms_avg") or 0.0
            ),
            "trace_write_total": int(trace_metrics.get("total") or 0),
        }

    async def _heartbeat_loop(self) -> None:
        interval = max(2.0, float(settings.worker_heartbeat_interval_seconds))
        while not self._stopped:
            try:
                # 先读远端指令再写心跳：否则本轮 ACTIVE 会覆盖 ops 刚写入的
                # DRAINING，Worker 永远收不到排空信号。
                if not self._drain.is_set():
                    remote = await control_store.get_worker(self.worker_id)
                    if str(remote.get("status") or "").upper() == "DRAINING":
                        self.request_drain("restart")
                status = "DRAINING" if self._drain.is_set() else "ACTIVE"
                await control_store.register_worker(
                    self.worker_id,
                    self._registry_payload(status),
                    settings.worker_heartbeat_ttl_seconds,
                )
            except Exception:
                logger.exception("Worker 心跳写入失败 worker=%s", self.worker_id)
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(self._stopped_event.wait(), timeout=interval)

    async def run(self, *, once: bool = False) -> None:
        self._stopped_event = asyncio.Event()
        if self.register:
            await control_store.register_worker(
                self.worker_id,
                self._registry_payload("ACTIVE"),
                settings.worker_heartbeat_ttl_seconds,
            )
            self._heartbeat_task = asyncio.create_task(self._heartbeat_loop())
        self._control_task = asyncio.create_task(self._control_poll_loop())
        try:
            while True:
                if self._stopped or (self._drain.is_set() and not self._in_flight):
                    break
                if self._drain.is_set():
                    await asyncio.sleep(0.05)
                    continue
                capacity = self.max_concurrency - len(self._in_flight)
                claims: list[ClaimedCase] = []
                if capacity > 0:
                    try:
                        await promote_retry_requests(
                            stage_filter=self.stage_filter,
                            task_ids=self.task_ids,
                            limit=max(1, capacity * 2),
                        )
                    except Exception:
                        logger.exception("单用例重试请求转队列失败")
                    claims = await claim_batch(
                        self.worker_id,
                        stage_filter=self.stage_filter,
                        limit=capacity,
                        task_ids=self.task_ids,
                        stats=self._claim_stats,
                    )
                for claim in claims:
                    cancel_event = asyncio.Event()
                    self._cancel_events[claim.id] = cancel_event
                    self._claims[claim.id] = claim
                    task = asyncio.create_task(
                        _run_claimed_case(
                            claim,
                            self.worker_id,
                            self._claim_stats,
                            cancel_event=cancel_event,
                            runner=self,
                        )
                    )
                    self._in_flight[claim.id] = task
                    task.add_done_callback(
                        lambda _t, exec_id=claim.id: self._forget_claim(exec_id)
                    )
                if claims:
                    await asyncio.sleep(0)
                    continue
                if once and not self._in_flight:
                    break
                if not self._in_flight and not self._drain.is_set():
                    try:
                        await reclaim_orphans(limit=50)
                        await reconcile_stale_retry_requests()
                    except Exception:
                        logger.exception("空闲 Worker 孤儿回收失败")
                # 等待唤醒信号；超时后兜底轮询数据库。
                if not self._drain.is_set():
                    await control_store.consume_wake(
                        self.stage_filter,
                        max(0.2, float(settings.worker_poll_interval_seconds)),
                    )
                await asyncio.sleep(0)
            if self._in_flight:
                logger.info(
                    "Worker %s 排空中：等待 %d 条在途用例自然终态",
                    self.worker_id,
                    len(self._in_flight),
                )
                await asyncio.gather(*self._in_flight.values(), return_exceptions=True)
        finally:
            self._stopped = True
            if self._control_task is not None:
                self._control_task.cancel()
                await asyncio.gather(self._control_task, return_exceptions=True)
            if self._heartbeat_task is not None:
                self._heartbeat_task.cancel()
                await asyncio.gather(self._heartbeat_task, return_exceptions=True)
            if self.register:
                await control_store.unregister_worker(self.worker_id)
            if self.task_ids:
                for task_id in self.task_ids:
                    with contextlib.suppress(Exception):
                        await finalize_task(task_id)
            # 排空退出码：显式停机 0；运维 / 信号触发的排空重启 75（on-failure 会重新拉起）。
            self.exit_code = WORKER_DRAIN_RESTART_EXIT_CODE if self._drain_reason == "restart" else 0
            logger.info("Worker %s 已退出（in_flight=0）", self.worker_id)

    async def stop(self) -> None:
        self._stopped = True
        if hasattr(self, "_stopped_event"):
            self._stopped_event.set()


class InlineTaskRunner:
    """API/测试进程内的轻量消费者：仅用于本地开发与兼容存量测试。"""

    def __init__(self) -> None:
        self._tasks: dict[int, asyncio.Task[None]] = {}
        self._runners: dict[int, WorkerRunner] = {}

    def start(self, task_id: int, stage: str) -> None:
        current = self._tasks.get(task_id)
        if current is not None and not current.done():
            return
        runner = WorkerRunner(
            stage_filter=stage,
            task_ids=[task_id],
            register=False,
        )
        self._runners[task_id] = runner
        task = asyncio.create_task(runner.run(once=True))
        self._tasks[task_id] = task

        def _done(_t: asyncio.Task[None], tid: int = task_id) -> None:
            self._tasks.pop(tid, None)
            self._runners.pop(tid, None)

        task.add_done_callback(_done)

    def is_running(self, task_id: int) -> bool:
        task = self._tasks.get(task_id)
        return task is not None and not task.done()

    async def shutdown(self) -> None:
        for runner in list(self._runners.values()):
            runner.request_drain()
        for task in list(self._tasks.values()):
            if not task.done():
                task.cancel()
        if self._tasks:
            await asyncio.gather(*self._tasks.values(), return_exceptions=True)
        self._tasks.clear()
        self._runners.clear()


inline_runner = InlineTaskRunner()
