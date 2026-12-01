"""批量任务调度器：并发控制、QPS 限流、终止、断点重跑与自愈。"""

from __future__ import annotations

import asyncio
import uuid
from collections import deque
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import exists, func, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from billing_qa.core.config import settings
from billing_qa.core.control_store import ControlStoreError, control_store
from billing_qa.core.event_bus import event_bus
from billing_qa.core.logging import get_logger
from billing_qa.core.rate_limiter import QpsLimiter
from billing_qa.db.base import now
from billing_qa.db.session import SessionLocal
from billing_qa.models.enums import (
    ControlState,
    ExecutionSource,
    ExecutionStatus,
    TaskScheduleType,
    TaskStatus,
)
from billing_qa.models.execution import ExecutionRecord
from billing_qa.models.task import BatchTask
from billing_qa.models.test_case import TestCase, TestCaseRevision
from billing_qa.schemas.case import CaseExecutionItem
from billing_qa.schemas.task import TaskProgressEvent
from billing_qa.services.engine.error_policy import (
    ERROR_KIND_ENV,
    RETRYABLE_ERROR_KINDS,
    retry_delay,
)
from billing_qa.services.engine.executor import CaseExecutor
from billing_qa.services.engine.metrics import (
    LatestExecutionSummary,
    apply_metrics_to_task,
    compute_task_metrics,
    latest_executions,
)
from billing_qa.services.engine.state_machine import (
    EXECUTION_RETRYABLE_STATUSES,
    EXECUTION_UNFINISHED_STATUSES,
    PERIODIC_SCHEDULE_TYPES,
    TASK_TERMINAL_STATUSES,
    is_plan_container,
    resolve_case_retry_outcome,
)
from billing_qa.services.revision.snapshot import build_snapshot

logger = get_logger(__name__)

RETRYABLE_STATUSES = set(EXECUTION_RETRYABLE_STATUSES)

# 未完成状态：续做只补跑这些用例，已有最终判定的用例保持原结果。
UNFINISHED_STATUSES = set(EXECUTION_UNFINISHED_STATUSES)


