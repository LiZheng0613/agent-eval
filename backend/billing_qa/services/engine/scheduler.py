"""批量任务调度器：并发控制、QPS 限流、终止、断点重跑。"""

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
from billing_qa.core.control_store import control_store
from billing_qa.core.event_bus import event_bus
from billing_qa.core.logging import get_logger
from billing_qa.core.rate_limiter import QpsLimiter
from billing_qa.db.base import now
from billing_qa.db.session import SessionLocal
from billing_qa.models.enums import ExecutionSource, ExecutionStatus, TaskScheduleType, TaskStatus
from billing_qa.models.execution import ExecutionRecord
from billing_qa.models.task import BatchTask
from billing_qa.models.task_retry import CaseRetryRequest
from billing_qa.models.test_case import TestCase, TestCaseRevision
from billing_qa.schemas.case import CaseExecutionItem
from billing_qa.schemas.task import ExecutionProgressEvent, TaskProgressEvent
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
from billing_qa.services.engine.runtime_config import (
    DynamicSemaphore,
    TaskRuntimeConfig,
)
from billing_qa.services.engine.task_state import is_run as task_is_run
from billing_qa.services.revision.snapshot import build_snapshot

logger = get_logger(__name__)

RETRYABLE_STATUSES = {
    ExecutionStatus.FAIL,
    ExecutionStatus.ERROR,
    ExecutionStatus.MAX_TURNS_EXCEEDED,
    ExecutionStatus.REPETITION_ABORT,
    ExecutionStatus.ABORTED,
}

# 未完成状态：续做只补跑这些用例，已有最终判定的用例保持原结果。
UNFINISHED_STATUSES = {"RUNNING", "PENDING", "ABORTED"}


def control_state_for_status(status: str) -> str:
    return {
        TaskStatus.COMPLETED.value: "FINISHED",
        TaskStatus.FAILED.value: "FAILED",
        TaskStatus.ABORTED.value: "ABORTED",
        TaskStatus.RUNNING.value: "RUNNING",
        TaskStatus.PENDING.value: "RUNNING",
        TaskStatus.SCHEDULED.value: "RUNNING",
    }.get(str(status), "RUNNING")