class BatchScheduler:
    def __init__(self) -> None:
        self._workers: dict[int, asyncio.Task[None]] = {}
        self._locks: dict[int, asyncio.Lock] = {}
        self._progress_locks: dict[int, asyncio.Lock] = {}
        # 单用例重试队列：同一任务允许连续提交多条用例，由同一个 worker
        # 顺序执行，保持「同一任务同时只有一个执行 worker」的既有约束。
        self._retry_queues: dict[int, deque[int]] = {}
        self._retry_cases: dict[int, set[int]] = {}
        self._retry_mode: set[int] = set()
        self._retry_prev_status: dict[int, str] = {}
        self._shutting_down = False

    def _lock(self, task_id: int) -> asyncio.Lock:
        lock = self._locks.get(task_id)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[task_id] = lock
        return lock

    def _progress_lock(self, task_id: int) -> asyncio.Lock:
        lock = self._progress_locks.get(task_id)
        if lock is None:
            lock = asyncio.Lock()
            self._progress_locks[task_id] = lock
        return lock

    def _cleanup_locks(self, task_id: int) -> None:
        """任务结束后清理空闲锁，防止长周期运行字典无界增长。"""
        if self.is_running(task_id):
            return
        lock = self._locks.get(task_id)
        if lock is not None and not lock.locked():
            self._locks.pop(task_id, None)
        plock = self._progress_locks.get(task_id)
        if plock is not None and not plock.locked():
            self._progress_locks.pop(task_id, None)

    def is_running(self, task_id: int) -> bool:
        worker = self._workers.get(task_id)
        return worker is not None and not worker.done()

    def is_batch_running(self, task_id: int) -> bool:
        """是否有整批执行 worker 在运行（不含单用例重试队列）。"""
        worker = self._workers.get(task_id)
        return (
            worker is not None
            and not worker.done()
            and task_id not in self._retry_mode
        )

    def retrying_case_ids(self, task_id: int) -> list[int]:
        """当前排队中或执行中的单用例重试 id（去重后返回）。"""
        return sorted(self._retry_cases.get(task_id, set()))

    def _task_lock_name(self, task_id: int) -> str:
        return control_store.lock_key(task_id)

    # ------------------------------------------------------------------ #
    # 生命周期
    # ------------------------------------------------------------------ #
    async def start(
        self, task_id: int, *, retry_failed: bool = False, resume: bool = False
    ) -> bool:
        async with self._lock(task_id):
            if self.is_running(task_id):
                return False
            token = uuid.uuid4().hex
            if not await control_store.acquire_lock(
                self._task_lock_name(task_id), token, settings.task_run_lock_ttl_seconds
            ):
                logger.warning("任务已由其他实例执行，跳过启动 task=%s", task_id)
                return False
            worker = asyncio.create_task(
                self._run(task_id, retry_failed, resume, run_token=token)
            )
            self._workers[task_id] = worker
        return True

    async def retry_cases(self, task_id: int, case_ids: list[int]) -> list[int]:
        """原子批量提交单用例重试，避免逐条入队时发生状态抖动。

        返回实际被受理的 case_id 列表；若整批执行中、任务为计划容器或已进入
        终止流程，返回空列表。
        """
        ordered = list(dict.fromkeys(int(cid) for cid in case_ids))
        if not ordered:
            return []
        async with self._lock(task_id):
            if self.is_batch_running(task_id):
                return []
            if task_id in self._retry_mode:
                if not await self._not_aborted(task_id):
                    return []
                existing = self._retry_cases.setdefault(task_id, set())
                queue = self._retry_queues.setdefault(task_id, deque())
                accepted: list[int] = []
                for cid in ordered:
                    if cid in existing:
                        continue
                    existing.add(cid)
                    queue.append(cid)
                    accepted.append(cid)
                if accepted:
                    logger.info(
                        "单用例重试已批量加入队列 task=%s cases=%s", task_id, accepted
                    )
                return accepted

            token = uuid.uuid4().hex
            if not await control_store.acquire_lock(
                self._task_lock_name(task_id), token, settings.task_run_lock_ttl_seconds
            ):
                logger.warning("任务已由其他实例执行，跳过单用例重试 task=%s", task_id)
                return []

            started_worker = False
            try:
                async with SessionLocal() as db:
                    task = await db.get(BatchTask, task_id)
                    if task is None or is_plan_container(task):
                        return []
                    prev_status = str(task.status)
                    if await control_store.get_state(task_id) == ControlState.ABORTING.value:
                        task.status = TaskStatus.ABORTED
                        task.control_state = ControlState.ABORTED.value
                        task.finished_at = now()
                        metrics = await compute_task_metrics(db, task)
                        apply_metrics_to_task(task, metrics)
                        await db.commit()
                        await control_store.set_state(task_id, ControlState.ABORTED.value)
                        await self._publish_status(task)
                        logger.info("单用例重试与终止指令竞态，保持终止 task=%s", task_id)
                        return []
                    task.status = TaskStatus.RUNNING
                    task.control_state = ControlState.RUNNING.value
                    task.started_at = task.started_at or now()
                    task.finished_at = None
                    await db.commit()

                await control_store.set_state(task_id, ControlState.RUNNING.value)
                self._retry_prev_status[task_id] = prev_status
                self._retry_mode.add(task_id)
                self._retry_cases[task_id] = set(ordered)
                self._retry_queues[task_id] = deque(ordered)
                worker = asyncio.create_task(
                    self._run_case_retries(task_id, run_token=token)
                )
                self._workers[task_id] = worker
                started_worker = True
                logger.info("单用例重试已启动 task=%s cases=%s", task_id, ordered)
                return ordered
            finally:
                if not started_worker:
                    await control_store.release_lock(self._task_lock_name(task_id), token)

    async def retry_case(self, task_id: int, case_id: int) -> bool:
        """提交单用例重试；与 :meth:`start` 互斥，多条单用例重试顺序排队。"""
        accepted = await self.retry_cases(task_id, [case_id])
        return bool(accepted)

    async def abort(self, task_id: int) -> None:
        """下发任务终止指令：持任务锁避免与启动/重试状态翻转竞态。"""
        async with self._lock(task_id):
            await control_store.set_state(task_id, ControlState.ABORTING.value)
            running_here = self.is_running(task_id)
            locked_anywhere = running_here or await control_store.is_locked(
                self._task_lock_name(task_id)
            )
            async with SessionLocal() as db:
                task = await db.get(BatchTask, task_id)
                if task is None:
                    return
                if str(task.status) in TASK_TERMINAL_STATUSES:
                    if str(task.status) == TaskStatus.ABORTED.value:
                        await control_store.set_state(task_id, ControlState.ABORTED.value)
                    return

                # 立即执行的多轮根任务被主动终止时同步关闭轮次链，避免 60s 后自愈复活
                if (
                    task.schedule_type == TaskScheduleType.IMMEDIATE.value
                    and task.schedule_source_id is None
                    and max(1, int(task.repeat_rounds or 1)) > 1
                ):
                    task.schedule_active = False

                if locked_anywhere:
                    # 有本机或远端 worker 持锁在途：落库 ABORTING 保留重启后的终止意图，
                    # 由持锁 worker 取消子任务并统一收口指标，杜绝跨实例写冲突。
                    task.control_state = ControlState.ABORTING.value
                    await db.commit()
                    await self._publish_status(task)
                else:
                    task.status = TaskStatus.ABORTED
                    task.control_state = ControlState.ABORTED.value
                    task.finished_at = now()
                    await self._close_running_executions(db, task_id)
                    metrics = await compute_task_metrics(db, task)
                    apply_metrics_to_task(task, metrics)
                    await db.commit()
                    await control_store.set_state(task_id, ControlState.ABORTED.value)
                    await self._publish_status(task)
        self._cleanup_locks(task_id)
        logger.info("任务终止指令已下发 task=%s", task_id)

    async def shutdown(self) -> None:
        self._shutting_down = True
        try:
            workers = list(self._workers.values())
            for worker in workers:
                worker.cancel()
            if workers:
                await asyncio.gather(*workers, return_exceptions=True)
            self._workers.clear()
        finally:
            self._shutting_down = False

    async def recover_interrupted_tasks(self) -> int:
        """服务重启后恢复中断的任务，并收口孤儿独立执行记录。

        - 用户已明确终止（控制面或 DB control_state 为 ABORTING/ABORTED）的任务：
          保持终止语义，连同历史 ``PAUSED`` 数据一并收口为已终止；
        - 其余 RUNNING 任务：先拿分布式运行锁，收口在途执行记录，再自动续做；
        - 孤儿独立调试/沙盒记录（task_id IS NULL 且 status=RUNNING/PENDING）：
          统一收口为 ABORTED，避免永久卡在执行中。
        """
        async with SessionLocal() as db:
            # 收口服务异常退出遗留的独立 DEBUG / SANDBOX 在途记录
            await db.execute(
                update(ExecutionRecord)
                .where(
                    ExecutionRecord.task_id.is_(None),
                    ExecutionRecord.status.in_(
                        [ExecutionStatus.RUNNING.value, ExecutionStatus.PENDING.value]
                    ),
                )
                .values(
                    status=ExecutionStatus.ABORTED.value,
                    pass_flag=False,
                    error_message="服务重启导致执行中断",
                    finished_at=now(),
                )
            )
            await db.commit()

            rows = await db.execute(
                select(BatchTask).where(
                    # "PAUSED" 仅用于清理历史数据：该状态已从产品中移除
                    BatchTask.status.in_([TaskStatus.RUNNING.value, "PAUSED"])
                )
            )
            tasks = list(rows.scalars().all())

        resumed = 0
        closed = 0
        for task in tasks:
            if str(task.status) == TaskStatus.RUNNING.value:
                if await self.adopt_interrupted_task(int(task.id)):
                    resumed += 1
                else:
                    async with SessionLocal() as db:
                        fresh_status = await db.scalar(
                            select(BatchTask.status).where(BatchTask.id == task.id)
                        )
                    if fresh_status == TaskStatus.ABORTED.value:
                        closed += 1
                continue
            # 历史 PAUSED 数据：直接收口
            async with SessionLocal() as db:
                fresh = await db.get(BatchTask, task.id)
                if fresh is None or str(fresh.status) == TaskStatus.RUNNING.value:
                    continue
                fresh.status = TaskStatus.ABORTED
                fresh.control_state = ControlState.ABORTED.value
                fresh.finished_at = fresh.finished_at or now()
                fresh.error_message = "历史暂停任务已收口为终止"
                await self._close_running_executions(db, fresh.id, "服务重启导致执行中断")
                metrics = await compute_task_metrics(db, fresh)
                apply_metrics_to_task(fresh, metrics)
                await db.commit()
                await self._publish_status(fresh)
            await control_store.set_state(task.id, ControlState.ABORTED.value)
            closed += 1
        if resumed or closed:
            logger.info(
                "重启恢复完成：自动续做 %d 个，收口为已终止 %d 个", resumed, closed
            )
        return resumed + closed

    async def adopt_interrupted_task(self, task_id: int) -> bool:
        """接管一个被服务重启中断的 RUNNING 任务并自动续做。

        顺序：**先拿分布式运行锁，再收口在途记录**，避免把另一个实例正在
        推进的执行误标为终止。
        """
        lock_name = self._task_lock_name(task_id)
        async with self._lock(task_id):
            if self.is_running(task_id):
                return False
            token = uuid.uuid4().hex
            if not await control_store.acquire_lock(
                lock_name, token, settings.task_run_lock_ttl_seconds
            ):
                logger.info("任务运行锁被其他实例持有，暂不接管 task=%s", task_id)
                return False
            adopted = False
            try:
                state = await control_store.get_state(task_id)
                async with SessionLocal() as db:
                    task = await db.get(BatchTask, task_id)
                    if task is None or str(task.status) != TaskStatus.RUNNING.value:
                        return False
                    abort_intended = state in {
                        ControlState.ABORTING.value,
                        ControlState.ABORTED.value,
                    } or str(task.control_state) in {
                        ControlState.ABORTING.value,
                        ControlState.ABORTED.value,
                    }
                    if abort_intended:
                        task.status = TaskStatus.ABORTED
                        task.control_state = ControlState.ABORTED.value
                        task.finished_at = task.finished_at or now()
                        task.error_message = "服务重启时任务正在终止，已保持终止状态"
                        await self._close_running_executions(
                            db, task_id, "服务重启导致执行中断"
                        )
                        metrics = await compute_task_metrics(db, task)
                        apply_metrics_to_task(task, metrics)
                        await db.commit()
                        await control_store.set_state(task_id, ControlState.ABORTED.value)
                        await self._publish_status(task)
                        logger.info(
                            "重启恢复：任务带终止意图，已收口为已终止 task=%s", task_id
                        )
                        return False
                    await self._close_running_executions(
                        db, task_id, "服务重启导致执行中断"
                    )
                    task.control_state = ControlState.RUNNING.value
                    task.error_message = None
                    task.finished_at = None
                    metrics = await compute_task_metrics(db, task)
                    apply_metrics_to_task(task, metrics)
                    await db.commit()
                await control_store.set_state(task_id, ControlState.RUNNING.value)
                worker = asyncio.create_task(
                    self._run(task_id, False, True, run_token=token)
                )
                self._workers[task_id] = worker
                adopted = True
                logger.warning("重启恢复：已自动续做中断任务 task=%s", task_id)
                return True
            finally:
                if not adopted:
                    await control_store.release_lock(lock_name, token)

    async def adopt_interrupted_tasks(self, *, limit: int = 20) -> list[int]:
        """周期自愈：接管无人推进的 RUNNING 任务（排除本机已在跑任务避免饥饿）。"""
        adopted: list[int] = []
        running_local = [tid for tid, w in self._workers.items() if not w.done()]
        async with SessionLocal() as db:
            stmt = select(BatchTask.id).where(BatchTask.status == TaskStatus.RUNNING.value)
            if running_local:
                stmt = stmt.where(BatchTask.id.not_in(running_local))
            rows = (
                (await db.execute(stmt.order_by(BatchTask.id).limit(limit)))
                .scalars()
                .all()
            )
        for task_id in rows:
            if self.is_running(int(task_id)):
                continue
            if await self.adopt_interrupted_task(int(task_id)):
                adopted.append(int(task_id))
        return adopted

    # ------------------------------------------------------------------ #
    # 主循环
    # ------------------------------------------------------------------ #
    async def _run(
        self,
        task_id: int,
        retry_failed: bool,
        resume: bool,
        *,
        run_token: str | None = None,
    ) -> None:
        heartbeat: asyncio.Task[None] | None = None
        pending: set[asyncio.Task[None]] = set()
        if run_token is not None:
            heartbeat = asyncio.create_task(self._heartbeat(task_id, run_token))
        try:
            # 启动阶段的终止检查与状态翻转在任务内锁保护下原子完成，
            # 杜绝 abort() 落在「读 ABORTING」与「写 RUNNING」之间的竞态窗口。
            async with self._lock(task_id), SessionLocal() as db:
                task = await db.get(BatchTask, task_id)
                if task is None:
                    logger.warning("任务不存在 task=%s", task_id)
                    return

                if (
                    await control_store.get_state(task_id)
                    == ControlState.ABORTING.value
                    or str(task.control_state) == ControlState.ABORTING.value
                ):
                    await self._close_running_executions(db, task_id)
                    task.status = TaskStatus.ABORTED
                    task.control_state = ControlState.ABORTED.value
                    task.finished_at = now()
                    task.error_message = "启动过程中收到终止指令，保持终止状态"
                    metrics = await compute_task_metrics(db, task)
                    apply_metrics_to_task(task, metrics)
                    await db.commit()
                    await control_store.set_state(task_id, ControlState.ABORTED.value)
                    await self._publish_status(task)
                    logger.info("任务启动过程中收到终止指令，保持终止 task=%s", task_id)
                    return

                case_ids = await self._select_case_ids(
                    db, task, retry_failed=retry_failed, resume=resume
                )
                attempt_bases = await self._attempt_bases(db, task.id)
                task.total_cases = len(task.case_ids or [])
                if not case_ids:
                    task.status = TaskStatus.COMPLETED
                    task.control_state = ControlState.FINISHED.value
                    task.finished_at = now()
                    task.error_message = None
                    metrics = await compute_task_metrics(db, task)
                    apply_metrics_to_task(task, metrics)
                    await db.commit()
                    await control_store.set_state(task_id, ControlState.FINISHED.value)
                    await self._publish_status(task)
                    need_next_round = True
                else:
                    need_next_round = False
                    task.status = TaskStatus.RUNNING
                    task.control_state = ControlState.RUNNING.value
                    task.started_at = task.started_at or now()
                    task.finished_at = None
                    task.error_message = None
                    await db.commit()
                    await control_store.set_state(task_id, ControlState.RUNNING.value)

                environment_id = task.environment_id
                concurrency = max(1, min(task.concurrency or 3, 20))
                qps_limit = max(0.1, float(task.qps_limit or 5))
                retry_on_error = bool(task.retry_on_error)
                max_error_retries = max(0, min(int(task.max_error_retries or 0), 10))
                retry_on_env_error = bool(task.retry_on_env_error)
                max_env_retries = max(0, min(int(task.max_env_retries or 0), 10))
                backoff_base = max(0.0, min(float(task.retry_backoff_seconds or 0), 60.0))
                enable_self_check = bool(task.enable_self_check)
                task_name = task.name

            if need_next_round:
                try:
                    await self._start_next_round(task_id)
                except Exception:
                    logger.exception("连续轮次启动失败 task=%s", task_id)
                return

            retry_enabled = retry_on_error or retry_on_env_error
            base_source = (
                ExecutionSource.RESUME
                if resume
                else ExecutionSource.RETRY
                if retry_failed
                else ExecutionSource.BATCH
            )

            await self._publish_status_by_id(task_id)
            logger.info(
                "任务开始 task=%s(%s) cases=%d concurrency=%d qps=%.1f "
                "retry_on_error=%s max_error_retries=%d "
                "retry_on_env=%s max_env_retries=%d",
                task_id,
                task_name,
                len(case_ids),
                concurrency,
                qps_limit,
                retry_on_error,
                max_error_retries,
                retry_on_env_error,
                max_env_retries,
            )

            semaphore = asyncio.Semaphore(concurrency)
            limiter = QpsLimiter(qps_limit)

            async def worker(case_id: int) -> None:
                async with semaphore:
                    attempt = 0
                    attempt_base = attempt_bases.get(case_id, 0)
                    while True:
                        if not await self._not_aborted(task_id):
                            return
                        await limiter.acquire()
                        try:
                            snapshot, version = await self._load_case_snapshot(case_id)
                            if snapshot is None:
                                logger.warning("用例不存在或已删除 case=%s", case_id)
                                return
                            source = (
                                ExecutionSource.RETRY if attempt > 0 else base_source
                            )
                            executor = CaseExecutor()
                            execution_id = await executor.execute(
                                case_id=case_id,
                                case_version=version,
                                snapshot=snapshot,
                                task_id=task_id,
                                source=source,
                                environment_id=environment_id,
                                attempt_no=attempt_base + attempt + 1,
                                enable_self_check=enable_self_check,
                            )
                            await self._publish_progress(
                                task_id, execution_id, case_id, version
                            )
                        except asyncio.CancelledError:
                            raise
                        except Exception:
                            logger.exception(
                                "用例 worker 执行异常 task=%s case=%s attempt=%d",
                                task_id,
                                case_id,
                                attempt + 1,
                            )
                            return

                        if not retry_enabled:
                            return
                        error_kind = await self._load_error_kind(execution_id)
                        if error_kind is None:
                            return
                        if error_kind == ERROR_KIND_ENV:
                            retry_limit = max(
                                max_error_retries if retry_on_error else 0,
                                max_env_retries if retry_on_env_error else 0,
                            )
                        elif retry_on_error and error_kind in RETRYABLE_ERROR_KINDS:
                            retry_limit = max_error_retries
                        else:
                            return
                        if retry_limit <= 0 or attempt >= retry_limit:
                            return
                        attempt += 1
                        delay = retry_delay(attempt, backoff_base)
                        logger.info(
                            "执行异常，准备第 %d/%d 次自动重试 case=%s kind=%s delay=%.1fs",
                            attempt,
                            retry_limit,
                            case_id,
                            error_kind,
                            delay,
                        )
                        if not await self._interruptible_sleep(task_id, delay):
                            return

            worker_tasks = [asyncio.create_task(worker(cid)) for cid in case_ids]
            pending = set(worker_tasks)
            aborted = False
            while pending:
                done, pending = await asyncio.wait(
                    pending, timeout=0.5, return_when=asyncio.FIRST_COMPLETED
                )
                for finished_task in done:
                    if finished_task.cancelled():
                        continue
                    exc = finished_task.exception()
                    if exc is not None:
                        logger.error(
                            "用例 worker 未捕获异常 task=%s: %s",
                            task_id,
                            exc,
                            exc_info=exc,
                        )
                state = await control_store.get_state(task_id)
                if state in {ControlState.ABORTING.value, ControlState.ABORTED.value}:
                    aborted = True
                    for worker_task in pending:
                        worker_task.cancel()
                    await asyncio.gather(*pending, return_exceptions=True)
                    pending = set()
                    break

            async with self._lock(task_id):
                # 终态落库前再检查一次控制面，覆盖所有 worker 恰好完成瞬间的终止指令
                if not aborted and not await self._not_aborted(task_id):
                    aborted = True
                async with SessionLocal() as db:
                    task = await db.get(BatchTask, task_id)
                    if task is None:
                        return
                    if aborted:
                        await self._close_running_executions(db, task_id)
                        task.status = TaskStatus.ABORTED
                        task.control_state = ControlState.ABORTED.value
                    else:
                        task.status = TaskStatus.COMPLETED
                        task.control_state = ControlState.FINISHED.value
                    task.finished_at = now()
                    metrics = await compute_task_metrics(db, task)
                    apply_metrics_to_task(task, metrics)
                    await db.commit()
                    await control_store.set_state(
                        task_id,
                        ControlState.ABORTED.value
                        if aborted
                        else ControlState.FINISHED.value,
                    )
                    await self._publish_status(task)
            logger.info("任务结束 task=%s aborted=%s", task_id, aborted)
            if not aborted:
                try:
                    await self._start_next_round(task_id)
                except Exception:
                    logger.exception("连续轮次启动失败 task=%s", task_id)
        except asyncio.CancelledError:
            logger.warning("任务调度被取消 task=%s", task_id)
            raise
        except Exception as exc:
            logger.exception("任务执行异常 task=%s", task_id)
            if pending:
                for worker_task in pending:
                    worker_task.cancel()
                await asyncio.gather(*pending, return_exceptions=True)
                pending = set()
            async with SessionLocal() as db:
                task = await db.get(BatchTask, task_id)
                if task is not None:
                    await self._close_running_executions(
                        db, task_id, f"任务异常终止: {type(exc).__name__}"
                    )
                    task.status = TaskStatus.FAILED
                    task.control_state = ControlState.FAILED.value
                    task.error_message = f"{type(exc).__name__}: {exc}"[:2000]
                    task.finished_at = now()
                    metrics = await compute_task_metrics(db, task)
                    apply_metrics_to_task(task, metrics)
                    await db.commit()
                    await self._publish_status(task)
            await control_store.set_state(task_id, ControlState.FAILED.value)
        finally:
            # 必须在释放分布式锁之前取消并排空所有子 worker，
            # 防止进程关闭/多实例接管时产生孤儿并发执行与连接池异常。
            if pending:
                for worker_task in pending:
                    worker_task.cancel()
                await asyncio.gather(*pending, return_exceptions=True)
                pending = set()
            if heartbeat is not None:
                heartbeat.cancel()
                await asyncio.gather(heartbeat, return_exceptions=True)
            if run_token is not None:
                await control_store.release_lock(
                    self._task_lock_name(task_id), run_token
                )
            if self._workers.get(task_id) is asyncio.current_task():
                self._workers.pop(task_id, None)
            self._cleanup_locks(task_id)

    async def _heartbeat(self, task_id: int, token: str) -> None:
        """持续续租任务运行锁；区分「锁已易主」与「Redis 瞬断重试」。"""
        ttl = settings.task_run_lock_ttl_seconds
        interval = max(5.0, ttl / 3)
        consecutive_errors = 0
        while True:
            await asyncio.sleep(interval)
            try:
                renewed = await control_store.renew_lock(
                    self._task_lock_name(task_id), token, ttl
                )
            except ControlStoreError as exc:
                consecutive_errors += 1
                logger.warning(
                    "任务运行锁续租遇到瞬时异常（第 %d/3 次）task=%s: %s",
                    consecutive_errors,
                    task_id,
                    exc,
                )
                if consecutive_errors >= 3:
                    logger.error(
                        "任务运行锁连续续租失败，停止续租 task=%s", task_id
                    )
                    return
                continue
            consecutive_errors = 0
            if not renewed:
                logger.error(
                    "任务运行锁续租失败，可能已被其他实例接管 task=%s", task_id
                )
                return

    # ------------------------------------------------------------------ #
    # 单用例重试
    # ------------------------------------------------------------------ #
    async def _run_case_retries(
        self, task_id: int, *, run_token: str | None = None
    ) -> None:
        """顺序消费单用例重试队列，支持在途终止并按实际完成度收口任务状态。"""
        heartbeat: asyncio.Task[None] | None = None
        if run_token is not None:
            heartbeat = asyncio.create_task(self._heartbeat(task_id, run_token))
        cancelled = False
        shutting_down = False
        finalized = False
        current_case_task: asyncio.Task[None] | None = None
        try:
            while True:
                async with self._lock(task_id):
                    if not await self._not_aborted(task_id):
                        self._retry_queues.pop(task_id, None)
                        await self._close_case_retries(
                            task_id,
                            cancelled=cancelled,
                            shutting_down=False,
                            run_token=run_token,
                            heartbeat=heartbeat,
                        )
                        finalized = True
                        break
                    queue = self._retry_queues.get(task_id)
                    if not queue:
                        await self._close_case_retries(
                            task_id,
                            cancelled=cancelled,
                            shutting_down=False,
                            run_token=run_token,
                            heartbeat=heartbeat,
                        )
                        finalized = True
                        break
                    case_id = queue.popleft()
                try:
                    current_case_task = asyncio.create_task(
                        self._retry_one_case(task_id, case_id)
                    )
                    while not current_case_task.done():
                        done, _ = await asyncio.wait(
                            {current_case_task}, timeout=0.5
                        )
                        if done:
                            break
                        if not await self._not_aborted(task_id):
                            current_case_task.cancel()
                            await asyncio.gather(
                                current_case_task, return_exceptions=True
                            )
                            break
                    if not current_case_task.cancelled():
                        exc = current_case_task.exception()
                        if exc is not None:
                            logger.error(
                                "单用例重试执行失败 task=%s case=%s: %s",
                                task_id,
                                case_id,
                                exc,
                                exc_info=exc,
                            )
                except asyncio.CancelledError:
                    if current_case_task is not None and not current_case_task.done():
                        current_case_task.cancel()
                        await asyncio.gather(
                            current_case_task, return_exceptions=True
                        )
                    raise
                except Exception:
                    logger.exception(
                        "单用例重试执行失败 task=%s case=%s", task_id, case_id
                    )
                finally:
                    current_case_task = None
                    async with self._lock(task_id):
                        cases = self._retry_cases.get(task_id)
                        if cases is not None:
                            cases.discard(case_id)
        except asyncio.CancelledError:
            shutting_down = self._shutting_down
            cancelled = not shutting_down
            raise
        finally:
            try:
                if current_case_task is not None and not current_case_task.done():
                    current_case_task.cancel()
                    await asyncio.gather(current_case_task, return_exceptions=True)
                if not finalized:
                    async with self._lock(task_id):
                        await self._close_case_retries(
                            task_id,
                            cancelled=cancelled,
                            shutting_down=shutting_down,
                            run_token=run_token,
                            heartbeat=heartbeat,
                        )
            finally:
                if heartbeat is not None:
                    heartbeat.cancel()
                    await asyncio.gather(heartbeat, return_exceptions=True)
                self._cleanup_locks(task_id)

    async def _close_case_retries(
        self,
        task_id: int,
        *,
        cancelled: bool,
        shutting_down: bool,
        run_token: str | None,
        heartbeat: asyncio.Task[None] | None = None,
    ) -> None:
        """收口单用例重试并清理队列状态；调用方需持有任务内锁。"""
        if heartbeat is not None and not heartbeat.done():
            heartbeat.cancel()
            await asyncio.gather(heartbeat, return_exceptions=True)
        self._retry_queues.pop(task_id, None)
        self._retry_cases.pop(task_id, None)
        prev_status = self._retry_prev_status.pop(task_id, None)
        try:
            await self._finish_case_retry(
                task_id,
                cancelled=cancelled,
                shutting_down=shutting_down,
                previous_status=prev_status,
            )
        finally:
            if run_token is not None:
                await control_store.release_lock(
                    self._task_lock_name(task_id), run_token
                )
            self._retry_mode.discard(task_id)
            if self._workers.get(task_id) is asyncio.current_task():
                self._workers.pop(task_id, None)

    async def _retry_one_case(self, task_id: int, case_id: int) -> None:
        """在当前批次内重跑单条用例：复用执行器，结果作为该用例的最新一次尝试。"""
        async with SessionLocal() as db:
            task = await db.get(BatchTask, task_id)
            if task is None:
                logger.warning("单用例重试任务不存在 task=%s", task_id)
                return
            environment_id = task.environment_id
            enable_self_check = bool(task.enable_self_check)
            attempt_no = (
                int(
                    await db.scalar(
                        select(ExecutionRecord.attempt_no)
                        .where(
                            ExecutionRecord.task_id == task_id,
                            ExecutionRecord.case_id == case_id,
                        )
                        .order_by(ExecutionRecord.id.desc())
                        .limit(1)
                    )
                    or 0
                )
                + 1
            )

        snapshot, version = await self._load_case_snapshot(case_id)
        if snapshot is None:
            logger.warning("单用例重试跳过：用例不存在或已删除 case=%s", case_id)
            return
        await self._publish_status_by_id(task_id)
        execution_id = await CaseExecutor().execute(
            case_id=case_id,
            case_version=version,
            snapshot=snapshot,
            task_id=task_id,
            source=ExecutionSource.RETRY,
            environment_id=environment_id,
            attempt_no=attempt_no,
            enable_self_check=enable_self_check,
        )
        await self._publish_progress(task_id, execution_id, case_id, version)

    async def _finish_case_retry(
        self,
        task_id: int,
        *,
        cancelled: bool,
        shutting_down: bool = False,
        previous_status: str | None = None,
    ) -> None:
        """单用例重试结束后收口任务状态并重算指标。"""
        state = await control_store.get_state(task_id)
        aborted = cancelled or state in {
            ControlState.ABORTING.value,
            ControlState.ABORTED.value,
        }
        async with SessionLocal() as db:
            task = await db.get(BatchTask, task_id)
            if task is None:
                return
            if aborted or shutting_down:
                await self._close_running_executions(
                    db,
                    task_id,
                    "服务关闭导致重试中断" if shutting_down else "任务被终止",
                )
            latest = {r.case_id: r for r in await latest_executions(db, task.id)}
            unfinished = sum(
                1
                for raw in (task.case_ids or [])
                if int(raw) not in latest or latest[int(raw)].status in UNFINISHED_STATUSES
            )
            metrics = await compute_task_metrics(db, task)
            apply_metrics_to_task(task, metrics)
            if shutting_down and not aborted:
                # 进程正常关闭时恢复原终态，不把已完成的批次误写为 ABORTED
                if previous_status == TaskStatus.COMPLETED.value and unfinished == 0:
                    target_status, target_control = (
                        TaskStatus.COMPLETED,
                        ControlState.FINISHED.value,
                    )
                elif previous_status == TaskStatus.FAILED.value:
                    target_status, target_control = (
                        TaskStatus.FAILED,
                        ControlState.FAILED.value,
                    )
                else:
                    target_status, target_control = (
                        TaskStatus.ABORTED,
                        ControlState.ABORTED.value,
                    )
            else:
                target_status, target_control = resolve_case_retry_outcome(
                    aborted=aborted,
                    unfinished_cases=unfinished,
                    previous_status=previous_status,
                )
            task.status = target_status
            task.control_state = target_control
            if target_status == TaskStatus.COMPLETED:
                task.error_message = None
            task.finished_at = now()
            await db.commit()
            await control_store.set_state(task_id, target_control)
            await self._publish_status(task)
        logger.info(
            "单用例重试结束 task=%s status=%s aborted=%s shutting_down=%s",
            task_id,
            target_status,
            aborted,
            shutting_down,
        )

    # ------------------------------------------------------------------ #
    # 连续轮次链与自愈
    # ------------------------------------------------------------------ #
    ROUND_CHAIN_ATTEMPTS = 3
    ROUND_CHAIN_GRACE_SECONDS = 60

    async def _start_next_round(self, task_id: int) -> None:
        """正常完成后发起下一轮；创建/启动失败会退避重试。"""
        for attempt in range(1, self.ROUND_CHAIN_ATTEMPTS + 1):
            try:
                run_id = await self._ensure_next_round(task_id)
            except Exception:
                logger.exception(
                    "连续轮次创建失败 task=%s（第 %d/%d 次）",
                    task_id,
                    attempt,
                    self.ROUND_CHAIN_ATTEMPTS,
                )
            else:
                if run_id is None:
                    return
                status = await self._round_status(run_id)
                if status != TaskStatus.PENDING.value:
                    return
                if self.is_running(run_id) or await self.start(run_id):
                    logger.info("连续轮次已启动 task=%s", run_id)
                    return
                logger.warning(
                    "连续轮次启动未成功，稍后重试 task=%s（第 %d/%d 次）",
                    run_id,
                    attempt,
                    self.ROUND_CHAIN_ATTEMPTS,
                )
            if attempt < self.ROUND_CHAIN_ATTEMPTS:
                await asyncio.sleep(min(2 ** (attempt - 1), 8))
        logger.error("连续轮次自愈未成功，等待后台恢复扫描 task=%s", task_id)

    async def _ensure_next_round(self, task_id: int) -> int | None:
        """幂等派生下一轮：已存在则直接复用；无需派生或计划容器行返回 None。"""
        from billing_qa.services.engine.schedule import clone_next_round

        async with SessionLocal() as db:
            task = await db.get(BatchTask, task_id)
            if task is None or task.status != TaskStatus.COMPLETED:
                return None
            # 计划容器行本身不是执行轮次，绝不能直接派生下一轮（防止幽灵轮次链）
            if is_plan_container(task):
                return None
            total = max(1, int(task.repeat_rounds or 1))
            if total <= 1:
                return None
            current_index = max(1, int(task.round_index or 1))
            plan_id = task.schedule_source_id or task.id
            root = task if plan_id == task.id else await db.get(BatchTask, plan_id)
            periodic = root is not None and root.schedule_type in PERIODIC_SCHEDULE_TYPES
            if not periodic and root is not None and not root.schedule_active:
                logger.info("计划已停止，不再派生下一轮 task=%s plan=%s", task_id, plan_id)
                return None
            if current_index >= total:
                if not periodic and root is not None and root.schedule_active:
                    root.schedule_active = False
                    await db.commit()
                return None
            existing = (
                await db.execute(
                    select(BatchTask.id).where(BatchTask.round_prev_id == task.id)
                )
            ).scalar_one_or_none()
            if existing is not None:
                return int(existing)
            clone = clone_next_round(task, plan_id=plan_id, round_index=current_index + 1)
            db.add(clone)
            try:
                await db.commit()
            except IntegrityError:
                await db.rollback()
                existing = (
                    await db.execute(
                        select(BatchTask.id).where(BatchTask.round_prev_id == task.id)
                    )
                ).scalar_one_or_none()
                if existing is None:
                    raise
                return int(existing)
            logger.info(
                "连续轮次已派生：task=%s 第 %d/%d 轮 → %s",
                task.id,
                current_index + 1,
                total,
                clone.id,
            )
            return int(clone.id)

    @staticmethod
    async def _round_status(run_id: int) -> str | None:
        async with SessionLocal() as db:
            return await db.scalar(select(BatchTask.status).where(BatchTask.id == run_id))

    async def resume_round_chains(self, *, limit: int = 20) -> list[int]:
        """后台自愈：恢复中断的连续轮次链。

        仅扫描真实执行批次（``schedule_type == IMMEDIATE``），排除计划模板根行，
        并在 SQL 中过滤已停链的根任务以防止历史记录占满 ``limit`` 导致饥饿。
        """
        started: list[int] = []
        async with SessionLocal() as db:
            pending_runs = (
                (
                    await db.execute(
                        select(BatchTask)
                        .where(
                            BatchTask.round_prev_id.is_not(None),
                            BatchTask.status == TaskStatus.PENDING.value,
                        )
                        .order_by(BatchTask.id)
                        .limit(limit)
                    )
                )
                .scalars()
                .all()
            )
        for run in pending_runs:
            run_id = int(run.id)
            if self.is_running(run_id):
                continue
            state = await control_store.get_state(run_id)
            if state in {ControlState.ABORTING.value, ControlState.ABORTED.value}:
                await self._abort_pending_run(run_id)
                logger.info("恢复扫描：轮次带终止意图，收口待执行轮次 task=%s", run_id)
                continue
            if not await self._chain_active(run):
                await self._abort_pending_run(run_id)
                logger.info("恢复扫描：计划已停止，跳过并作废待执行轮次 task=%s", run_id)
                continue
            if await self.start(run_id):
                started.append(run_id)
                logger.info("恢复扫描：已启动待执行的轮次 task=%s", run_id)

        child_table = aliased(BatchTask)
        root_table = aliased(BatchTask)
        child_exists = exists().where(child_table.round_prev_id == BatchTask.id)
        grace_deadline = datetime.now() - timedelta(seconds=self.ROUND_CHAIN_GRACE_SECONDS)
        async with SessionLocal() as db:
            # 仅查仍可能继续的活跃轮次链：
            # 1) 自身就是立即多轮根（schedule_source_id IS NULL 且 schedule_active=True）；
            # 2) 由计划派生的子轮次（schedule_source_id 非空），且计划根为周期计划或仍处于激活态。
            active_chain_filter = or_(
                (BatchTask.schedule_source_id.is_(None))
                & (BatchTask.schedule_active.is_(True)),
                (BatchTask.schedule_source_id.is_not(None))
                & (
                    or_(
                        root_table.schedule_type.in_(PERIODIC_SCHEDULE_TYPES),
                        root_table.schedule_active.is_(True),
                    )
                ),
            )
            stalled_ids = (
                await db.execute(
                    select(BatchTask.id)
                    .outerjoin(root_table, root_table.id == BatchTask.schedule_source_id)
                    .where(
                        BatchTask.schedule_type == TaskScheduleType.IMMEDIATE.value,
                        BatchTask.status == TaskStatus.COMPLETED.value,
                        BatchTask.repeat_rounds > BatchTask.round_index,
                        BatchTask.finished_at.is_not(None),
                        BatchTask.finished_at < grace_deadline,
                        ~child_exists,
                        active_chain_filter,
                    )
                    .order_by(BatchTask.id)
                    .limit(limit)
                )
            ).scalars().all()
        for task_id in stalled_ids:
            if not self.is_running(int(task_id)):
                async with SessionLocal() as db:
                    task = await db.get(BatchTask, task_id)
                if task is None or not await self._chain_active(task):
                    logger.info("恢复扫描：计划已停止，跳过补链 task=%s", task_id)
                    continue
                logger.warning("恢复扫描：轮次链中断，补派生下一轮 task=%s", task_id)
                await self._start_next_round(int(task_id))
        return started

    @staticmethod
    async def _chain_active(task: BatchTask) -> bool:
        """轮次链是否仍可继续：周期计划当天批次不受计划启停影响。"""
        if is_plan_container(task):
            return False
        total = max(1, int(task.repeat_rounds or 1))
        if total <= 1:
            return False
        plan_id = task.schedule_source_id or task.id
        async with SessionLocal() as db:
            root = task if plan_id == task.id else await db.get(BatchTask, plan_id)
        if root is None:
            return False
        if root.schedule_type in PERIODIC_SCHEDULE_TYPES:
            return True
        return bool(root.schedule_active)

    async def _abort_pending_run(self, task_id: int) -> None:
        """把无法继续的 PENDING 计划批次收口为已终止，避免恢复扫描反复拉起。"""
        async with SessionLocal() as db:
            fresh = await db.get(BatchTask, task_id)
            if fresh is None or str(fresh.status) != TaskStatus.PENDING.value:
                return
            fresh.status = TaskStatus.ABORTED
            fresh.control_state = ControlState.ABORTED.value
            fresh.finished_at = now()
            fresh.error_message = "计划已停止或带终止意图，待执行批次自动收口"
            await db.commit()
            await self._publish_status(fresh)
        await control_store.set_state(task_id, ControlState.ABORTED.value)

    @staticmethod
    async def _plan_batch_active(run: BatchTask) -> bool:
        """派生批次所属的计划是否仍允许该批次执行。"""
        plan_id = run.schedule_source_id
        if plan_id is None:
            return False
        async with SessionLocal() as db:
            root = await db.get(BatchTask, plan_id)
        if root is None:
            return False
        if root.schedule_type in PERIODIC_SCHEDULE_TYPES:
            return True
        return bool(root.schedule_active)

    async def resume_orphaned_plan_runs(self, *, limit: int = 20) -> list[int]:
        """后台自愈：恢复「已派发但从未启动」的计划批次。"""
        started: list[int] = []
        async with SessionLocal() as db:
            orphans = (
                (
                    await db.execute(
                        select(BatchTask)
                        .where(
                            BatchTask.status == TaskStatus.PENDING.value,
                            BatchTask.round_prev_id.is_(None),
                            BatchTask.schedule_source_id.is_not(None),
                        )
                        .order_by(BatchTask.id)
                        .limit(limit)
                    )
                )
                .scalars()
                .all()
            )
        for run in orphans:
            run_id = int(run.id)
            if self.is_running(run_id):
                continue
            state = await control_store.get_state(run_id)
            if state in {ControlState.ABORTING.value, ControlState.ABORTED.value}:
                await self._abort_pending_run(run_id)
                logger.info("恢复扫描：批次带终止意图，收口派发未启动的批次 task=%s", run_id)
                continue
            if not await self._plan_batch_active(run):
                await self._abort_pending_run(run_id)
                logger.info("恢复扫描：计划已停止，收口派发未启动的批次 task=%s", run_id)
                continue
            if await self.start(run_id):
                started.append(run_id)
                logger.warning("恢复扫描：已启动派发后未启动的计划首轮 task=%s", run_id)

        async with SessionLocal() as db:
            one_shots = (
                (
                    await db.execute(
                        select(BatchTask.id)
                        .where(
                            BatchTask.status == TaskStatus.PENDING.value,
                            BatchTask.schedule_type == TaskScheduleType.SCHEDULED.value,
                            BatchTask.last_run_at.is_not(None),
                        )
                        .order_by(BatchTask.id)
                        .limit(limit)
                    )
                )
                .scalars()
                .all()
            )
        for task_id in one_shots:
            task_id = int(task_id)
            if self.is_running(task_id):
                continue
            state = await control_store.get_state(task_id)
            if state in {ControlState.ABORTING.value, ControlState.ABORTED.value}:
                await self._abort_pending_run(task_id)
                logger.info(
                    "恢复扫描：一次性计划带终止意图，收口待执行计划 task=%s", task_id
                )
                continue
            if await self.start(task_id):
                started.append(task_id)
                logger.warning("恢复扫描：已启动派发后未启动的一次性定时计划 task=%s", task_id)
        return started

    async def _select_case_ids(
        self,
        db: AsyncSession,
        task: BatchTask,
        retry_failed: bool = False,
        resume: bool = False,
    ) -> list[int]:
        """按本次启动的语义挑选要执行的用例。"""
        case_ids = [int(item) for item in (task.case_ids or [])]
        latest = {record.case_id: record for record in await latest_executions(db, task.id)}

        def needs_run(record: LatestExecutionSummary | None) -> bool:
            if record is None or record.status in {
                ExecutionStatus.RUNNING.value,
                ExecutionStatus.PENDING.value,
            }:
                return True
            if resume:
                return record.status in UNFINISHED_STATUSES
            if retry_failed:
                return record.status in RETRYABLE_STATUSES
            return False

        return [case_id for case_id in case_ids if needs_run(latest.get(case_id))]

    @staticmethod
    async def _attempt_bases(db: AsyncSession, task_id: int) -> dict[int, int]:
        """每个用例当前的最大尝试次数，续跑时从其后继续编号。"""
        rows = (
            await db.execute(
                select(
                    ExecutionRecord.case_id,
                    func.max(ExecutionRecord.attempt_no),
                )
                .where(ExecutionRecord.task_id == task_id)
                .group_by(ExecutionRecord.case_id)
            )
        ).all()
        return {int(case_id): int(attempt or 0) for case_id, attempt in rows}

    @staticmethod
    async def _load_error_kind(execution_id: int) -> str | None:
        async with SessionLocal() as db:
            return await db.scalar(
                select(ExecutionRecord.error_kind).where(
                    ExecutionRecord.id == execution_id
                )
            )

    @staticmethod
    async def _not_aborted(task_id: int) -> bool:
        """返回 False 表示任务已进入终止流程。"""
        state = await control_store.get_state(task_id)
        return state not in {ControlState.ABORTING.value, ControlState.ABORTED.value}

    @staticmethod
    async def _interruptible_sleep(task_id: int, seconds: float) -> bool:
        """可被终止打断的退避等待。"""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + max(0.0, seconds)
        while True:
            state = await control_store.get_state(task_id)
            if state in {ControlState.ABORTING.value, ControlState.ABORTED.value}:
                return False
            remaining = deadline - loop.time()
            if remaining <= 0:
                return True
            await asyncio.sleep(min(remaining, 0.4))

    @staticmethod
    async def _load_case_snapshot(case_id: int) -> tuple[dict[str, Any] | None, int]:
        async with SessionLocal() as db:
            case_row = (
                await db.execute(
                    select(TestCase.deleted_at, TestCase.current_version).where(
                        TestCase.id == case_id
                    )
                )
            ).one_or_none()
            if case_row is None or case_row.deleted_at is not None:
                return None, 0
            revision = (
                await db.execute(
                    select(TestCaseRevision).where(
                        TestCaseRevision.case_id == case_id,
                        TestCaseRevision.version == case_row.current_version,
                    )
                )
            ).scalar_one_or_none()
            if revision is not None:
                return revision.snapshot, revision.version
            case = await db.get(TestCase, case_id)
            if case is None:
                return None, 0
            return build_snapshot(case), case_row.current_version

    async def _publish_progress(
        self, task_id: int, execution_id: int, case_id: int, case_version: int
    ) -> None:
        # 按任务串行化进度回写与推送，避免高并发下进度回退或终态后推送陈旧 RUNNING。
        async with self._progress_lock(task_id), SessionLocal() as db:
            task = await db.get(BatchTask, task_id)
            if task is None:
                return
            # 任务若已进入终态，跳过进度事件以免覆盖终态快照
            if str(task.status) in TASK_TERMINAL_STATUSES:
                return
            metrics = await compute_task_metrics(db, task)
            apply_metrics_to_task(task, metrics)
            await db.commit()
            record = (
                await db.execute(
                    select(
                        ExecutionRecord.id,
                        ExecutionRecord.task_id,
                        ExecutionRecord.case_id,
                        ExecutionRecord.source,
                        ExecutionRecord.status,
                        ExecutionRecord.attempt_no,
                        ExecutionRecord.error_kind,
                        ExecutionRecord.pass_flag,
                        ExecutionRecord.total_score,
                        ExecutionRecord.case_version,
                        ExecutionRecord.turns_used,
                        ExecutionRecord.latency_ms,
                        ExecutionRecord.ttft_ms,
                        ExecutionRecord.started_at,
                        ExecutionRecord.finished_at,
                    ).where(ExecutionRecord.id == execution_id)
                )
            ).one_or_none()
            item: CaseExecutionItem | None = None
            if record is not None:
                case_code = case_name = None
                case_row = (
                    await db.execute(
                        select(TestCase.code, TestCase.name).where(
                            TestCase.id == record.case_id
                        )
                    )
                ).one_or_none()
                if case_row is not None:
                    case_code, case_name = case_row
                item = CaseExecutionItem(
                    id=record.id,
                    task_id=record.task_id,
                    case_id=record.case_id,
                    case_code=case_code,
                    case_name=case_name,
                    source=record.source,
                    status=record.status,
                    attempt_no=record.attempt_no,
                    error_kind=record.error_kind,
                    pass_flag=record.pass_flag,
                    total_score=record.total_score,
                    case_version=record.case_version,
                    turns_used=record.turns_used,
                    latency_ms=record.latency_ms,
                    ttft_ms=record.ttft_ms,
                    started_at=record.started_at,
                    finished_at=record.finished_at,
                )
            event = TaskProgressEvent(
                type="progress",
                task_id=task.id,
                status=task.status,
                control_state=task.control_state,
                progress=metrics.progress,
                finished_cases=metrics.finished_cases,
                total_cases=metrics.total_cases,
                pass_count=metrics.status_distribution.PASS,
                fail_count=metrics.status_distribution.FAIL
                + metrics.status_distribution.REPETITION_ABORT,
                error_count=metrics.status_distribution.ERROR,
                max_turns_count=metrics.status_distribution.MAX_TURNS_EXCEEDED,
                metrics=metrics,
                retrying_cases=self.retrying_case_ids(task.id),
                execution=item,
                timestamp=datetime.now(),
            )
            await control_store.set_progress(
                task_id,
                {
                    "progress": metrics.progress,
                    "finished": metrics.finished_cases,
                    "total": metrics.total_cases,
                    "status": task.status,
                },
            )
            await event_bus.publish(task_id, event.model_dump(mode="json"))

    async def _publish_status(self, task: BatchTask) -> None:
        await self._publish_status_for(task.id)

    async def _publish_status_for(self, task_id: int) -> None:
        async with SessionLocal() as db:
            fresh = await db.get(BatchTask, task_id)
            if fresh is None:
                return
            metrics = await compute_task_metrics(db, fresh)
            event = TaskProgressEvent(
                type="status",
                task_id=fresh.id,
                status=fresh.status,
                control_state=fresh.control_state,
                progress=metrics.progress,
                finished_cases=metrics.finished_cases,
                total_cases=metrics.total_cases,
                pass_count=metrics.status_distribution.PASS,
                fail_count=metrics.status_distribution.FAIL
                + metrics.status_distribution.REPETITION_ABORT,
                error_count=metrics.status_distribution.ERROR,
                max_turns_count=metrics.status_distribution.MAX_TURNS_EXCEEDED,
                metrics=metrics,
                retrying_cases=self.retrying_case_ids(fresh.id),
                message=fresh.error_message,
                timestamp=datetime.now(),
            )
            await event_bus.publish(fresh.id, event.model_dump(mode="json"))

    async def _publish_status_by_id(self, task_id: int) -> None:
        async with SessionLocal() as db:
            if (
                await db.scalar(select(BatchTask.id).where(BatchTask.id == task_id))
            ) is None:
                return
        await self._publish_status_for(task_id)

    @staticmethod
    async def _close_running_executions(
        db: AsyncSession, task_id: int, message: str = "任务被终止"
    ) -> None:
        """把未完成的执行记录（执行中/排队中）一并收口为已终止。"""
        await db.execute(
            update(ExecutionRecord)
            .where(
                ExecutionRecord.task_id == task_id,
                ExecutionRecord.status.in_(
                    [ExecutionStatus.RUNNING.value, ExecutionStatus.PENDING.value]
                ),
            )
            .values(
                status=ExecutionStatus.ABORTED.value,
                pass_flag=False,
                error_message=message,
                finished_at=now(),
            )
        )


scheduler = BatchScheduler()