class BatchScheduler:
    def __init__(self) -> None:
        self._workers: dict[int, asyncio.Task[None]] = {}
        # 进程内运行 token：start/adopt 在创建 worker 前占位，_run 入口校验，
        # 防止第二个执行器覆盖 _workers 映射造成重复执行。
        self._run_tokens: dict[int, str] = {}
        self._locks: dict[int, asyncio.Lock] = {}
        # 单用例重试队列：同一任务允许连续提交多条用例，由同一个 worker
        # 顺序执行，保持「同一任务同时只有一个执行 worker」的既有约束。
        self._retry_queues: dict[int, deque[int]] = {}
        self._retry_cases: dict[int, set[int]] = {}
        self._retry_mode: set[int] = set()
        # 单用例重试前的任务状态：重试结束后若整批仍有未完成用例，需要恢复原状态，
        # 不能把「只重跑了一条用例」误报成整批 COMPLETED。
        self._retry_origin: dict[int, tuple[str, str, str | None]] = {}

    def _lock(self, task_id: int) -> asyncio.Lock:
        lock = self._locks.get(task_id)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[task_id] = lock
        return lock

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
        """当前排队中或执行中的单用例重试 id（只反映本进程缓存）。"""
        return sorted(self._retry_cases.get(task_id, set()))

    async def retrying_case_ids_db(self, task_id: int) -> list[int]:
        """从持久化队列读取活跃重试（跨实例可见）。"""
        async with SessionLocal() as db:
            rows = (
                await db.execute(
                    select(CaseRetryRequest.case_id)
                    .where(
                        CaseRetryRequest.task_id == task_id,
                        CaseRetryRequest.status.in_(["QUEUED", "RUNNING"]),
                    )
                    .order_by(CaseRetryRequest.case_id)
                )
            ).scalars().all()
        return [int(item) for item in rows]

    @staticmethod
    async def _enqueue_retry_request(task_id: int, case_id: int) -> bool:
        """写入持久化重试请求；已有同用例活跃请求时返回 False。"""
        async with SessionLocal() as db:
            db.add(
                CaseRetryRequest(
                    task_id=task_id,
                    case_id=case_id,
                    status="QUEUED",
                )
            )
            try:
                await db.commit()
            except IntegrityError:
                await db.rollback()
                return False
        return True

    @staticmethod
    async def _claim_retry_request(task_id: int, case_id: int) -> bool:
        """原子地把 QUEUED 请求置为 RUNNING；已被其他 worker 领取则返回 False。"""
        async with SessionLocal() as db:
            latest_id = (
                select(CaseRetryRequest.id)
                .where(
                    CaseRetryRequest.task_id == task_id,
                    CaseRetryRequest.case_id == case_id,
                    CaseRetryRequest.status == "QUEUED",
                )
                .order_by(CaseRetryRequest.id.desc())
                .limit(1)
                .scalar_subquery()
            )
            result = await db.execute(
                update(CaseRetryRequest)
                .where(CaseRetryRequest.id == latest_id)
                .values(status="RUNNING", started_at=now())
            )
            await db.commit()
            return bool(result.rowcount)

    @staticmethod
    async def _mark_retry_request(task_id: int, case_id: int, status: str) -> None:
        async with SessionLocal() as db:
            conditions = [
                CaseRetryRequest.task_id == task_id,
                CaseRetryRequest.case_id == case_id,
            ]
            if status in {"DONE", "ABORTED"}:
                # 只收口本次 worker 正在执行的请求，避免误改之后新排队的请求。
                conditions.append(CaseRetryRequest.status == "RUNNING")
            row = await db.scalar(
                select(CaseRetryRequest)
                .where(*conditions)
                .order_by(CaseRetryRequest.id.desc())
                .limit(1)
            )
            if row is None:
                return
            row.status = status
            if status == "RUNNING" and row.started_at is None:
                row.started_at = now()
            if status in {"DONE", "ABORTED"}:
                row.finished_at = now()
            await db.commit()

    def _task_lock_name(self, task_id: int) -> str:
        return control_store.lock_key(task_id)

    async def _acquire_run_lease(self, task_id: int, token: str) -> bool:
        """数据库级运行租约：同一任务同时只允许一个执行器。"""
        async with SessionLocal() as db:
            current = now()
            lease_until = current + timedelta(
                seconds=max(10.0, float(settings.task_run_lock_ttl_seconds))
            )
            result = await db.execute(
                update(BatchTask)
                .where(
                    BatchTask.id == task_id,
                    or_(
                        BatchTask.run_token.is_(None),
                        BatchTask.run_lease_until.is_(None),
                        BatchTask.run_lease_until < current,
                        BatchTask.run_token == token,
                    ),
                )
                .values(run_token=token, run_lease_until=lease_until)
            )
            await db.commit()
            return bool(result.rowcount)

    async def _renew_run_lease(self, task_id: int, token: str) -> bool:
        async with SessionLocal() as db:
            result = await db.execute(
                update(BatchTask)
                .where(BatchTask.id == task_id, BatchTask.run_token == token)
                .values(
                    run_lease_until=now()
                    + timedelta(
                        seconds=max(
                            10.0, float(settings.task_run_lock_ttl_seconds)
                        )
                    )
                )
            )
            await db.commit()
            return bool(result.rowcount)

    @staticmethod
    async def _release_run_lease(task_id: int, token: str) -> None:
        async with SessionLocal() as db:
            await db.execute(
                update(BatchTask)
                .where(BatchTask.id == task_id, BatchTask.run_token == token)
                .values(run_token=None, run_lease_until=None)
            )
            await db.commit()

    @staticmethod
    async def _owns_run_lease(task_id: int, token: str) -> bool:
        async with SessionLocal() as db:
            return (
                await db.scalar(
                    select(BatchTask.run_token).where(BatchTask.id == task_id)
                )
                == token
            )

    # ------------------------------------------------------------------ #
    # 生命周期
    # ------------------------------------------------------------------ #
    async def start(
        self, task_id: int, *, retry_failed: bool = False, resume: bool = False
    ) -> bool:
        async with self._lock(task_id):
            if self.is_running(task_id):
                return False
            # 状态守卫：普通启动只接受 PENDING；重跑/续做走显式语义。
            async with SessionLocal() as db:
                task = await db.get(BatchTask, task_id)
                if task is None:
                    return False
                if retry_failed:
                    allowed = {
                        TaskStatus.COMPLETED.value,
                        TaskStatus.ABORTED.value,
                        TaskStatus.FAILED.value,
                    }
                elif resume:
                    allowed = {TaskStatus.ABORTED.value, TaskStatus.FAILED.value}
                else:
                    allowed = {TaskStatus.PENDING.value}
                if str(task.status) not in allowed:
                    return False
                if not (retry_failed or resume) and not task_is_run(task):
                    return False
                if not (retry_failed or resume):
                    state = await control_store.get_state(task_id)
                    # ABORTED 已是终态，不再拉起；ABORTING 允许启动，让 worker
                    # 走统一的“带终止意图”收口路径，避免卡在 PENDING。
                    if state == "ABORTED":
                        return False
                if task.start_requested_at is None:
                    task.start_requested_at = now()
                    await db.commit()
            token = uuid.uuid4().hex
            if not await control_store.acquire_lock(
                self._task_lock_name(task_id), token, settings.task_run_lock_ttl_seconds
            ):
                logger.warning("任务已由其他实例执行，跳过启动 task=%s", task_id)
                return False
            if self._run_tokens.get(task_id) or self.is_running(task_id):
                await control_store.release_lock(self._task_lock_name(task_id), token)
                return False
            if not await self._acquire_run_lease(task_id, token):
                await control_store.release_lock(self._task_lock_name(task_id), token)
                logger.info("数据库运行租约被占用，跳过启动 task=%s", task_id)
                return False
            self._run_tokens[task_id] = token
            worker = asyncio.create_task(
                self._run(task_id, retry_failed, resume, run_token=token)
            )
            self._workers[task_id] = worker
        return True

    async def retry_case(self, task_id: int, case_id: int) -> bool:
        """提交单用例重试；同一任务可连续提交多条用例。

        与 :meth:`start` 互斥（整批执行期间不允许单用例重试），但多条单用例
        重试互不阻塞：新提交的用例进入队列，由同一个 worker 顺序执行；全部
        结束后按用例最新一次结果重算指标并收口为 COMPLETED。返回 False 表示
        整批任务正在运行、该用例已提交，或任务已进入终止流程。
        """
        async with self._lock(task_id):
            if self.is_batch_running(task_id):
                return False
            if task_id in self._retry_mode:
                # 已有重试 worker 在消费队列：新用例直接入队，不打断当前执行。
                if not await self._not_aborted(task_id):
                    return False
                if case_id in self._retry_cases.get(task_id, set()):
                    return False
                if not await self._enqueue_retry_request(task_id, case_id):
                    return False
                self._retry_cases.setdefault(task_id, set()).add(case_id)
                self._retry_queues.setdefault(task_id, deque()).append(case_id)
                logger.info("单用例重试已加入队列 task=%s case=%s", task_id, case_id)
                return True
            token = uuid.uuid4().hex
            if not await control_store.acquire_lock(
                self._task_lock_name(task_id), token, settings.task_run_lock_ttl_seconds
            ):
                logger.warning("任务已由其他实例执行，跳过单用例重试 task=%s", task_id)
                return False
            # 先落库重试请求，再改任务状态：避免“任务已 RUNNING 但请求未入队”
            # 导致崩溃后无人消费。重复活跃请求返回 False 时继续，由 worker 领取。
            try:
                await self._enqueue_retry_request(task_id, case_id)
            except Exception:
                await control_store.release_lock(self._task_lock_name(task_id), token)
                raise
            async with SessionLocal() as db:
                task = await db.scalar(
                    select(BatchTask)
                    .where(BatchTask.id == task_id)
                    .with_for_update()
                )
                if task is None:
                    await control_store.release_lock(self._task_lock_name(task_id), token)
                    return False
                state = await control_store.get_state(task_id)
                if state == "ABORTING":
                    # 与终止指令竞态：保持终止语义，回滚刚写入的 RUNNING
                    # 并收口，不把控制面翻转回去。
                    task.status = TaskStatus.ABORTED
                    task.control_state = "ABORTED"
                    task.finished_at = now()
                    await db.commit()
                    await self._mark_retry_request(task_id, case_id, "ABORTED")
                    await control_store.set_state(task_id, "ABORTED")
                    await control_store.release_lock(self._task_lock_name(task_id), token)
                    logger.info("单用例重试与终止指令竞态，保持终止 task=%s", task_id)
                    return False
                self._retry_origin[task_id] = (
                    str(task.status),
                    str(task.control_state),
                    task.error_message,
                )
                task.status = TaskStatus.RUNNING
                task.control_state = "RUNNING"
                task.started_at = task.started_at or now()
                task.finished_at = None
                await db.commit()
            if not await control_store.transition(
                task_id,
                "RUNNING",
                expected={None, "RUNNING", "FINISHED", "FAILED", "ABORTED"},
            ):
                self._retry_origin.pop(task_id, None)
                await self._mark_retry_request(task_id, case_id, "ABORTED")
                await control_store.release_lock(self._task_lock_name(task_id), token)
                return False
            self._retry_mode.add(task_id)
            self._retry_cases[task_id] = {case_id}
            self._retry_queues[task_id] = deque([case_id])
            worker = asyncio.create_task(
                self._run_case_retries(task_id, run_token=token)
            )
            self._workers[task_id] = worker
        logger.info("单用例重试已启动 task=%s case=%s", task_id, case_id)
        return True

    async def abort(self, task_id: int) -> None:
        # 先写终止意图；若控制面已是终态，说明任务已结束，不覆盖。
        await control_store.transition(
            task_id, "ABORTING", expected={None, "RUNNING"}
        )
        if self.is_running(task_id):
            # 本实例持有 worker：等 worker 在下一次控制面轮询时自行收口。
            logger.info("任务终止指令已下发 task=%s", task_id)
            return

        # 本实例没有 worker 时，必须先确认没有其他实例持有运行锁：
        # 否则直接把 DB 改成 ABORTED 会把其他实例正在跑的任务覆盖掉。
        lock_name = self._task_lock_name(task_id)
        token = uuid.uuid4().hex
        if not await control_store.acquire_lock(
            lock_name, token, settings.task_run_lock_ttl_seconds
        ):
            logger.info(
                "任务由其他实例执行，终止指令已下发，等待持有方收口 task=%s", task_id
            )
            return
        try:
            async with SessionLocal() as db:
                task = await db.scalar(
                    select(BatchTask)
                    .where(BatchTask.id == task_id)
                    .with_for_update()
                )
                if task is None:
                    return
                if str(task.status) not in {
                    TaskStatus.PENDING.value,
                    TaskStatus.RUNNING.value,
                }:
                    # 已完成/失败的批次不能被终止回写；把控制面对账到真实终态。
                    await db.commit()
                    await control_store.transition(
                        task_id,
                        control_state_for_status(str(task.status)),
                        expected={None, "ABORTING", "RUNNING"},
                    )
                    return
                task.status = TaskStatus.ABORTED
                task.control_state = "ABORTED"
                task.finished_at = now()
                metrics = await compute_task_metrics(db, task)
                apply_metrics_to_task(task, metrics)
                await db.commit()
                closed = await self._close_running_executions(db, task_id)
                await db.commit()
                await self._publish_aborted_executions(closed)
                await self._publish_status(task)
            # 落库完成后把控制面定稿为 ABORTED，避免 ABORTING 永久残留——
            # ABORTING 只应表示「仍在下发的终止意图」。
            await control_store.set_state(task_id, "ABORTED")
        finally:
            await control_store.release_lock(lock_name, token)
        logger.info("任务终止指令已下发 task=%s", task_id)

    async def shutdown(self) -> None:
        tokens = dict(self._run_tokens)
        workers = list(self._workers.values())
        for worker in workers:
            worker.cancel()
        if workers:
            await asyncio.gather(*workers, return_exceptions=True)
        # worker 若在启动前被取消，finally 不会执行，这里兜底释放数据库租约。
        for task_id, token in tokens.items():
            await self._release_run_lease(task_id, token)
        self._run_tokens.clear()
        self._workers.clear()

    async def recover_interrupted_tasks(self) -> int:
        """服务重启后恢复中断的任务。

        - 用户已明确终止（控制面 ABORTING/ABORTED）的任务：保持终止语义，
          连同历史 ``PAUSED`` 数据一并收口为已终止；
        - 其余 RUNNING 任务：先收口在途执行记录（保留审计痕迹），再自动
          续做；拿不到运行锁（其他实例持有 / 上个进程的锁尚未过期）时先
          跳过，由后台轮询（:meth:`adopt_interrupted_tasks`）在锁过期后接管。

        返回本次处理（续做 + 收口）的任务数。
        """
        async with SessionLocal() as db:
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
                    # 未接管：区分「带终止意图被收口为 ABORTED」与「锁被其他实例持有跳过」
                    async with SessionLocal() as db:
                        fresh_status = await db.scalar(
                            select(BatchTask.status).where(BatchTask.id == task.id)
                        )
                    if fresh_status == TaskStatus.ABORTED.value:
                        closed += 1
                continue
            # 历史 PAUSED 数据：状态已从产品移除，直接收口
            async with SessionLocal() as db:
                fresh = await db.get(BatchTask, task.id)
                if fresh is None or str(fresh.status) == TaskStatus.RUNNING.value:
                    continue
                fresh.status = TaskStatus.ABORTED
                fresh.control_state = "ABORTED"
                fresh.finished_at = fresh.finished_at or now()
                fresh.error_message = "历史暂停任务已收口为终止"
                aborted_ids = await self._close_running_executions(
                    db, fresh.id, "服务重启导致执行中断"
                )
                metrics = await compute_task_metrics(db, fresh)
                apply_metrics_to_task(fresh, metrics)
                await db.commit()
                await self._publish_aborted_executions(aborted_ids)
            await control_store.set_state(task.id, "ABORTED")
            closed += 1
        if resumed or closed:
            logger.info(
                "重启恢复完成：自动续做 %d 个，收口为已终止 %d 个", resumed, closed
            )
        return resumed + closed

    async def adopt_interrupted_task(self, task_id: int) -> bool:
        """接管一个被服务重启中断的 RUNNING 任务并自动续做。

        顺序很关键：**先拿分布式运行锁，再收口在途记录**，避免把另一个
        实例正在推进的执行误标为终止。返回 False 表示未接管（任务不存在 /
        状态已变化 / 已有终止意图 / 锁被其他实例持有）。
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
                async with SessionLocal() as db:
                    task = await db.scalar(
                        select(BatchTask)
                        .where(BatchTask.id == task_id)
                        .with_for_update()
                    )
                    if task is None or str(task.status) != TaskStatus.RUNNING.value:
                        return False
                    active_retry = await db.scalar(
                        select(CaseRetryRequest.id)
                        .where(
                            CaseRetryRequest.task_id == task_id,
                            CaseRetryRequest.status.in_(["QUEUED", "RUNNING"]),
                        )
                        .limit(1)
                    )
                    if active_retry is not None:
                        # 该任务有未完成的单用例重试：由 resume_case_retries
                        # 按重试队列恢复，不能当成整批 RESUME 重新执行。
                        logger.info(
                            "任务存在活跃单用例重试，跳过整批接管 task=%s", task_id
                        )
                        return False
                    state = await control_store.get_state(task_id)
                    if state in {"ABORTING", "ABORTED"}:
                        # 用户在重启前已明确终止：保持终止语义，不自动拉起
                        task.status = TaskStatus.ABORTED
                        task.control_state = "ABORTED"
                        task.finished_at = task.finished_at or now()
                        task.error_message = "服务重启时任务正在终止，已保持终止状态"
                        closed = await self._close_running_executions(
                            db, task_id, "服务重启导致执行中断"
                        )
                        metrics = await compute_task_metrics(db, task)
                        apply_metrics_to_task(task, metrics)
                        await db.commit()
                        await self._publish_aborted_executions(closed)
                        await control_store.set_state(task_id, "ABORTED")
                        logger.info(
                            "重启恢复：任务带终止意图，已收口为已终止 task=%s", task_id
                        )
                        return False
                    if not await control_store.transition(
                        task_id,
                        "RUNNING",
                        expected={None, "RUNNING", "FINISHED", "FAILED"},
                    ):
                        # 终止意图在接管窗口内到达：不要拉起 worker。
                        task.status = TaskStatus.ABORTED
                        task.control_state = "ABORTED"
                        task.finished_at = task.finished_at or now()
                        task.error_message = "接管前收到终止指令，已保持终止状态"
                        await db.commit()
                        await control_store.set_state(task_id, "ABORTED")
                        return False
                    # 中断续做：把在途记录收口为 ABORTED（保留审计痕迹），
                    # 续做时这些用例会被重新执行，最终结果不残留终止态。
                    closed = await self._close_running_executions(
                        db, task_id, "服务重启导致执行中断"
                    )
                    task.control_state = "RUNNING"
                    task.error_message = None
                    task.finished_at = None
                    metrics = await compute_task_metrics(db, task)
                    apply_metrics_to_task(task, metrics)
                    await db.commit()
                    await self._publish_aborted_executions(closed)
                await control_store.set_state(task_id, "RUNNING")
                if self._run_tokens.get(task_id) or self.is_running(task_id):
                    await control_store.release_lock(lock_name, token)
                    return False
                if not await self._acquire_run_lease(task_id, token):
                    await control_store.release_lock(lock_name, token)
                    logger.info("数据库运行租约被占用，跳过接管 task=%s", task_id)
                    return False
                self._run_tokens[task_id] = token
                worker = asyncio.create_task(
                    self._run(task_id, False, True, run_token=token)
                )
                self._workers[task_id] = worker
                adopted = True
                logger.warning("重启恢复：已自动续做中断任务 task=%s", task_id)
                return True
            finally:
                if not adopted:
                    # 未成功接管时归还锁（成功时锁移交 worker 心跳续租）
                    await control_store.release_lock(lock_name, token)

    async def adopt_interrupted_tasks(self, *, limit: int = 20) -> list[int]:
        """周期自愈：接管无人推进的 RUNNING 任务。

        覆盖启动恢复时锁尚未过期而跳过的任务；多实例下靠分布式运行锁
        互斥，健康实例持有锁时自动跳过。
        """
        adopted: list[int] = []
        async with SessionLocal() as db:
            rows = (
                (
                    await db.execute(
                        select(BatchTask.id)
                        .where(BatchTask.status == TaskStatus.RUNNING.value)
                        .order_by(BatchTask.id)
                        .limit(limit)
                    )
                )
                .scalars()
                .all()
            )
        for task_id in rows:
            if self.is_running(int(task_id)) or int(task_id) in self._retry_mode:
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
        if run_token is None or self._run_tokens.get(task_id) != run_token:
            logger.warning(
                "忽略重复执行器 task=%s token=%s current=%s",
                task_id,
                run_token,
                self._run_tokens.get(task_id),
            )
            return
        if not await self._owns_run_lease(task_id, run_token):
            logger.warning("运行租约不匹配，忽略执行 task=%s", task_id)
            if self._run_tokens.get(task_id) == run_token:
                self._run_tokens.pop(task_id, None)
            if self._workers.get(task_id) is asyncio.current_task():
                self._workers.pop(task_id, None)
            return
        heartbeat: asyncio.Task[None] | None = None
        runtime_refresher: asyncio.Task[None] | None = None
        if run_token is not None:
            heartbeat = asyncio.create_task(self._heartbeat(task_id, run_token))
        worker_tasks: list[asyncio.Task[None]] = []

        async def cancel_workers() -> None:
            """取消并等待本任务派生的用例 worker，避免任务收口后它们继续写库。"""
            for worker_task in worker_tasks:
                if not worker_task.done():
                    worker_task.cancel()
            if worker_tasks:
                await asyncio.gather(*worker_tasks, return_exceptions=True)

        try:
            async with SessionLocal() as db:
                task = await db.get(BatchTask, task_id)
                if task is None:
                    logger.warning("任务不存在 task=%s", task_id)
                    return
                case_ids = await self._select_case_ids(
                    db, task, retry_failed=retry_failed, resume=resume
                )
                attempt_bases = await self._attempt_bases(db, task.id)
                task.total_cases = len(task.case_ids or [])
                if not case_ids:
                    state = await control_store.get_state(task_id)
                    aborted = state in {"ABORTING", "ABORTED"}
                    if aborted:
                        closed = await self._close_running_executions(db, task_id)
                        task.status = TaskStatus.ABORTED
                        task.control_state = "ABORTED"
                    else:
                        closed = []
                        task.status = TaskStatus.COMPLETED
                        task.control_state = "FINISHED"
                        task.error_message = None
                    task.finished_at = now()
                    metrics = await compute_task_metrics(db, task)
                    apply_metrics_to_task(task, metrics)
                    await db.commit()
                    await self._publish_aborted_executions(closed)
                    await control_store.set_state(
                        task_id, "ABORTED" if aborted else "FINISHED"
                    )
                    await self._publish_status(task)
                    return
                task.status = TaskStatus.RUNNING
                task.control_state = "RUNNING"
                task.started_at = task.started_at or now()
                task.finished_at = None
                task.error_message = None
                await db.commit()
                environment_id = task.environment_id
                # 初始值从任务行读取；执行期间由 runtime_refresher 周期热更新。
                runtime = TaskRuntimeConfig.from_task(task)
                task_name = task.name

            # 续做 / 失败重跑写入不同来源，Trace 与导出可区分本次补跑的性质；
            # 自动重试仍统一记为 RETRY。
            base_source = (
                ExecutionSource.RESUME
                if resume
                else ExecutionSource.RETRY
                if retry_failed
                else ExecutionSource.BATCH
            )

            # 启动过程中可能到达终止指令（如恢复扫描与本轮启动竞态、或用户
            # 对刚入队的任务点终止）：控制面出现 ABORTING 即保持终止语义，
            # 收口退出，不把控制面翻转回 RUNNING 擦掉终止意图。
            if await control_store.get_state(task_id) == "ABORTING":
                async with SessionLocal() as db:
                    task = await db.get(BatchTask, task_id)
                    if task is not None:
                        task.status = TaskStatus.ABORTED
                        task.control_state = "ABORTED"
                        task.finished_at = now()
                        task.error_message = "启动过程中收到终止指令，保持终止状态"
                        metrics = await compute_task_metrics(db, task)
                        apply_metrics_to_task(task, metrics)
                        await db.commit()
                        await control_store.set_state(task_id, "ABORTED")
                        await self._publish_status(task)
                logger.info("任务启动过程中收到终止指令，保持终止 task=%s", task_id)
                return

            await control_store.set_state(task_id, "RUNNING")
            await self._publish_status_by_id(task_id)
            logger.info(
                "任务开始 task=%s(%s) cases=%d concurrency=%d qps=%.1f "
                "retry_on_error=%s max_error_retries=%d "
                "retry_on_env=%s max_env_retries=%d",
                task_id,
                task_name,
                len(case_ids),
                runtime.concurrency,
                runtime.qps_limit,
                runtime.retry_on_error,
                runtime.max_error_retries,
                runtime.retry_on_env_error,
                runtime.max_env_retries,
            )

            semaphore = DynamicSemaphore(runtime.concurrency)
            limiter = QpsLimiter(runtime.qps_limit)
            runtime_refresher = asyncio.create_task(
                self._refresh_runtime_config(task_id, runtime, semaphore, limiter)
            )

            async def worker(case_id: int) -> None:
                async with semaphore:
                    attempt = 0
                    attempt_base = attempt_bases.get(case_id, 0)

                    async def on_started(execution_id: int) -> None:
                        await self._publish_case_started(task_id, execution_id)

                    while True:
                        # 每一轮尝试都重新检查终止指令，避免重试绕过控制
                        if not await self._not_aborted(task_id):
                            return
                        await limiter.acquire()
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
                            enable_self_check=runtime.enable_self_check,
                            on_started=on_started,
                        )
                        await self._publish_progress(
                            task_id, execution_id, case_id, version
                        )
                        if not (runtime.retry_on_error or runtime.retry_on_env_error):
                            return
                        error_kind = await self._load_error_kind(execution_id)
                        if error_kind is None:
                            return
                        if runtime.retry_on_error:
                            if error_kind not in RETRYABLE_ERROR_KINDS:
                                return
                            retry_limit = runtime.max_error_retries
                        elif (
                            runtime.retry_on_env_error
                            and error_kind == ERROR_KIND_ENV
                        ):
                            retry_limit = runtime.max_env_retries
                        else:
                            return
                        if retry_limit <= 0 or attempt >= retry_limit:
                            return
                        attempt += 1
                        delay = retry_delay(attempt, runtime.retry_backoff_seconds)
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
                        # 退避期间配置可能已被调整：关闭重试或降低上限时停止后续尝试。
                        if not (runtime.retry_on_error or runtime.retry_on_env_error):
                            return
                        if error_kind not in RETRYABLE_ERROR_KINDS:
                            return
                        if runtime.retry_on_error:
                            if attempt > runtime.max_error_retries:
                                return
                        elif runtime.retry_on_env_error and error_kind == ERROR_KIND_ENV:
                            if attempt > runtime.max_env_retries:
                                return
                        else:
                            return

            worker_tasks = [asyncio.create_task(worker(cid)) for cid in case_ids]
            pending: set[asyncio.Task[None]] = set(worker_tasks)
            aborted = False
            worker_errors: list[BaseException] = []
            while pending:
                done, pending = await asyncio.wait(
                    pending, timeout=0.5, return_when=asyncio.FIRST_COMPLETED
                )
                for finished in done:
                    if finished.cancelled():
                        continue
                    exc = finished.exception()
                    if exc is not None:
                        worker_errors.append(exc)
                        logger.error("用例 worker 异常 task=%s", task_id, exc_info=exc)
                state = await control_store.get_state(task_id)
                if state in {"ABORTING", "ABORTED"}:
                    aborted = True
                    for worker_task in pending:
                        worker_task.cancel()
                    await asyncio.gather(*pending, return_exceptions=True)
                    pending = set()
                    break

            # 最后一个 worker 完成与终止指令可能同时到达：收口前再读一次控制面，
            # 避免把刚被其他实例终止的任务覆盖成 COMPLETED，甚至继续派生下一轮。
            state = await control_store.get_state(task_id)
            if state in {"ABORTING", "ABORTED"}:
                aborted = True

            async with SessionLocal() as db:
                task = await db.scalar(
                    select(BatchTask)
                    .where(BatchTask.id == task_id)
                    .with_for_update()
                )
                if task is None:
                    return
                # 行锁内再次读取控制面：终止指令若落在 worker 完成与收口之间，
                # 必须以 ABORTED 收口，不能被 COMPLETED 覆盖。
                state = await control_store.get_state(task_id)
                if state in {"ABORTING", "ABORTED"}:
                    aborted = True
                if aborted:
                    closed = await self._close_running_executions(db, task_id)
                    task.status = TaskStatus.ABORTED
                    task.control_state = "ABORTED"
                elif worker_errors:
                    # 用例 worker 异常属于编排层异常：不能把任务误报为 COMPLETED，
                    # 同时收口可能残留的在途执行记录。
                    closed = await self._close_running_executions(db, task_id)
                    task.status = TaskStatus.FAILED
                    task.control_state = "FAILED"
                    task.error_message = (
                        f"{len(worker_errors)} 个用例 worker 异常: "
                        f"{worker_errors[0]}"
                    )[:2000]
                else:
                    closed = []
                    task.status = TaskStatus.COMPLETED
                    task.control_state = "FINISHED"
                    task.error_message = None
                task.finished_at = now()
                metrics = await compute_task_metrics(db, task)
                apply_metrics_to_task(task, metrics)
                await db.commit()
                await self._publish_aborted_executions(closed)
                final_state = (
                    "ABORTED"
                    if aborted
                    else "FAILED"
                    if worker_errors
                    else "FINISHED"
                )
                await control_store.set_state(task_id, final_state)
                await self._publish_status(task)
            logger.info(
                "任务结束 task=%s aborted=%s worker_errors=%d",
                task_id,
                aborted,
                len(worker_errors),
            )
            if not aborted and not worker_errors:
                try:
                    await self._start_next_round(task_id)
                except Exception:
                    logger.exception("连续轮次启动失败 task=%s", task_id)
        except asyncio.CancelledError:
            logger.warning("任务调度被取消 task=%s", task_id)
            raise
        except Exception as exc:
            logger.exception("任务执行异常 task=%s", task_id)
            await cancel_workers()
            async with SessionLocal() as db:
                task = await db.get(BatchTask, task_id)
                if task is not None:
                    # 先取消 worker，再把残留的在途执行收口，避免 FAILED 任务下
                    # 还挂着永远 RUNNING 的执行记录。
                    closed = await self._close_running_executions(db, task_id)
                    task.status = TaskStatus.FAILED
                    task.control_state = "FAILED"
                    task.error_message = f"{type(exc).__name__}: {exc}"[:2000]
                    task.finished_at = now()
                    metrics = await compute_task_metrics(db, task)
                    apply_metrics_to_task(task, metrics)
                    await db.commit()
                    await self._publish_aborted_executions(closed)
                    await self._publish_status(task)
            await control_store.set_state(task_id, "FAILED")
        finally:
            await cancel_workers()
            if runtime_refresher is not None:
                runtime_refresher.cancel()
                await asyncio.gather(runtime_refresher, return_exceptions=True)
            if heartbeat is not None:
                heartbeat.cancel()
                await asyncio.gather(heartbeat, return_exceptions=True)
            if run_token is not None:
                await control_store.release_lock(
                    self._task_lock_name(task_id), run_token
                )
                await self._release_run_lease(task_id, run_token)
                if self._run_tokens.get(task_id) == run_token:
                    self._run_tokens.pop(task_id, None)
            if self._workers.get(task_id) is asyncio.current_task():
                self._workers.pop(task_id, None)

    async def _refresh_runtime_config(
        self,
        task_id: int,
        runtime: TaskRuntimeConfig,
        semaphore: DynamicSemaphore,
        limiter: QpsLimiter,
    ) -> None:
        """周期从 batch_task 刷新运行态配置，实现执行中动态调整。"""
        interval = max(0.5, float(settings.task_runtime_refresh_seconds))
        while True:
            try:
                await asyncio.sleep(interval)
                async with SessionLocal() as db:
                    row = (
                        await db.execute(
                            select(
                                BatchTask.concurrency,
                                BatchTask.qps_limit,
                                BatchTask.retry_on_error,
                                BatchTask.max_error_retries,
                                BatchTask.retry_on_env_error,
                                BatchTask.max_env_retries,
                                BatchTask.retry_backoff_seconds,
                                BatchTask.enable_self_check,
                            ).where(BatchTask.id == task_id)
                        )
                    ).one_or_none()
                if row is None:
                    return
                changed = runtime.update_from_values(tuple(row))
                if not changed:
                    continue
                await semaphore.set_limit(runtime.concurrency)
                limiter.set_qps(runtime.qps_limit)
                logger.info(
                    "运行态配置已更新 task=%s concurrency=%d qps=%.1f "
                    "retry_on_error=%s max_error_retries=%d "
                    "retry_on_env=%s max_env_retries=%d self_check=%s",
                    task_id,
                    runtime.concurrency,
                    runtime.qps_limit,
                    runtime.retry_on_error,
                    runtime.max_error_retries,
                    runtime.retry_on_env_error,
                    runtime.max_env_retries,
                    runtime.enable_self_check,
                )
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("刷新运行态配置失败 task=%s", task_id)
                # DB 短暂不可用时退避，避免每个刷新周期都打完整异常栈。
                await asyncio.sleep(min(30.0, interval * 5))

    async def _heartbeat(self, task_id: int, token: str) -> None:
        """持续续租任务运行锁；续租失败说明锁已易主，记录后停止续租。

        不因此中断本地执行：出现双主的概率极低（需要 Redis 抖动叠加另一
        实例恰好接管），任务最终由各实例自身的执行器收口。
        """
        ttl = settings.task_run_lock_ttl_seconds
        interval = max(5.0, ttl / 3)
        while True:
            await asyncio.sleep(interval)
            if not await control_store.renew_lock(
                self._task_lock_name(task_id), token, ttl
            ) or not await self._renew_run_lease(task_id, token):
                logger.error(
                    "任务运行锁/租约续期失败，可能已被其他实例接管；本地立即终止 task=%s",
                    task_id,
                )
                # 不能继续执行：锁已易主/过期，继续跑会与其他实例双写。
                try:
                    await self.abort(task_id)
                except Exception:
                    logger.exception("运行锁丢失后终止任务失败 task=%s", task_id)
                return

    # ------------------------------------------------------------------ #
    # 单用例重试
    # ------------------------------------------------------------------ #
    async def _run_case_retries(
        self, task_id: int, *, run_token: str | None = None
    ) -> None:
        """顺序消费单用例重试队列，全部结束后统一收口任务状态。"""
        heartbeat: asyncio.Task[None] | None = None
        if run_token is not None:
            heartbeat = asyncio.create_task(self._heartbeat(task_id, run_token))
        cancelled = False
        finalized = False
        try:
            while True:
                async with self._lock(task_id):
                    if not await self._not_aborted(task_id):
                        # 终止指令已下发：丢弃尚未开始的排队用例
                        self._retry_queues.pop(task_id, None)
                        await self._close_case_retries(
                            task_id,
                            cancelled=cancelled,
                            run_token=run_token,
                            heartbeat=heartbeat,
                        )
                        finalized = True
                        break
                    queue = self._retry_queues.get(task_id)
                    if not queue:
                        # 队列空判定与收口都在锁内完成，避免刚提交的用例
                        # 在判定为空后入队却被丢弃。
                        await self._close_case_retries(
                            task_id,
                            cancelled=cancelled,
                            run_token=run_token,
                            heartbeat=heartbeat,
                        )
                        finalized = True
                        break
                    case_id = queue.popleft()
                if not await self._claim_retry_request(task_id, case_id):
                    # 另一个 worker 已领取该请求：跳过，避免重复执行。
                    continue
                try:
                    # 单条用例重试放在独立任务里，终止指令可立即打断当前 LLM 执行。
                    retry_task = asyncio.create_task(
                        self._retry_one_case(task_id, case_id)
                    )
                    try:
                        while True:
                            done, _ = await asyncio.wait({retry_task}, timeout=0.5)
                            if retry_task in done:
                                retry_task.result()
                                break
                            if not await self._not_aborted(task_id):
                                retry_task.cancel()
                                await asyncio.gather(
                                    retry_task, return_exceptions=True
                                )
                                break
                    except asyncio.CancelledError:
                        retry_task.cancel()
                        raise
                except asyncio.CancelledError:
                    raise
                except Exception:
                    logger.exception(
                        "单用例重试执行失败 task=%s case=%s", task_id, case_id
                    )
                finally:
                    async with self._lock(task_id):
                        cases = self._retry_cases.get(task_id)
                        if cases is not None:
                            cases.discard(case_id)
                    request_status = (
                        "DONE" if await self._not_aborted(task_id) else "ABORTED"
                    )
                    await self._mark_retry_request(
                        task_id, case_id, request_status
                    )
        except asyncio.CancelledError:
            cancelled = True
            raise
        finally:
            try:
                if not finalized:
                    async with self._lock(task_id):
                        await self._close_case_retries(
                            task_id,
                            cancelled=cancelled,
                            run_token=run_token,
                            heartbeat=heartbeat,
                        )
            finally:
                if heartbeat is not None:
                    heartbeat.cancel()
                    await asyncio.gather(heartbeat, return_exceptions=True)

    async def _close_case_retries(
        self,
        task_id: int,
        *,
        cancelled: bool,
        run_token: str | None,
        heartbeat: asyncio.Task[None] | None = None,
    ) -> None:
        """收口单用例重试并清理队列状态；调用方需持有任务内锁。"""
        # 终止/取消时把尚未完成的重试请求一并收口，避免重启后再次拉起。
        if cancelled or not await self._not_aborted(task_id):
            async with SessionLocal() as db:
                await db.execute(
                    update(CaseRetryRequest)
                    .where(
                        CaseRetryRequest.task_id == task_id,
                        CaseRetryRequest.status.in_(["QUEUED", "RUNNING"]),
                    )
                    .values(status="ABORTED", finished_at=now())
                )
                await db.commit()
        # 先停续租再释放锁，避免释放后仍有一次续租把「续租失败」写进日志。
        if heartbeat is not None and not heartbeat.done():
            heartbeat.cancel()
            await asyncio.gather(heartbeat, return_exceptions=True)
        # 先清空重试标记再收口：结束时推送的 status 事件不应再带「重试中」，
        # 否则前端会残留一个永远禁用的按钮。
        self._retry_queues.pop(task_id, None)
        self._retry_cases.pop(task_id, None)
        try:
            await self._finish_case_retry(task_id, cancelled=cancelled)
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
            # 只需要最新一次的 attempt_no（attempt_no 从 1 起且非空，`or 0`
            # 与原「无记录则为 0」语义一致）。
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

        async def on_started(execution_id: int) -> None:
            await self._publish_case_started(task_id, execution_id)

        execution_id = await CaseExecutor().execute(
            case_id=case_id,
            case_version=version,
            snapshot=snapshot,
            task_id=task_id,
            source=ExecutionSource.RETRY,
            environment_id=environment_id,
            attempt_no=attempt_no,
            enable_self_check=enable_self_check,
            on_started=on_started,
        )
        await self._publish_progress(task_id, execution_id, case_id, version)

    async def _finish_case_retry(self, task_id: int, *, cancelled: bool) -> None:
        """单用例重试结束后收口任务状态并重算指标。"""
        origin = self._retry_origin.pop(task_id, None)
        async with SessionLocal() as db:
            task = await db.scalar(
                select(BatchTask)
                .where(BatchTask.id == task_id)
                .with_for_update()
            )
            if task is None:
                return
            state = await control_store.get_state(task_id)
            aborted = cancelled or state in {"ABORTING", "ABORTED"}
            final_state = "ABORTED" if aborted else "FINISHED"
            metrics = await compute_task_metrics(db, task)
            apply_metrics_to_task(task, metrics)
            if aborted:
                task.status = TaskStatus.ABORTED
                task.control_state = "ABORTED"
            elif metrics.finished_cases < metrics.total_cases:
                # 只重跑了一条用例，整批仍有未完成用例：不能把任务误报为 COMPLETED。
                if origin is not None:
                    task.status, task.control_state, task.error_message = origin
                    final_state = origin[1]
                else:
                    task.status = TaskStatus.ABORTED
                    task.control_state = "ABORTED"
                    task.error_message = "单用例重试后仍有未完成用例，请继续执行"
                    final_state = "ABORTED"
            else:
                task.status = TaskStatus.COMPLETED
                task.control_state = "FINISHED"
                task.error_message = None
            task.finished_at = now()
            await db.commit()
            await control_store.set_state(task_id, final_state)
            await self._publish_status(task)
        logger.info(
            "单用例重试结束 task=%s aborted=%s unfinished=%s",
            task_id,
            aborted,
            metrics.finished_cases < metrics.total_cases,
        )

    # ------------------------------------------------------------------ #
    # 数据加载与事件
    # ------------------------------------------------------------------ #
    ROUND_CHAIN_ATTEMPTS = 3
    # 恢复扫描只兜底「内联补链已失败且超过宽限期」的链，避免与刚完成的正常补链重复
    ROUND_CHAIN_GRACE_SECONDS = 60

    async def continue_failed_round(self, task_id: int) -> int | None:
        """用户显式跳过 FAILED 轮，派生并启动剩余轮次；返回下一轮 id。"""
        async with SessionLocal() as db:
            task = await db.get(BatchTask, task_id)
            if task is None or not task_is_run(task):
                return None
            if str(task.status) != TaskStatus.FAILED.value:
                return None
            total = max(1, int(task.repeat_rounds or 1))
            current = max(1, int(task.round_index or 1))
            if current >= total:
                return None
            plan_id = task.schedule_source_id or task.id
            root = task if plan_id == task.id else await db.get(BatchTask, plan_id)
            if root is None or not root.schedule_active:
                return None
        run_id = await self._ensure_next_round(task_id, force=True)
        if run_id is None:
            return None
        status = await self._round_status(run_id)
        if status == TaskStatus.PENDING.value:
            await self.start(run_id)
        return run_id

    async def _start_next_round(self, task_id: int, *, force: bool = False) -> None:
        """正常完成后发起下一轮；创建/启动失败会退避重试。

        重试仍失败时不丢链：下一轮任务已落库为 PENDING，由后台
        :meth:`resume_round_chains` 继续自愈。

        ``force=True`` 用于用户显式“跳过失败轮、继续剩余轮次”。
        """
        for attempt in range(1, self.ROUND_CHAIN_ATTEMPTS + 1):
            try:
                run_id = await self._ensure_next_round(task_id, force=force)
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
                    # 下一轮已执行过（重跑/恢复扫描的重复触发），不重复拉起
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

    async def _ensure_next_round(self, task_id: int, *, force: bool = False) -> int | None:
        """幂等派生下一轮：已存在则直接复用；无需派生时返回 None。"""
        # 延迟导入避免与 schedule 模块（其顶部导入 scheduler）形成循环依赖
        from billing_qa.services.engine.schedule import clone_next_round

        async with SessionLocal() as db:
            task = await db.scalar(
                select(BatchTask)
                .where(BatchTask.id == task_id)
                .with_for_update()
            )
            if task is None:
                return None
            allowed_status = {TaskStatus.COMPLETED.value}
            if force:
                # 用户显式跳过失败轮：允许从 FAILED 轮继续派生后续轮次。
                allowed_status.add(TaskStatus.FAILED.value)
            if str(task.status) not in allowed_status:
                return None
            total = max(1, int(task.repeat_rounds or 1))
            if total <= 1:
                return None
            current_index = max(1, int(task.round_index or 1))
            plan_id = task.schedule_source_id or task.id
            if plan_id == task.id:
                root = task
            else:
                root = await db.scalar(
                    select(BatchTask)
                    .where(BatchTask.id == plan_id)
                    .with_for_update()
                )
            periodic = root is not None and root.schedule_type in {
                TaskScheduleType.DAILY.value,
                TaskScheduleType.WEEKLY.value,
            }
            # D1：计划停止后不再派生任何后续轮次（含当天周期批次）。
            if root is not None and not root.schedule_active:
                logger.info("计划已停止，不再派生下一轮 task=%s plan=%s", task_id, plan_id)
                return None
            if current_index >= total:
                if not periodic and root is not None and root.schedule_active:
                    # 最后一轮正常跑完：轮次链收口，停止按钮随之消失。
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
            plan_id = task.schedule_source_id or task.id
            clone = clone_next_round(task, plan_id=plan_id, round_index=current_index + 1)
            db.add(clone)
            try:
                await db.commit()
            except IntegrityError:
                # 并发补链（重试/恢复扫描）已创建，复用已有记录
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

        覆盖两类故障：
        1. 下一轮已创建但启动失败 / 服务重启，任务停在 PENDING；
        2. 上一轮已完成，但创建下一轮时进程异常退出，链中断。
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
            if state in {"ABORTING", "ABORTED"}:
                # 用户已对该轮次明确终止（终止指令先写控制面再落库的窗口期），
                # 保持终止语义，收口而不是拉起。
                await self._abort_pending_run(run_id)
                logger.info("恢复扫描：轮次带终止意图，收口待执行轮次 task=%s", run_id)
                continue
            if not await self._chain_active(run):
                # 计划已停止：作废待执行轮次，避免恢复扫描反复拉起。
                await self._abort_pending_run(run_id)
                logger.info("恢复扫描：计划已停止，跳过并作废待执行轮次 task=%s", run_id)
                continue
            if await self.start(run_id):
                started.append(run_id)
                logger.info("恢复扫描：已启动待执行的轮次 task=%s", run_id)

        child_table = aliased(BatchTask)
        child_exists = exists().where(child_table.round_prev_id == BatchTask.id)
        grace_deadline = datetime.now() - timedelta(seconds=self.ROUND_CHAIN_GRACE_SECONDS)
        async with SessionLocal() as db:
            stalled_ids = (
                await db.execute(
                    select(BatchTask.id)
                    .where(
                        BatchTask.status == TaskStatus.COMPLETED.value,
                        BatchTask.repeat_rounds > BatchTask.round_index,
                        BatchTask.finished_at.is_not(None),
                        BatchTask.finished_at < grace_deadline,
                        ~child_exists,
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
        """轮次链是否仍可继续：计划停止后不再派生任何后续轮次（D1）。"""
        total = max(1, int(task.repeat_rounds or 1))
        if total <= 1:
            return False
        plan_id = task.schedule_source_id or task.id
        async with SessionLocal() as db:
            root = task if plan_id == task.id else await db.get(BatchTask, plan_id)
        if root is None:
            return False
        return bool(root.schedule_active)

    async def _abort_pending_run(self, task_id: int) -> None:
        """把无法继续的 PENDING 计划批次收口为已终止，避免恢复扫描反复拉起。"""
        async with SessionLocal() as db:
            fresh = await db.get(BatchTask, task_id)
            if fresh is None or str(fresh.status) != TaskStatus.PENDING.value:
                return
            fresh.status = TaskStatus.ABORTED
            fresh.control_state = "ABORTED"
            fresh.finished_at = now()
            fresh.error_message = "计划已停止或带终止意图，待执行批次自动收口"
            await db.commit()
        await control_store.set_state(task_id, "ABORTED")

    @staticmethod
    async def _plan_batch_active(run: BatchTask) -> bool:
        """派生批次所属计划是否仍允许该批次执行。

        D1 之后停止计划会级联终止当前批次，因此所有执行方式都以
        ``schedule_active`` 为准，不再为周期计划保留“当天批次继续跑”的例外。
        """
        plan_id = run.schedule_source_id
        if plan_id is None:
            return False
        async with SessionLocal() as db:
            root = await db.get(BatchTask, plan_id)
        if root is None:
            return False
        return bool(root.schedule_active)

    async def resume_start_requested_runs(self, *, limit: int = 20) -> list[int]:
        """后台自愈：拉起“已请求启动但进程崩溃/启动失败”的 PENDING 批次。

        仅处理 ``start_requested_at`` 非空的任务；用户创建时选择暂不启动
        （auto_start=false）的记录没有该标记，不会被误拉起。
        """
        grace_deadline = datetime.now() - timedelta(seconds=60)
        async with SessionLocal() as db:
            rows = (
                await db.execute(
                    select(BatchTask.id)
                    .where(
                        BatchTask.status == TaskStatus.PENDING.value,
                        BatchTask.start_requested_at.is_not(None),
                        BatchTask.started_at.is_(None),
                        BatchTask.created_at < grace_deadline,
                    )
                    .order_by(BatchTask.id)
                    .limit(limit)
                )
            ).scalars().all()
        started: list[int] = []
        for task_id in rows:
            task_id = int(task_id)
            if self.is_running(task_id):
                continue
            state = await control_store.get_state(task_id)
            if state in {"ABORTING", "ABORTED"}:
                await self._abort_pending_run(task_id)
                continue
            if await self.start(task_id):
                started.append(task_id)
                logger.warning("恢复扫描：已启动请求后未启动的批次 task=%s", task_id)
        return started

    async def resume_case_retries(
        self, *, limit: int = 20, reset_running: bool = False
    ) -> list[int]:
        """启动恢复：消费持久化的重试请求。

        ``reset_running=True`` 仅用于进程启动时，把上次崩溃遗留的 RUNNING
        请求重置为 QUEUED；后台轮询必须传 False，避免打断其他实例的活跃重试。
        """
        async with SessionLocal() as db:
            statuses = ["QUEUED", "RUNNING"] if reset_running else ["QUEUED"]
            task_ids = (
                await db.execute(
                    select(CaseRetryRequest.task_id)
                    .where(CaseRetryRequest.status.in_(statuses))
                    .distinct()
                    .limit(limit)
                )
            ).scalars().all()
        started: list[int] = []
        for task_id in task_ids:
            task_id = int(task_id)
            if self.is_running(task_id) or task_id in self._retry_mode:
                continue
            async with self._lock(task_id):
                if self.is_running(task_id) or task_id in self._retry_mode:
                    continue
                token = uuid.uuid4().hex
                if not await control_store.acquire_lock(
                    self._task_lock_name(task_id),
                    token,
                    settings.task_run_lock_ttl_seconds,
                ):
                    continue
                if await control_store.get_state(task_id) in {"ABORTING", "ABORTED"}:
                    # 用户已终止：不要把残留的 QUEUED 请求重新拉起。
                    async with SessionLocal() as db:
                        await db.execute(
                            update(CaseRetryRequest)
                            .where(
                                CaseRetryRequest.task_id == task_id,
                                CaseRetryRequest.status.in_(["QUEUED", "RUNNING"]),
                            )
                            .values(status="ABORTED", finished_at=now())
                        )
                        await db.commit()
                    await control_store.release_lock(
                        self._task_lock_name(task_id), token
                    )
                    continue
                async with SessionLocal() as db:
                    if reset_running:
                        # 只重置本实例已拿到任务锁的请求，避免打断其他实例
                        # 正在执行的同一个重试队列（滚动重启场景）。
                        await db.execute(
                            update(CaseRetryRequest)
                            .where(
                                CaseRetryRequest.task_id == task_id,
                                CaseRetryRequest.status == "RUNNING",
                            )
                            .values(status="QUEUED", started_at=None)
                        )
                        await db.commit()
                    rows = (
                        await db.execute(
                            select(CaseRetryRequest.case_id)
                            .where(
                                CaseRetryRequest.task_id == task_id,
                                CaseRetryRequest.status == "QUEUED",
                            )
                            .order_by(CaseRetryRequest.id)
                        )
                    ).scalars().all()
                    task = await db.scalar(
                        select(BatchTask)
                        .where(BatchTask.id == task_id)
                        .with_for_update()
                    )
                    if task is None or not rows:
                        await control_store.release_lock(
                            self._task_lock_name(task_id), token
                        )
                        continue
                    # 恢复的重试没有可靠的原状态：不写 _retry_origin，
                    # 若仍有未完成用例，_finish_case_retry 会收口为 ABORTED。
                    task.status = TaskStatus.RUNNING
                    task.control_state = "RUNNING"
                    task.started_at = task.started_at or now()
                    task.finished_at = None
                    await db.commit()
                if not await control_store.transition(
                    task_id,
                    "RUNNING",
                    expected={None, "RUNNING", "FINISHED", "FAILED", "ABORTED"},
                ):
                    await control_store.release_lock(
                        self._task_lock_name(task_id), token
                    )
                    continue
                case_ids = [int(item) for item in rows]
                self._retry_mode.add(task_id)
                self._retry_cases[task_id] = set(case_ids)
                self._retry_queues[task_id] = deque(case_ids)
                self._workers[task_id] = asyncio.create_task(
                    self._run_case_retries(task_id, run_token=token)
                )
                started.append(task_id)
        if started:
            logger.warning("恢复扫描：已恢复单用例重试队列 task=%s", started)
        return started

    async def resume_orphaned_plan_runs(self, *, limit: int = 20) -> list[int]:
        """后台自愈：恢复「已派发但从未启动」的计划批次。

        ``run_due_tasks`` 在「克隆入库 / 置 PENDING」与 ``scheduler.start``
        之间进程退出时，会留下永远无人拉起的孤儿任务；周期计划还会因为
        ``_latest_run_state`` 一直看到 PENDING / 当天轮次未跑满而跳过后续触发。这里分两类恢复：

        1. 周期 / 连续多轮计划派生的首轮批次：``round_prev_id`` 为空、
           ``schedule_source_id`` 非空且仍为 PENDING；
        2. 已到点的一次性定时计划本体：``last_run_at`` 已写（派发标记）但仍是 PENDING。

        计划已停止或控制面带终止意图的批次收口为 ABORTED，不自动拉起。
        """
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
            if state in {"ABORTING", "ABORTED"}:
                # 用户已对该批次明确终止（终止指令先写控制面再落库的窗口期），
                # 保持终止语义，收口而不是拉起。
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
            if state in {"ABORTING", "ABORTED"}:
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
        """按本次启动的语义挑选要执行的用例。

        - 首次/普通启动：只补没跑过的用例，避免重复覆盖已有结果；
        - 失败重跑（retry_failed）：失败/异常/已终止与未跑过的用例全部重跑；
        - 续做（resume）：只补未完成（未跑 / 执行中 / 已终止）的用例，
          已有最终判定的用例保持原结果，不因续做被重跑。
        """
        case_ids = [int(item) for item in (task.case_ids or [])]
        latest = {record.case_id: record for record in await latest_executions(db, task.id)}

        def needs_run(record: LatestExecutionSummary | None) -> bool:
            if record is None or record.status in {"RUNNING", "PENDING"}:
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
            # 只读一个标量；整行 db.get 会触发 selectin 把 turns/judges
            # 的大 JSON payload 一并拉进内存，该函数在每次执行后都会调用。
            return await db.scalar(
                select(ExecutionRecord.error_kind).where(
                    ExecutionRecord.id == execution_id
                )
            )

    @staticmethod
    async def _not_aborted(task_id: int) -> bool:
        """返回 False 表示任务已进入终止流程。"""
        state = await control_store.get_state(task_id)
        return state not in {"ABORTING", "ABORTED"}

    @staticmethod
    async def _interruptible_sleep(task_id: int, seconds: float) -> bool:
        """可被终止打断的退避等待。"""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + max(0.0, seconds)
        while True:
            state = await control_store.get_state(task_id)
            if state in {"ABORTING", "ABORTED"}:
                return False
            remaining = deadline - loop.time()
            if remaining <= 0:
                return True
            await asyncio.sleep(min(remaining, 0.4))

    @staticmethod
    async def _load_case_snapshot(case_id: int) -> tuple[dict[str, Any] | None, int]:
        async with SessionLocal() as db:
            # 常规路径只需要 deleted_at / current_version 两个标量；整行加载
            # TestCase 会把 turns / hidden_context / answer_envelope 等大列
            # 全部带进内存，而该函数每次尝试都会执行。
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
            # 快照缺失的罕见兜底路径才需要整行用例重建快照。
            case = await db.get(TestCase, case_id)
            if case is None:
                # 两次查询之间行被物理删除的极端竞态：按「用例不存在」处理，
                # 避免 build_snapshot(None) 抛 AttributeError。
                return None, 0
            return build_snapshot(case), case_row.current_version

    async def _load_execution_item(
        self, db: AsyncSession, execution_id: int
    ) -> CaseExecutionItem | None:
        """按执行 id 组装列表条目（只读标量列，不加载大 JSON）。"""
        record = (
            await db.execute(
                # 事件组装只用标量列；整行 db.get 会附带 selectin 把
                # turns/judges 的大 JSON 一并拉进内存。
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
        if record is None:
            return None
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
        return CaseExecutionItem(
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

    async def _publish_case_started(self, task_id: int, execution_id: int) -> None:
        """用例刚开始执行：让批量任务详情页立即插入一条 RUNNING 记录。

        这里不重算指标：开始事件只改变「哪条用例在跑」，
        完成事件仍由 :meth:`_publish_progress` 统一收口计数与通过率。
        """
        async with SessionLocal() as db:
            task = await db.get(BatchTask, task_id)
            if task is None:
                return
            item = await self._load_execution_item(db, execution_id)
            if item is None:
                return
            total = int(task.total_cases or 0)
            finished = int(task.finished_cases or 0)
            event = TaskProgressEvent(
                type="case_started",
                task_id=task.id,
                status=task.status,
                control_state=task.control_state,
                progress=round(finished / total * 100, 2) if total else 0.0,
                finished_cases=finished,
                total_cases=total,
                pass_count=int(task.pass_count or 0),
                fail_count=int(task.fail_count or 0),
                error_count=int(task.error_count or 0),
                max_turns_count=int(task.max_turns_count or 0),
                retrying_cases=await self.retrying_case_ids_db(task.id),
                execution=item,
                schedule_source_id=task.schedule_source_id,
                round_index=task.round_index,
                repeat_rounds=task.repeat_rounds,
                timestamp=datetime.now(),
            )
            await event_bus.publish(task.id, event.model_dump(mode="json"))

    async def _publish_progress(
        self, task_id: int, execution_id: int, case_id: int, case_version: int
    ) -> None:
        async with SessionLocal() as db:
            task = await db.get(BatchTask, task_id)
            if task is None:
                return
            metrics = await compute_task_metrics(db, task)
            apply_metrics_to_task(task, metrics)
            await db.commit()
            item = await self._load_execution_item(db, execution_id)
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
                execution=item,
                schedule_source_id=task.schedule_source_id,
                round_index=task.round_index,
                repeat_rounds=task.repeat_rounds,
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

    async def publish_status(self, task_id: int) -> None:
        """对外入口：计划配置 / 状态变更后主动广播一次任务快照。"""
        await self._publish_status_for(task_id)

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
                retrying_cases=await self.retrying_case_ids_db(fresh.id),
                schedule_source_id=fresh.schedule_source_id,
                round_index=fresh.round_index,
                repeat_rounds=fresh.repeat_rounds,
                schedule_active=fresh.schedule_active,
                next_run_at=fresh.next_run_at,
                last_run_at=fresh.last_run_at,
                message=fresh.error_message,
                timestamp=datetime.now(),
            )
            await event_bus.publish(fresh.id, event.model_dump(mode="json"))

    async def _publish_status_by_id(self, task_id: int) -> None:
        # 存在性探针：_publish_status_for 内部会按 id 重新整行读取，
        # 这里只查主键避免同一任务整行加载两遍（case_ids/summary 大 JSON）。
        async with SessionLocal() as db:
            if (
                await db.scalar(select(BatchTask.id).where(BatchTask.id == task_id))
            ) is None:
                return
        await self._publish_status_for(task_id)

    async def close_orphaned_executions(self, *, limit: int = 200) -> list[int]:
        """兜底收口「任务已结束但执行记录仍停在 RUNNING/PENDING」的孤儿记录。

        典型来源：进程在任务收口与 worker 取消之间被强杀、或异常路径未及时
        取消子 worker。若不处理，执行详情页 / 用例最新视图会永远显示执行中。
        """
        async with SessionLocal() as db:
            rows = (
                await db.execute(
                    select(ExecutionRecord.id, ExecutionRecord.task_id)
                    .join(
                        BatchTask,
                        ExecutionRecord.task_id == BatchTask.id,
                    )
                    .where(
                        ExecutionRecord.status.in_(["RUNNING", "PENDING"]),
                        BatchTask.status.in_(
                            [
                                TaskStatus.COMPLETED.value,
                                TaskStatus.FAILED.value,
                                TaskStatus.ABORTED.value,
                            ]
                        ),
                    )
                    .order_by(ExecutionRecord.id)
                    .limit(limit)
                )
            ).all()
            ids = [int(row.id) for row in rows]
            task_ids = {int(row.task_id) for row in rows}
            if ids:
                await db.execute(
                    update(ExecutionRecord)
                    .where(ExecutionRecord.id.in_(ids))
                    .values(
                        status=ExecutionStatus.ABORTED,
                        pass_flag=False,
                        error_message="任务已结束，执行记录自动收口",
                        finished_at=now(),
                    )
                )
                await db.commit()
        if ids:
            await self._publish_aborted_executions(
                ids,
                message="任务已结束，执行记录自动收口",
            )
            # 让仍打开的批量任务详情 / 列表知道执行行已经收口
            for task_id in sorted(task_ids):
                await self._publish_status_for(task_id)
            logger.warning("已收口 %d 条孤儿执行记录", len(ids))
        return ids

    @staticmethod
    async def _close_running_executions(
        db: AsyncSession, task_id: int, message: str = "任务被终止"
    ) -> list[int]:
        """把未完成的执行记录（执行中/排队中）一并收口为已终止。

        否则终止或重启后这些记录会永远停在 RUNNING/PENDING，
        且「失败重跑」不会选中它们。返回被收口的执行 ID，供提交后
        向执行详情页补发终态事件。
        """
        rows = await db.execute(
            update(ExecutionRecord)
            .where(
                ExecutionRecord.task_id == task_id,
                ExecutionRecord.status.in_(["RUNNING", "PENDING"]),
            )
            .values(
                status=ExecutionStatus.ABORTED,
                pass_flag=False,
                error_message=message,
                finished_at=now(),
            )
            .returning(ExecutionRecord.id)
        )
        return [int(row[0]) for row in rows.all()]

    @staticmethod
    async def _publish_aborted_executions(
        execution_ids: list[int], *, message: str = "任务被终止"
    ) -> None:
        """提交后补发单笔执行的终止事件，避免详情页停留在执行中。"""
        if not execution_ids:
            return
        timestamp = datetime.now()
        for execution_id in execution_ids:
            event = ExecutionProgressEvent(
                type="status",
                execution_id=execution_id,
                status=ExecutionStatus.ABORTED.value,
                pass_flag=False,
                error_message=message,
                timestamp=timestamp,
            )
            try:
                await event_bus.publish_execution(
                    execution_id, event.model_dump(mode="json", exclude_none=True)
                )
            except Exception:
                logger.debug("执行终止事件推送失败 execution=%s", execution_id, exc_info=True)


scheduler = BatchScheduler()
