"""批量任务调度器：并发控制、QPS 限流、终止、断点重跑与自愈。"""

from __future__ import annotations

import asyncio
import contextlib
import uuid
from collections import deque
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import delete, exists, func, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from agent_eval.core.config import settings
from agent_eval.core.context import (
    current_domain_code_var,
    current_domain_id_var,
    current_project_id_var,
    current_project_stage_var,
    current_secret_values_var,
    project_context,
    rls_bypass_var,
)
from agent_eval.core.control_store import ControlStoreError, control_store
from agent_eval.core.event_bus import event_bus
from agent_eval.core.logging import get_logger
from agent_eval.core.rate_limiter import QpsLimiter
from agent_eval.db.base import now
from agent_eval.db.session import SessionLocal, open_bypass_session
from agent_eval.models.enums import (
    ControlState,
    ExecutionSource,
    ExecutionStatus,
    TaskScheduleType,
    TaskStatus,
    TerminationStatus,
)
from agent_eval.models.execution import ExecutionRecord
from agent_eval.models.task import BatchTask
from agent_eval.models.task_retry import CaseRetryRequest
from agent_eval.models.test_case import TestCase, TestCaseRevision
from agent_eval.models.workspace import AgentDomain, Project
from agent_eval.schemas.case import CaseExecutionItem
from agent_eval.schemas.task import ExecutionProgressEvent, TaskProgressEvent
from agent_eval.services.capability.placeholders import redact_secrets
from agent_eval.services.engine.error_policy import (
    ERROR_KIND_ENV,
    RETRYABLE_ERROR_KINDS,
    retry_delay,
)
from agent_eval.services.engine.executor import CaseExecutor
from agent_eval.services.engine.metrics import (
    LatestExecutionSummary,
    apply_metrics_to_task,
    compute_task_metrics,
    latest_executions,
)
from agent_eval.services.engine.runtime_config import (
    DynamicSemaphore,
    TaskRuntimeConfig,
)
from agent_eval.services.engine.state_machine import (
    EXECUTION_RETRYABLE_STATUSES,
    EXECUTION_UNFINISHED_STATUSES,
    PERIODIC_SCHEDULE_TYPES,
    TASK_ACTIVE_STATUSES,
    TASK_TERMINAL_STATUSES,
    control_state_for_status,
    resolve_case_retry_outcome,
)
from agent_eval.services.engine.task_state import is_run as task_is_run
from agent_eval.services.revision.snapshot import build_snapshot

logger = get_logger(__name__)

RETRYABLE_STATUSES = set(EXECUTION_RETRYABLE_STATUSES)

# 未完成状态：续做只补跑这些用例，已有最终判定的用例保持原结果。
UNFINISHED_STATUSES = set(EXECUTION_UNFINISHED_STATUSES)


async def _terminal_event_uid(task: Any, status: str) -> str:
    """AUDIT-027 去重键 + D5-04 运行实例维度。

    同一任务的同一终态无论由 API abort 还是 N 个 Worker 的 ``finalize_task`` 补算触发
    多少次，都只产生 1 条事件（uid 固定）。但「失败重跑 / 续做」会把同一 ``batch_task``
    行重新置为 RUNNING 并再次以相同终态收口——这是新的一次运行，必须有新的通知：
    若上一次同终态事件之后又出现了新的执行记录（started_at 晚于该事件），即视为新运行，
    以本次收口时刻作为运行实例维度生成新的 uid。
    """
    canonical = f"task-terminal:{int(task.id)}:{status}"
    try:
        from agent_eval.models.notification import NotificationEvent

        async with open_bypass_session() as db:
            last_created = await db.scalar(
                select(func.max(NotificationEvent.created_at)).where(
                    NotificationEvent.resource_type == "batch_task",
                    NotificationEvent.resource_id == str(int(task.id)),
                    NotificationEvent.event_type == f"task.{status.lower()}",
                )
            )
            if last_created is None:
                return canonical
            new_run = await db.scalar(
                select(ExecutionRecord.id)
                .where(
                    ExecutionRecord.task_id == int(task.id),
                    ExecutionRecord.started_at > last_created,
                )
                .limit(1)
            )
        if new_run is None:
            return canonical
        finished_at = getattr(task, "finished_at", None) or now()
        return f"{canonical}:{int(finished_at.timestamp())}"
    except Exception:
        return canonical


async def emit_task_terminal_notification(task, metrics=None) -> None:
    """ARCH-007：任务终态埋点（异常保护，绝不阻断调度器收口）。

    AUDIT-027：``event_uid`` 固定为 ``task-terminal:{task_id}:{status}``，依赖
    ``notification_event.event_uid`` 唯一键幂等去重——同一任务的同一终态无论由
    API abort 还是 N 个 Worker 的 ``finalize_task`` 补算触发多少次，都只产生 1 条事件。
    D5-04：失败重跑 / 续做后的第二次同终态收口属于新运行，uid 追加运行实例维度，
    不再被上一次运行的去重键吞掉；``quality.pass_rate_drop`` 同样按该 uid 去重。
    """
    try:
        status = str(getattr(task, "status", "")).upper()
        event_type = {
            "COMPLETED": "task.completed",
            "FAILED": "task.failed",
            "ABORTED": "task.aborted",
        }.get(status)
        if event_type is None:
            return
        event_uid = await _terminal_event_uid(task, status)
        total = int(getattr(task, "total_cases", 0) or 0)
        pass_count = int(getattr(task, "pass_count", 0) or 0)
        fail_count = int(getattr(task, "fail_count", 0) or 0)
        error_count = int(getattr(task, "error_count", 0) or 0)
        metrics_rate = getattr(metrics, "pass_rate", None)
        pass_rate = (
            float(metrics_rate)
            if metrics_rate is not None
            else (round(pass_count / total * 100, 2) if total else 0.0)
        )
        payload = {
            "task_code": getattr(task, "code", None),
            "task_name": getattr(task, "name", None),
            "status": status,
            "total_cases": total,
            "pass_count": pass_count,
            "failed_count": fail_count,
            "error_count": error_count,
            "pass_rate": pass_rate,
        }
        level = {"COMPLETED": "success", "FAILED": "error", "ABORTED": "warning"}[status]
        title = {
            "COMPLETED": "批量任务完成",
            "FAILED": "批量任务失败",
            "ABORTED": "批量任务中止",
        }[status]
        message = (
            f"任务 {getattr(task, 'code', task.id)}「{getattr(task, 'name', '')}」{title.replace('批量任务', '')}，"
            f"通过率 {pass_rate}%（失败 {fail_count} / 共 {total}）"
        )
        from agent_eval.services.notifications.emitter import emit_notification_event

        await emit_notification_event(
            event_type,
            project_id=getattr(task, "project_id", None),
            actor_username=getattr(task, "created_by", None),
            resource_type="batch_task",
            resource_id=getattr(task, "id", None),
            title=title,
            message=message,
            level=level,
            payload=payload,
            event_uid=event_uid,
        )
        if status == "COMPLETED" and total > 0:
            # AUDIT-057：发射端不再硬编码 95% 门槛；是否投递完全由订阅行的
            # pass_rate_below / min_fail_count 等条件决定（未订阅者不会收到）。
            # D5-04：与终态事件共用运行实例维度去重。
            run_suffix = event_uid.removeprefix(f"task-terminal:{int(task.id)}:")
            await emit_notification_event(
                "quality.pass_rate_drop",
                project_id=getattr(task, "project_id", None),
                actor_username=getattr(task, "created_by", None),
                resource_type="batch_task",
                resource_id=getattr(task, "id", None),
                title="任务通过率低于阈值",
                message=message,
                level="warning",
                payload=payload,
                event_uid=f"task-quality:{int(task.id)}:{run_suffix}",
            )
    except Exception:
        logger.exception("任务终态通知埋点失败（已忽略）")


class BatchScheduler:
    def __init__(self) -> None:
        self._workers: dict[int, asyncio.Task[None]] = {}
        # 进程内运行 token：start/adopt 在创建 worker 前占位，_run 入口校验，
        # 防止第二个执行器覆盖 _workers 映射造成重复执行。
        self._run_tokens: dict[int, str] = {}
        self._locks: dict[int, asyncio.Lock] = {}
        self._progress_locks: dict[int, asyncio.Lock] = {}
        # 单用例重试队列：同一任务允许连续提交多条用例，由同一个 worker
        # 顺序执行，保持「同一任务同时只有一个执行 worker」的既有约束。
        self._retry_queues: dict[int, deque[int]] = {}
        self._retry_cases: dict[int, set[int]] = {}
        self._retry_mode: set[int] = set()
        # 单用例重试前的任务状态：重试结束后若整批仍有未完成用例，需要恢复原状态，
        # 不能把「只重跑了一条用例」误报成整批 COMPLETED。
        self._retry_origin: dict[int, tuple[str, str, str | None]] = {}
        # 运行态配置热更新唤醒事件：接口改库后立即触发本机刷新，不等 5s 轮询周期。
        self._runtime_wake_events: dict[int, asyncio.Event] = {}
        # 标记由失锁退让主动取消的任务，避免与人工终止混淆而误杀共享状态与重试队列。
        self._stepping_down: set[int] = set()
        self._shutting_down = False

    def notify_runtime_config(self, task_id: int) -> None:
        """通知本机正在执行的任务立即重读运行态配置。"""
        event = self._runtime_wake_events.get(task_id)
        if event is not None:
            event.set()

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

    @staticmethod
    def _is_lock_idle(lock: asyncio.Lock) -> bool:
        """锁未持有且无排队等待者时才可视为空闲，避免并发等待者持有旧锁引用导致互斥失效。"""
        if lock.locked():
            return False
        waiters = getattr(lock, "_waiters", None)
        return not waiters

    def _cleanup_locks(self, task_id: int) -> None:
        """任务结束后清理空闲锁，防止长周期运行字典无界增长。"""
        if self.is_running(task_id):
            return
        lock = self._locks.get(task_id)
        if lock is not None and self._is_lock_idle(lock):
            self._locks.pop(task_id, None)
        plock = self._progress_locks.get(task_id)
        if plock is not None and self._is_lock_idle(plock):
            self._progress_locks.pop(task_id, None)

    def is_running(self, task_id: int) -> bool:
        worker = self._workers.get(task_id)
        if worker is not None and not worker.done():
            return True
        # Phase 3：QUEUED 队列的内联消费者同样视为「任务运行中」。
        from agent_eval.services.engine.queue import inline_runner

        return inline_runner.is_running(task_id)

    def is_batch_running(self, task_id: int) -> bool:
        """是否有整批执行 worker 在运行（不含单用例重试队列）。"""
        worker = self._workers.get(task_id)
        if (
            worker is not None
            and not worker.done()
            and task_id not in self._retry_mode
        ):
            return True
        from agent_eval.services.engine.queue import inline_runner

        return inline_runner.is_running(task_id) and task_id not in self._retry_mode

    def retrying_case_ids(self, task_id: int) -> list[int]:
        """当前排队中或执行中的单用例重试 id（只反映本进程缓存）。"""
        return sorted(self._retry_cases.get(task_id, set()))

    async def retrying_case_ids_db(
        self, task_id: int, db: AsyncSession | None = None
    ) -> list[int]:
        """从持久化队列读取活跃重试（跨实例可见）；优先复用调用方已持有的 db 会话避免连接池死锁。"""
        stmt = (
            select(CaseRetryRequest.case_id)
            .where(
                CaseRetryRequest.task_id == task_id,
                CaseRetryRequest.status.in_(["QUEUED", "RUNNING"]),
            )
            .order_by(CaseRetryRequest.case_id)
        )
        if db is not None:
            rows = (await db.execute(stmt)).scalars().all()
            return [int(item) for item in rows]
        async with SessionLocal() as session:
            rows = (await session.execute(stmt)).scalars().all()
        return [int(item) for item in rows]

    @staticmethod
    async def retrying_case_ids_map_db(
        db: AsyncSession, task_ids: list[int]
    ) -> dict[int, list[int]]:
        """批量从持久化队列读取多个任务的活跃重试（列表页跨实例可见）。"""
        if not task_ids:
            return {}
        rows = (
            await db.execute(
                select(CaseRetryRequest.task_id, CaseRetryRequest.case_id)
                .where(
                    CaseRetryRequest.task_id.in_(task_ids),
                    CaseRetryRequest.status.in_(["QUEUED", "RUNNING"]),
                )
                .order_by(CaseRetryRequest.task_id, CaseRetryRequest.case_id)
            )
        ).all()
        mapping: dict[int, list[int]] = {}
        for tid, cid in rows:
            mapping.setdefault(int(tid), []).append(int(cid))
        return mapping

    @staticmethod
    async def _enqueue_retry_request(
        task_id: int,
        case_id: int,
        *,
        requested_by: str | None = None,
        db: AsyncSession | None = None,
        origin_task_status: str | None = None,
    ) -> bool:
        """写入持久化重试请求；已有同用例活跃请求时返回 False。"""
        if db is not None:
            try:
                async with db.begin_nested():
                    db.add(
                        CaseRetryRequest(
                            task_id=task_id,
                            case_id=case_id,
                            status="QUEUED",
                            requested_by=requested_by,
                            origin_task_status=origin_task_status,
                        )
                    )
                    await db.flush()
            except IntegrityError:
                return False
            return True
        async with SessionLocal() as own_db:
            own_db.add(
                CaseRetryRequest(
                    task_id=task_id,
                    case_id=case_id,
                    status="QUEUED",
                    requested_by=requested_by,
                    origin_task_status=origin_task_status,
                )
            )
            try:
                await own_db.commit()
            except IntegrityError:
                await own_db.rollback()
                return False
        return True

    @staticmethod
    async def _pop_next_queued_retry_case(task_id: int) -> int | None:
        """从持久化队列拉取下一条 QUEUED 用例（支持跨实例追加重试被持有方消费）。"""
        async with SessionLocal() as db:
            cid = await db.scalar(
                select(CaseRetryRequest.case_id)
                .where(
                    CaseRetryRequest.task_id == task_id,
                    CaseRetryRequest.status == "QUEUED",
                )
                .order_by(CaseRetryRequest.id.asc())
                .limit(1)
            )
            return int(cid) if cid is not None else None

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
    async def _start_or_enqueue(self, task_id: int) -> bool:
        """生产模式统一入队交给 Worker 池；单机/测试保持进程内启动。"""
        if settings.inline_worker_enabled:
            return await self.start(task_id)
        from agent_eval.services.engine.queue import request_task_start

        return await request_task_start(task_id)

    async def start(
        self, task_id: int, *, retry_failed: bool = False, resume: bool = False
    ) -> bool:
        async with self._lock(task_id):
            if self.is_running(task_id):
                return False
            # 状态守卫：普通启动只接受 PENDING；重跑/续做走显式语义。
            async with SessionLocal() as db:
                task = (
                    await db.execute(
                        select(BatchTask)
                        .where(BatchTask.id == task_id)
                        .with_for_update()
                    )
                ).scalar_one_or_none()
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
                state = await control_store.get_state(task_id)
                # R4-A06：默认 inline 模式对 retry_failed/resume 同样拒绝
                # ABORTING（控制面或 DB），避免强制把 DB 写回 RUNNING 覆盖终止意图；
                # 普通启动（PENDING）保持既有语义：允许带 ABORTING 起 worker 走统一收口。
                if (retry_failed or resume) and (
                    state == ControlState.ABORTING.value
                    or str(task.control_state or "")
                    == ControlState.ABORTING.value
                ):
                    return False
                if not (retry_failed or resume) and state == "ABORTED":
                    # ABORTED 已是终态，不再拉起；ABORTING 允许启动，让 worker
                    # 走统一的“带终止意图”收口路径，避免卡在 PENDING。
                    return False
                previous_control_state = task.control_state
                previous_start_requested_at = task.start_requested_at
                start_requested_written = False
                written_start_requested_at: datetime | None = None
                if task.start_requested_at is None:
                    task.start_requested_at = now()
                    start_requested_written = True
                    written_start_requested_at = task.start_requested_at
                    await db.commit()
            previous_store_state = state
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
            # SR-13：持分布式锁与运行租约后刷新控制面基线，避免使用锁外旧状态回滚覆盖并发写入。
            previous_store_state = await control_store.get_state(task_id)

            async def _rollback_start(*, restore_control: bool = False) -> None:
                """R5-A13：失败回滚不得覆盖并发写入的 ABORTING。

                * 不再无条件恢复 ``previous_store_state`` / ``previous_control_state``；
                * 行锁内仅当 ``start_requested_at`` 仍为本次写入值时条件恢复；
                * 仅当 ``restore_control=True``（transition 已写入 RUNNING 后同步 DB
                  失败）时按条件回滚控制面；先完成 DB 条件回滚，再释放租约与分布式锁。
                """
                restored_store_state = (
                    await control_store.get_state(task_id) if restore_control else None
                )
                async with SessionLocal() as restore_db:
                    row = (
                        await restore_db.execute(
                            select(BatchTask)
                            .where(BatchTask.id == task_id)
                            .with_for_update()
                        )
                    ).scalar_one_or_none()
                    if row is not None:
                        changed = False
                        if (
                            start_requested_written
                            and written_start_requested_at is not None
                            and row.start_requested_at == written_start_requested_at
                        ):
                            row.start_requested_at = previous_start_requested_at
                            changed = True
                        if (
                            restore_control
                            and str(row.control_state or "")
                            == ControlState.RUNNING.value
                        ):
                            row.control_state = previous_control_state
                            changed = True
                        elif (
                            restore_control
                            and restored_store_state == ControlState.ABORTING.value
                            and str(row.control_state or "")
                            != ControlState.ABORTING.value
                        ):
                            # 控制面已被并发 abort 置为 ABORTING：DB 对齐为 ABORTING（绝不写回旧态）。
                            row.control_state = ControlState.ABORTING.value
                            changed = True
                        if changed:
                            await restore_db.commit()
                if restore_control:
                    # R6-A04：条件原子清理/恢复，避免 get_state 与 clear 之间并发
                    # 写入的 ABORTING 被无条件 clear 误删。
                    if previous_store_state is None:
                        await control_store.clear_if_state(
                            task_id, expected=ControlState.RUNNING.value
                        )
                    else:
                        await control_store.transition(
                            task_id,
                            previous_store_state,
                            expected={ControlState.RUNNING.value},
                        )
                await self._release_run_lease(task_id, token)
                await control_store.release_lock(self._task_lock_name(task_id), token)

            # 在任务内锁保护下同步将控制面置为 RUNNING（仅当非 ABORTING），
            # 消除 retry-failed/resume 启动后控制面仍停留在旧终态导致 abort() 丢失的竞态窗口。
            if retry_failed or resume:
                # R4-A06：retry/resume 必须确认条件切换真正成功，失败回滚 DB 且不启动 worker。
                transitioned = await control_store.transition(
                    task_id,
                    ControlState.RUNNING.value,
                    expected={None, "RUNNING", "FINISHED", "FAILED", "ABORTED"},
                )
                if not transitioned:
                    await _rollback_start(restore_control=False)
                    logger.warning(
                        "控制面状态切换失败，跳过启动 task=%s state=%s",
                        task_id,
                        previous_store_state,
                    )
                    return False
                abort_start = False
                db_aborting = False
                task_missing = False
                try:
                    async with SessionLocal() as db:
                        row = (
                            await db.execute(
                                select(BatchTask)
                                .where(BatchTask.id == task_id)
                                .with_for_update()
                            )
                        ).scalar_one_or_none()
                        if row is None:
                            task_missing = True
                            abort_start = True
                        elif str(row.control_state or "") == (
                            ControlState.ABORTING.value
                        ):
                            db_aborting = True
                            abort_start = True
                        else:
                            current_store_state = await control_store.get_state(task_id)
                            if current_store_state != ControlState.RUNNING.value:
                                abort_start = True
                            else:
                                row.control_state = ControlState.RUNNING.value
                                await db.commit()
                except Exception:
                    await _rollback_start(restore_control=True)
                    logger.exception("同步任务控制态失败，已回滚启动 task=%s", task_id)
                    return False
                if abort_start:
                    # SR-13：行锁内发现并发 ABORTING / 控制面已非 RUNNING，中止启动且不覆写；
                    # 若 DB 已为 ABORTING 而 Redis 刚被本分支置为 RUNNING，条件对齐回 ABORTING。
                    if db_aborting:
                        await control_store.transition(
                            task_id,
                            ControlState.ABORTING.value,
                            expected={ControlState.RUNNING.value},
                        )
                    await _rollback_start(restore_control=task_missing)
                    logger.warning(
                        "任务启动期间检测到并发终止，已中止启动 task=%s", task_id
                    )
                    return False
            else:
                # 普通启动允许 ABORTING 进入 worker 收口路径；条件切换仅尽力同步控制位。
                await control_store.transition(
                    task_id,
                    ControlState.RUNNING.value,
                    expected={None, "RUNNING"},
                )
            self._run_tokens[task_id] = token
            worker = asyncio.create_task(
                self._run(task_id, retry_failed, resume, run_token=token)
            )
            self._workers[task_id] = worker
        return True

    async def _enqueue_retry_requests_no_inline(
        self,
        task_id: int,
        case_ids: list[int],
        *,
        requested_by: str | None,
    ) -> list[int]:
        """生产分离模式：只持久化重试请求，绝不在 API 进程启动执行器。"""
        accepted: list[int] = []
        stage: str | None = None
        async with open_bypass_session() as db:
            task = await db.scalar(
                select(BatchTask)
                .where(BatchTask.id == task_id)
                .with_for_update()
            )
            if task is None or not task_is_run(task):
                return []
            state = await control_store.get_state(task_id)
            aborting = (
                state == ControlState.ABORTING.value
                or str(task.control_state or "") == ControlState.ABORTING.value
            )
            if aborting:
                return []
            status = str(task.status)
            if state == ControlState.ABORTED.value and status == TaskStatus.RUNNING.value:
                # 运行中的任务控制位却已终止：处于终止收口窗口，不再追加。
                return []
            if status == TaskStatus.RUNNING.value:
                has_active = await db.scalar(
                    select(CaseRetryRequest.id)
                    .where(
                        CaseRetryRequest.task_id == task_id,
                        CaseRetryRequest.status.in_(["QUEUED", "RUNNING"]),
                    )
                    .limit(1)
                )
                if has_active is None:
                    return []
            elif status not in TASK_TERMINAL_STATUSES:
                return []
            for cid in case_ids:
                try:
                    async with db.begin_nested():
                        db.add(
                            CaseRetryRequest(
                                project_id=task.project_id,
                                task_id=task_id,
                                case_id=cid,
                                status="QUEUED",
                                requested_by=requested_by,
                                # 记录重试触发前的任务状态：队列收口时据此保留原终态
                                origin_task_status=status,
                            )
                        )
                        await db.flush()
                except IntegrityError:
                    continue
                accepted.append(cid)
            if not accepted:
                await db.rollback()
                return []
            if status != TaskStatus.RUNNING.value:
                task.status = TaskStatus.RUNNING.value
                task.control_state = ControlState.RUNNING.value
                task.started_at = task.started_at or now()
                task.finished_at = None
                task.error_message = None
            stage = await db.scalar(
                select(Project.stage).where(Project.id == task.project_id)
            )
            await db.commit()
        # 控制位同步翻转为 RUNNING：Worker 的 promote / finalize 均以控制位为准，
        # 否则已终止任务上的重试会被误判为终止意图而直接收口为 ABORTED。
        # 若在受理窗口内到达终止意图（ABORTING），放弃本批受理保持终止语义。
        if not await control_store.transition(
            task_id,
            ControlState.RUNNING.value,
            expected={None, "RUNNING", "FINISHED", "FAILED", "ABORTED"},
        ):
            async with open_bypass_session() as db:
                await db.execute(
                    delete(CaseRetryRequest).where(
                        CaseRetryRequest.task_id == task_id,
                        CaseRetryRequest.status == "QUEUED",
                        CaseRetryRequest.case_id.in_(accepted),
                    )
                )
                task = await db.scalar(
                    select(BatchTask).where(BatchTask.id == task_id).with_for_update()
                )
                if task is not None and status != TaskStatus.RUNNING.value:
                    task.status = status
                    task.control_state = control_state_for_status(status)
                    task.finished_at = now()
                await db.commit()
            return []
        if accepted:
            await control_store.wake_stage(stage or "ALL")
            logger.info(
                "单用例重试已写入持久化队列，等待 Worker 消费 task=%s cases=%s",
                task_id,
                accepted,
            )
        return accepted

    async def retry_cases(
        self,
        task_id: int,
        case_ids: list[int],
        *,
        requested_by: str | None = None,
    ) -> list[int]:
        """原子批量提交单用例重试，避免逐条入队时发生状态抖动。

        返回实际被受理的 case_id 列表；若整批执行中、任务为计划容器、状态不可重试
        或已进入终止流程，返回空列表。支持多实例场景下跨节点追加到活跃重试队列。
        """
        ordered = list(dict.fromkeys(int(cid) for cid in case_ids))
        if not ordered:
            return []
        if not settings.inline_worker_enabled:
            return await self._enqueue_retry_requests_no_inline(
                task_id, ordered, requested_by=requested_by
            )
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
                    if not await self._enqueue_retry_request(
                        task_id, cid, requested_by=requested_by
                    ):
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
                # 跨实例追加：若远端实例正在消费该任务的单用例重试队列，直接写 DB 队列由持有方消费。
                if await self._not_aborted(task_id):
                    async with SessionLocal() as db:
                        task = await db.get(BatchTask, task_id)
                        active_retry = (
                            await db.scalar(
                                select(CaseRetryRequest.id)
                                .where(
                                    CaseRetryRequest.task_id == task_id,
                                    CaseRetryRequest.status.in_(["QUEUED", "RUNNING"]),
                                )
                                .limit(1)
                            )
                            if task is not None
                            and str(task.status) == TaskStatus.RUNNING.value
                            and str(task.control_state) != ControlState.ABORTING.value
                            else None
                        )
                    if active_retry is not None:
                        accepted_remote: list[int] = []
                        for cid in ordered:
                            if await self._enqueue_retry_request(
                                task_id, cid, requested_by=requested_by
                            ):
                                accepted_remote.append(cid)
                        if accepted_remote:
                            logger.info(
                                "单用例重试已跨实例写入持久化队列 task=%s cases=%s",
                                task_id,
                                accepted_remote,
                            )
                        return accepted_remote
                logger.warning("任务已由其他实例执行，跳过单用例重试 task=%s", task_id)
                return []

            if not await self._acquire_run_lease(task_id, token):
                await control_store.release_lock(self._task_lock_name(task_id), token)
                logger.info("数据库运行租约被占用，跳过单用例重试 task=%s", task_id)
                return []

            started_worker = False
            enqueued: list[int] = []
            try:
                async with SessionLocal() as db:
                    task = await db.scalar(
                        select(BatchTask)
                        .where(BatchTask.id == task_id)
                        .with_for_update()
                    )
                    if (
                        task is None
                        or not task_is_run(task)
                        or str(task.status) not in TASK_TERMINAL_STATUSES
                    ):
                        return []
                    state = await control_store.get_state(task_id)
                    if (
                        state == ControlState.ABORTING.value
                        or str(task.control_state) == ControlState.ABORTING.value
                    ):
                        # 与终止指令竞态：保持终止语义，不把控制面翻转回去。
                        task.status = TaskStatus.ABORTED
                        task.control_state = ControlState.ABORTED.value
                        task.finished_at = now()
                        closed = await self._close_running_executions(db, task_id)
                        metrics = await compute_task_metrics(db, task)
                        apply_metrics_to_task(task, metrics)
                        await db.commit()
                        await self._publish_aborted_executions(closed)
                        await control_store.set_state(task_id, ControlState.ABORTED.value)
                        await self._publish_status(task)
                        logger.info("单用例重试与终止指令竞态，保持终止 task=%s", task_id)
                        return []

                    # 先在同一事务内用 savepoint 落库重试请求，有新增入队后再推进控制面，
                    # 避免全部重复跳过时把 control_store 误置为 RUNNING 且不额外开连接。
                    for cid in ordered:
                        if await self._enqueue_retry_request(
                            task_id,
                            cid,
                            requested_by=requested_by,
                            db=db,
                            origin_task_status=str(task.status),
                        ):
                            enqueued.append(cid)
                    if not enqueued:
                        await db.rollback()
                        return []
                    if not await control_store.transition(
                        task_id,
                        ControlState.RUNNING.value,
                        expected={None, "RUNNING", "FINISHED", "FAILED", "ABORTED"},
                    ):
                        await db.rollback()
                        return []
                    self._retry_origin[task_id] = (
                        str(task.status),
                        str(task.control_state),
                        task.error_message,
                    )
                    task.status = TaskStatus.RUNNING
                    task.control_state = ControlState.RUNNING.value
                    task.started_at = task.started_at or now()
                    task.finished_at = None
                    await db.commit()

                self._run_tokens[task_id] = token
                self._retry_mode.add(task_id)
                self._retry_cases[task_id] = set(enqueued)
                self._retry_queues[task_id] = deque(enqueued)
                worker = asyncio.create_task(
                    self._run_case_retries(task_id, run_token=token)
                )
                self._workers[task_id] = worker
                started_worker = True
                logger.info("单用例重试已启动 task=%s cases=%s", task_id, enqueued)
                return enqueued
            finally:
                if not started_worker:
                    await self._release_run_lease(task_id, token)
                    await control_store.release_lock(self._task_lock_name(task_id), token)

    async def retry_case(
        self, task_id: int, case_id: int, *, requested_by: str | None = None
    ) -> bool:
        """提交单用例重试；与 :meth:`start` 互斥，多条单用例重试顺序排队。"""
        accepted = await self.retry_cases(
            task_id, [case_id], requested_by=requested_by
        )
        return bool(accepted)

    async def abort(self, task_id: int) -> None:
        """下发任务终止指令：持任务锁避免与启动/重试状态翻转竞态。

        A3-06：所有分支都先取得 DB 行锁确认任务状态，只有任务尚未终态并已把
        DB ``control_state`` 写成 ``ABORTING`` 后才写 Redis ``ABORTING``；若 DB
        已是终态，则将 Redis 对齐为 ``control_state_for_status(task.status)``，
        绝不把终态任务的控制面覆盖成 ``ABORTING``。
        """
        alignment_states: set[str | None] = {
            None,
            "RUNNING",
            "ABORTING",
            "ABORTED",
            "FINISHED",
            "FAILED",
        }
        async with self._lock(task_id):
            if self.is_running(task_id):
                async with SessionLocal() as db:
                    task = await db.scalar(
                        select(BatchTask)
                        .where(BatchTask.id == task_id)
                        .with_for_update()
                    )
                    if task is None:
                        await db.rollback()
                        return
                    if str(task.status) in TASK_TERMINAL_STATUSES:
                        target = control_state_for_status(str(task.status))
                        await control_store.transition(
                            task_id,
                            target,
                            expected=alignment_states,
                        )
                        await db.commit()
                        logger.info(
                            "任务已终态，控制面对齐为 %s 而非 ABORTING task=%s status=%s",
                            target,
                            task_id,
                            task.status,
                        )
                        return
                    if (
                        task.schedule_type == TaskScheduleType.IMMEDIATE.value
                        and task.schedule_source_id is None
                        and max(1, int(task.repeat_rounds or 1)) > 1
                    ):
                        task.schedule_active = False
                    task.control_state = ControlState.ABORTING.value
                    # 持行锁期间条件写入 Redis ABORTING，避免先 commit 释放行锁后覆盖并发 resume 的新 RUNNING。
                    previous_state = await control_store.get_state(task_id)
                    transitioned = await control_store.transition(
                        task_id,
                        ControlState.ABORTING.value,
                        expected={None, "RUNNING", "ABORTING"},
                    )
                    try:
                        await db.commit()
                    except Exception:
                        await db.rollback()
                        if transitioned and previous_state != ControlState.ABORTING.value:
                            try:
                                if previous_state is None:
                                    await control_store.clear_if_state(
                                        task_id, expected=ControlState.ABORTING.value
                                    )
                                else:
                                    await control_store.transition(
                                        task_id,
                                        previous_state,
                                        expected={ControlState.ABORTING.value},
                                    )
                            except Exception:
                                logger.warning(
                                    "abort(local) DB 提交失败后恢复控制面失败 task=%s",
                                    task_id,
                                    exc_info=True,
                                )
                        raise
                    await self._publish_status(task)
                logger.info("任务终止指令已下发 task=%s", task_id)
                return

            # 本实例没有 worker 时，先检查是否有其他实例持有运行锁：
            # 否则直接把 DB 改成 ABORTED 会把其他实例正在跑的任务覆盖掉。
            lock_name = self._task_lock_name(task_id)
            token = uuid.uuid4().hex
            if not await control_store.acquire_lock(
                lock_name, token, settings.task_run_lock_ttl_seconds
            ):
                # 远端实例持有运行锁：先取 DB 行锁落库终止意图，再同步控制面。
                async with SessionLocal() as db:
                    task = await db.scalar(
                        select(BatchTask)
                        .where(BatchTask.id == task_id)
                        .with_for_update()
                    )
                    if task is None:
                        await db.rollback()
                        return
                    status = str(task.status)
                    if status in TASK_TERMINAL_STATUSES:
                        target = control_state_for_status(status)
                        await control_store.transition(
                            task_id, target, expected=alignment_states
                        )
                        await db.commit()
                        logger.info(
                            "远端任务已终态，控制面对齐为 %s 而非 ABORTING task=%s status=%s",
                            target,
                            task_id,
                            status,
                        )
                        return
                    if status in TASK_ACTIVE_STATUSES:
                        if (
                            task.schedule_type == TaskScheduleType.IMMEDIATE.value
                            and task.schedule_source_id is None
                            and max(1, int(task.repeat_rounds or 1)) > 1
                        ):
                            task.schedule_active = False
                        task.control_state = ControlState.ABORTING.value
                        # 持行锁期间条件写入 Redis ABORTING，杜绝释放行锁后 ABA 覆盖新 resume RUNNING。
                        previous_state = await control_store.get_state(task_id)
                        transitioned = await control_store.transition(
                            task_id,
                            ControlState.ABORTING.value,
                            expected={None, "RUNNING", "ABORTING"},
                        )
                        try:
                            await db.commit()
                        except Exception:
                            await db.rollback()
                            if transitioned and previous_state != ControlState.ABORTING.value:
                                try:
                                    if previous_state is None:
                                        await control_store.clear_if_state(
                                            task_id, expected=ControlState.ABORTING.value
                                        )
                                    else:
                                        await control_store.transition(
                                            task_id,
                                            previous_state,
                                            expected={ControlState.ABORTING.value},
                                        )
                                except Exception:
                                    logger.warning(
                                        "abort(remote) DB 提交失败后恢复控制面失败 task=%s",
                                        task_id,
                                        exc_info=True,
                                    )
                            raise
                        await self._publish_status(task)
                    else:
                        await db.commit()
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
                        # 已完成/失败的批次不能被终止回写；持行锁期间把控制面对账到真实终态。
                        await control_store.transition(
                            task_id,
                            control_state_for_status(str(task.status)),
                            expected=alignment_states,
                        )
                        await db.commit()
                        return
                    if (
                        task.schedule_type == TaskScheduleType.IMMEDIATE.value
                        and task.schedule_source_id is None
                        and max(1, int(task.repeat_rounds or 1)) > 1
                    ):
                        task.schedule_active = False
                    task.status = TaskStatus.ABORTED
                    task.control_state = ControlState.ABORTED.value
                    task.finished_at = now()
                    closed = await self._close_running_executions(db, task_id)
                    metrics = await compute_task_metrics(db, task)
                    apply_metrics_to_task(task, metrics)
                    # R1-08：DB 行锁仍持有时条件定稿控制面；并发 retry_failed/resume
                    # 必须等待本事务提交后再条件迁移 RUNNING，绝不会被迟到的无条件生效覆盖。
                    previous_state = await control_store.get_state(task_id)
                    transitioned = await control_store.transition(
                        task_id,
                        ControlState.ABORTED.value,
                        expected={
                            None,
                            "RUNNING",
                            "ABORTING",
                            "ABORTED",
                            "FINISHED",
                            "FAILED",
                        },
                    )
                    try:
                        await db.commit()
                    except Exception:
                        await db.rollback()
                        if transitioned:
                            try:
                                if previous_state is None:
                                    await control_store.clear_if_state(
                                        task_id,
                                        expected=ControlState.ABORTED.value,
                                    )
                                elif previous_state != ControlState.ABORTED.value:
                                    await control_store.transition(
                                        task_id,
                                        previous_state,
                                        expected={ControlState.ABORTED.value},
                                    )
                            except Exception:
                                logger.warning(
                                    "abort DB 提交失败后恢复控制面失败 task=%s",
                                    task_id,
                                    exc_info=True,
                                )
                        raise
                    await emit_task_terminal_notification(task, metrics)
                    await self._publish_aborted_executions(closed)
                    await self._publish_status(task)
            finally:
                await control_store.release_lock(lock_name, token)
        self._cleanup_locks(task_id)
        logger.info("任务终止指令已下发 task=%s", task_id)

    async def shutdown(self) -> None:
        self._shutting_down = True
        try:
            from agent_eval.services.engine.queue import inline_runner

            await inline_runner.shutdown()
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
                    # AUDIT-022：人工/故障终止不是被测 Agent 失败，pass_flag 保持 NULL
                    pass_flag=None,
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
                aborted_ids = await self._close_running_executions(
                    db, fresh.id, "服务重启导致执行中断"
                )
                metrics = await compute_task_metrics(db, fresh)
                apply_metrics_to_task(fresh, metrics)
                await db.commit()
                await self._publish_aborted_executions(aborted_ids)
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

        Worker 队列模式（``inline_worker_enabled=False``）下**禁止**在本进程调用
        ``_run``：无活跃执行的 RUNNING 任务要么全部用例已有终态（交 ``finalize_task``
        收口），要么仍有未完成用例（交 ``request_task_start(resume=True)`` 重新入队，
        由 Worker 池执行）。内联执行产生的记录无租约，重启后会永久卡死。
        """
        inline = settings.inline_worker_enabled
        # Worker 队列模式：RUNNING 任务的在途/排队 ExecutionRecord 由 worker
        # 用例租约驱动，调度器不能把它当成"无人推进"而收口重跑。否则 cron
        # 的周期自愈会在 15s 后把长耗时任务误杀为 ABORTED。
        if not inline:
            async with SessionLocal() as db:
                active_execution = await db.scalar(
                    select(ExecutionRecord.id)
                    .where(
                        ExecutionRecord.task_id == task_id,
                        ExecutionRecord.status.in_(
                            [
                                ExecutionStatus.RUNNING.value,
                                ExecutionStatus.QUEUED.value,
                            ]
                        ),
                    )
                    .limit(1)
                )
            if active_execution is not None:
                logger.info(
                    "Worker 队列模式存在在途/排队执行，跳过调度器接管 task=%s",
                    task_id,
                )
                return False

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
            # 必须先拿数据库运行租约，再收口在途 ExecutionRecord，避免 Redis 重启/降级时
            # 把另一实例仍在推进的在途执行误标为 ABORTED。
            if not await self._acquire_run_lease(task_id, token):
                await control_store.release_lock(lock_name, token)
                logger.info("数据库运行租约被占用，暂不接管 task=%s", task_id)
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
                    abort_intended = state in {
                        ControlState.ABORTING.value,
                        ControlState.ABORTED.value,
                    } or str(task.control_state) in {
                        ControlState.ABORTING.value,
                        ControlState.ABORTED.value,
                    }
                    if abort_intended:
                        # 用户在重启前已明确终止：保持终止语义，不自动拉起
                        task.status = TaskStatus.ABORTED
                        task.control_state = ControlState.ABORTED.value
                        task.finished_at = task.finished_at or now()
                        task.error_message = "服务重启时任务正在终止，已保持终止状态"
                        closed = await self._close_running_executions(
                            db, task_id, "服务重启导致执行中断"
                        )
                        metrics = await compute_task_metrics(db, task)
                        apply_metrics_to_task(task, metrics)
                        await db.commit()
                        await self._publish_aborted_executions(closed)
                        await control_store.set_state(task_id, ControlState.ABORTED.value)
                        await self._publish_status(task)
                        logger.info(
                            "重启恢复：任务带终止意图，已收口为已终止 task=%s", task_id
                        )
                        return False
                    if not await control_store.transition(
                        task_id,
                        ControlState.RUNNING.value,
                        expected={None, "RUNNING", "FINISHED", "FAILED"},
                    ):
                        # 终止意图在接管窗口内到达：不要拉起 worker。
                        task.status = TaskStatus.ABORTED
                        task.control_state = ControlState.ABORTED.value
                        task.finished_at = task.finished_at or now()
                        task.error_message = "接管前收到终止指令，已保持终止状态"
                        closed = await self._close_running_executions(
                            db, task_id, "服务重启导致执行中断"
                        )
                        metrics = await compute_task_metrics(db, task)
                        apply_metrics_to_task(task, metrics)
                        await db.commit()
                        await self._publish_aborted_executions(closed)
                        await control_store.set_state(task_id, ControlState.ABORTED.value)
                        await self._publish_status(task)
                        return False
                    if not inline:
                        # Worker 队列模式：绝不在本进程内联 _run。无活跃执行时按
                        # 用例终态二分处理，锁与租约在 finally 中统一释放。
                        latest = {
                            record.case_id: record
                            for record in await latest_executions(db, task.id)
                        }
                        unfinished = sum(
                            1
                            for raw in (task.case_ids or [])
                            if int(raw) not in latest
                            or latest[int(raw)].status in UNFINISHED_STATUSES
                        )
                        task.control_state = ControlState.RUNNING.value
                        task.error_message = None
                        task.finished_at = None
                        await db.commit()
                        from agent_eval.services.engine.queue import (
                            finalize_task,
                            request_task_start,
                        )

                        # 必须先释放行锁，否则 request_task_start/finalize_task 对
                        # 同一任务行加锁会与本会话互相等待。
                        if unfinished > 0:
                            recovered = await request_task_start(
                                task_id, resume=True, allow_running=True
                            )
                            if recovered:
                                logger.warning(
                                    "重启恢复：已把 %d 条未完成用例重新入队交由 Worker 执行 task=%s",
                                    unfinished,
                                    task_id,
                                )
                            return recovered
                        final_status = await finalize_task(task_id)
                        if final_status is not None:
                            logger.warning(
                                "重启恢复：全部用例已有终态，已收口任务 task=%s status=%s",
                                task_id,
                                final_status,
                            )
                        return final_status is not None
                    # 中断续做：把在途记录收口为 ABORTED（保留审计痕迹），
                    # 续做时这些用例会被重新执行，最终结果不残留终止态。
                    closed = await self._close_running_executions(
                        db, task_id, "服务重启导致执行中断"
                    )
                    task.control_state = ControlState.RUNNING.value
                    task.error_message = None
                    task.finished_at = None
                    metrics = await compute_task_metrics(db, task)
                    apply_metrics_to_task(task, metrics)
                    await db.commit()
                    await self._publish_aborted_executions(closed)
                if not await control_store.transition(
                    task_id,
                    ControlState.RUNNING.value,
                    expected={None, "RUNNING"},
                ):
                    return False
                if self._run_tokens.get(task_id) or self.is_running(task_id):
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
                    await self._release_run_lease(task_id, token)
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
        with project_context(None, None, True):
            lease_ok = await self._owns_run_lease(task_id, run_token)
        if not lease_ok:
            logger.warning("运行租约不匹配，忽略执行 task=%s", task_id)
            if self._run_tokens.get(task_id) == run_token:
                self._run_tokens.pop(task_id, None)
            if self._workers.get(task_id) is asyncio.current_task():
                self._workers.pop(task_id, None)
            return
        project_id, project_stage, project_domain_id, project_domain_code = (
            await self._load_task_project(task_id)
        )
        pid_token = current_project_id_var.set(project_id)
        stage_token = current_project_stage_var.set(project_stage)
        domain_token = current_domain_id_var.set(project_domain_id)
        domain_code_token = current_domain_code_var.set(project_domain_code)
        bypass_token = rls_bypass_var.set(False)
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
            # 启动阶段的终止检查与状态翻转在任务内锁保护下原子完成，
            # 杜绝 abort() 落在「读 ABORTING」与「写 RUNNING」之间的竞态窗口。
            async with self._lock(task_id), SessionLocal() as db:
                task = await db.scalar(
                    select(BatchTask)
                    .where(BatchTask.id == task_id)
                    .with_for_update()
                )
                if task is None:
                    logger.warning("任务不存在 task=%s", task_id)
                    return

                abort_states = {
                    ControlState.ABORTING.value,
                    ControlState.ABORTED.value,
                }
                if (
                    await control_store.get_state(task_id) in abort_states
                    or str(task.control_state) in abort_states
                ):
                    closed = await self._close_running_executions(db, task_id)
                    task.status = TaskStatus.ABORTED
                    task.control_state = ControlState.ABORTED.value
                    task.finished_at = now()
                    task.error_message = "启动过程中收到终止指令，保持终止状态"
                    metrics = await compute_task_metrics(db, task)
                    apply_metrics_to_task(task, metrics)
                    await db.commit()
                    await emit_task_terminal_notification(task, metrics)
                    await self._publish_aborted_executions(closed)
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
                    state = await control_store.get_state(task_id)
                    aborted = state in abort_states or str(task.control_state) in abort_states
                    if aborted:
                        closed = await self._close_running_executions(db, task_id)
                        task.status = TaskStatus.ABORTED
                        task.control_state = ControlState.ABORTED.value
                    else:
                        closed = []
                        task.status = TaskStatus.COMPLETED
                        task.control_state = ControlState.FINISHED.value
                        task.error_message = None
                    task.finished_at = now()
                    metrics = await compute_task_metrics(db, task)
                    apply_metrics_to_task(task, metrics)
                    await db.commit()
                    await emit_task_terminal_notification(task, metrics)
                    await self._publish_aborted_executions(closed)
                    await control_store.set_state(
                        task_id,
                        ControlState.ABORTED.value
                        if aborted
                        else ControlState.FINISHED.value,
                    )
                    await self._publish_status(task)
                    need_next_round = not aborted
                else:
                    if not await control_store.transition(
                        task_id,
                        ControlState.RUNNING.value,
                        expected={None, "RUNNING"},
                    ):
                        closed = await self._close_running_executions(db, task_id)
                        task.status = TaskStatus.ABORTED
                        task.control_state = ControlState.ABORTED.value
                        task.finished_at = now()
                        task.error_message = "启动过程中收到终止指令，保持终止状态"
                        metrics = await compute_task_metrics(db, task)
                        apply_metrics_to_task(task, metrics)
                        await db.commit()
                        await self._publish_aborted_executions(closed)
                        await control_store.set_state(task_id, ControlState.ABORTED.value)
                        await self._publish_status(task)
                        return
                    need_next_round = False
                    task.status = TaskStatus.RUNNING
                    task.control_state = ControlState.RUNNING.value
                    task.started_at = task.started_at or now()
                    task.finished_at = None
                    task.error_message = None
                    await db.commit()

                environment_id = task.environment_id
                # 初始值从任务行读取；执行期间由 runtime_refresher 周期热更新。
                runtime = TaskRuntimeConfig.from_task(task)
                task_name = task.name

            if not case_ids:
                if need_next_round:
                    try:
                        await self._start_next_round(task_id)
                    except Exception:
                        logger.exception("连续轮次启动失败 task=%s", task_id)
                return

            # 续做 / 失败重跑写入不同来源，Trace 与导出可区分本次补跑的性质；
            # 自动重试仍统一记为 RETRY。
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

            def _retry_limit(error_kind: str) -> int:
                if error_kind == ERROR_KIND_ENV:
                    return max(
                        runtime.max_error_retries if runtime.retry_on_error else 0,
                        runtime.max_env_retries if runtime.retry_on_env_error else 0,
                    )
                if runtime.retry_on_error and error_kind in RETRYABLE_ERROR_KINDS:
                    return runtime.max_error_retries
                return 0

            async def worker(case_id: int) -> None:
                async with semaphore:
                    attempt = 0
                    attempt_base = attempt_bases.get(case_id, 0)

                    async def on_started(execution_id: int) -> None:
                        await self._publish_case_started(task_id, execution_id)

                    while True:
                        if not await self._not_aborted(task_id):
                            return
                        await limiter.acquire()
                        snapshot, version = await self._load_case_snapshot(case_id)
                        if snapshot is None:
                            logger.warning("用例不存在或已删除 case=%s", case_id)
                            execution_id = await self._record_missing_case_error(
                                task_id=task_id,
                                case_id=case_id,
                                environment_id=environment_id,
                                source=base_source,
                                attempt_no=attempt_base + attempt + 1,
                            )
                            await self._publish_progress(
                                task_id, execution_id, case_id, 0
                            )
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
                        retry_limit = _retry_limit(error_kind)
                        # R1-D06：与队列侧 attempt_no 总上限语义对齐——当前执行的
                        # attempt_no 超过 limit 后不再自动重试（续做/重跑不重置预算）。
                        current_attempt_no = attempt_base + attempt + 1
                        if retry_limit <= 0 or current_attempt_no > retry_limit:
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
                        # 退避期间配置可能已被调整：按最新配置重新计算上限。
                        current_limit = _retry_limit(error_kind)
                        if current_limit <= 0 or (attempt_base + attempt) > current_limit:
                            return

            worker_tasks = [asyncio.create_task(worker(cid)) for cid in case_ids]
            pending = set(worker_tasks)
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
                if state in {ControlState.ABORTING.value, ControlState.ABORTED.value}:
                    aborted = True
                    for worker_task in pending:
                        worker_task.cancel()
                    await asyncio.gather(*pending, return_exceptions=True)
                    pending = set()
                    break

            # 最后一个 worker 完成与终止指令可能同时到达：收口前再读一次控制面，
            # 避免把刚被其他实例终止的任务覆盖成 COMPLETED，甚至继续派生下一轮。
            async with self._lock(task_id):
                state = await control_store.get_state(task_id)
                if state in {ControlState.ABORTING.value, ControlState.ABORTED.value}:
                    aborted = True

                async with SessionLocal() as db:
                    task = await db.scalar(
                        select(BatchTask)
                        .where(BatchTask.id == task_id)
                        .with_for_update()
                    )
                    if task is None:
                        return
                    # 租约围栏校验：若运行租约已易主给其他实例，严禁覆盖新持有方的状态与在途记录。
                    if run_token is not None and task.run_token not in {None, run_token}:
                        logger.warning(
                            "任务运行租约已易主，本实例放弃终态写入 task=%s local=%s owner=%s",
                            task_id,
                            run_token[:8],
                            str(task.run_token)[:8],
                        )
                        return
                    # 行锁内再次读取控制面：终止指令若落在 worker 完成与收口之间，
                    # 必须以 ABORTED 收口，不能被 COMPLETED 覆盖。
                    state = await control_store.get_state(task_id)
                    if (
                        state in {ControlState.ABORTING.value, ControlState.ABORTED.value}
                        or str(task.control_state) == ControlState.ABORTING.value
                    ):
                        aborted = True
                    if aborted:
                        closed = await self._close_running_executions(db, task_id)
                        task.status = TaskStatus.ABORTED
                        task.control_state = ControlState.ABORTED.value
                    elif worker_errors:
                        # 用例 worker 异常属于编排层异常：不能把任务误报为 COMPLETED，
                        # 同时收口可能残留的在途执行记录。
                        closed = await self._close_running_executions(db, task_id)
                        task.status = TaskStatus.FAILED
                        task.control_state = ControlState.FAILED.value
                        task.error_message = (
                            f"{len(worker_errors)} 个用例 worker 异常: "
                            f"{worker_errors[0]}"
                        )[:2000]
                    else:
                        closed = []
                        task.status = TaskStatus.COMPLETED
                        task.control_state = ControlState.FINISHED.value
                        task.error_message = None
                    task.finished_at = now()
                    metrics = await compute_task_metrics(db, task)
                    apply_metrics_to_task(task, metrics)
                    # 非周期多轮链的最后一轮若以 ABORTED 结束，同步关闭根任务 schedule_active，
                    # 避免计划行持续展示无意义的「停止计划」按钮。
                    root_to_publish: BatchTask | None = None
                    if (
                        aborted
                        and max(1, int(task.repeat_rounds or 1)) > 1
                        and max(1, int(task.round_index or 1))
                        >= max(1, int(task.repeat_rounds or 1))
                    ):
                        root_id = task.schedule_source_id or task.id
                        root_obj = task if root_id == task.id else await db.get(BatchTask, root_id)
                        if (
                            root_obj is not None
                            and str(root_obj.schedule_type) not in PERIODIC_SCHEDULE_TYPES
                            and root_obj.schedule_active
                        ):
                            root_obj.schedule_active = False
                            if root_obj.id != task.id:
                                root_to_publish = root_obj
                    await db.commit()
                    await emit_task_terminal_notification(task, metrics)
                    await self._publish_aborted_executions(closed)
                    final_state = (
                        ControlState.ABORTED.value
                        if aborted
                        else ControlState.FAILED.value
                        if worker_errors
                        else ControlState.FINISHED.value
                    )
                    await control_store.set_state(task_id, final_state)
                    await self._publish_status(task)
                    if root_to_publish is not None:
                        await self._publish_status(root_to_publish)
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
            async with self._lock(task_id), SessionLocal() as db:
                task = await db.scalar(
                    select(BatchTask)
                    .where(BatchTask.id == task_id)
                    .with_for_update()
                )
                if task is not None:
                    if run_token is not None and task.run_token not in {None, run_token}:
                        logger.warning(
                            "任务异常收口跳过：运行租约已易主 task=%s", task_id
                        )
                        return
                    state = await control_store.get_state(task_id)
                    abort_requested = (
                        state in {ControlState.ABORTING.value, ControlState.ABORTED.value}
                        or str(task.control_state) == ControlState.ABORTING.value
                    )
                    # 先取消 worker，再把残留的在途执行收口，避免 FAILED/ABORTED 任务下
                    # 还挂着永远 RUNNING 的执行记录。
                    closed = await self._close_running_executions(
                        db,
                        task_id,
                        "任务被终止"
                        if abort_requested
                        else f"任务异常终止: {type(exc).__name__}",
                    )
                    if abort_requested:
                        task.status = TaskStatus.ABORTED
                        task.control_state = ControlState.ABORTED.value
                        final_err_state = ControlState.ABORTED.value
                    else:
                        task.status = TaskStatus.FAILED
                        task.control_state = ControlState.FAILED.value
                        task.error_message = str(
                            redact_secrets(
                                f"{type(exc).__name__}: {exc}",
                                current_secret_values_var.get(),
                            )
                        )[:2000]
                        final_err_state = ControlState.FAILED.value
                    task.finished_at = now()
                    metrics = await compute_task_metrics(db, task)
                    apply_metrics_to_task(task, metrics)
                    await db.commit()
                    await emit_task_terminal_notification(task, metrics)
                    await self._publish_aborted_executions(closed)
                    await self._publish_status(task)
                    await control_store.set_state(task_id, final_err_state)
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
            self._cleanup_locks(task_id)
            rls_bypass_var.reset(bypass_token)
            current_domain_code_var.reset(domain_code_token)
            current_domain_id_var.reset(domain_token)
            current_project_stage_var.reset(stage_token)
            current_project_id_var.reset(pid_token)

    async def _load_task_project(
        self, task_id: int
    ) -> tuple[int | None, str | None, int | None, str | None]:
        """跨项目读取任务所属项目（执行器启动前一次性解析）。"""
        with project_context(None, None, True):
            async with SessionLocal() as db:
                project_id = await db.scalar(
                    select(BatchTask.project_id).where(BatchTask.id == task_id)
                )
                stage = None
                domain_id = None
                domain_code = None
                if project_id is not None:
                    row = (
                        await db.execute(
                            select(
                                Project.stage,
                                Project.domain_id,
                                AgentDomain.code,
                            )
                            .join(AgentDomain, AgentDomain.id == Project.domain_id)
                            .where(Project.id == project_id)
                        )
                    ).first()
                    if row is not None:
                        stage, domain_id, domain_code = row
        return project_id, stage, domain_id, domain_code

    async def _refresh_runtime_config(
        self,
        task_id: int,
        runtime: TaskRuntimeConfig,
        semaphore: DynamicSemaphore,
        limiter: QpsLimiter,
    ) -> None:
        """周期或事件唤醒从 batch_task 刷新运行态配置，并同步 DB 中的 ABORTING 意图。"""
        interval = max(0.5, float(settings.task_runtime_refresh_seconds))
        wake_event = asyncio.Event()
        self._runtime_wake_events[task_id] = wake_event
        try:
            while True:
                try:
                    wake_event.clear()
                    with contextlib.suppress(TimeoutError):
                        await asyncio.wait_for(wake_event.wait(), timeout=interval)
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
                                    BatchTask.control_state,
                                ).where(BatchTask.id == task_id)
                            )
                        ).one_or_none()
                    if row is None:
                        return
                    values = tuple(row)
                    if len(values) > 8:
                        db_control_state = str(values[-1] or "")
                        if db_control_state in {
                            ControlState.ABORTING.value,
                            ControlState.ABORTED.value,
                        }:
                            await control_store.set_state(task_id, db_control_state)
                        values = values[:8]
                    changed = runtime.update_from_values(values)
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
        finally:
            if self._runtime_wake_events.get(task_id) is wake_event:
                self._runtime_wake_events.pop(task_id, None)

    async def _step_down_local(self, task_id: int, token: str) -> None:
        """运行锁/租约丢失时的本地安全退让：只取消本机 worker，不污染共享控制面或 DB 状态。"""
        if self._run_tokens.get(task_id) != token:
            return
        self._stepping_down.add(task_id)
        worker = self._workers.get(task_id)
        if worker is not None and not worker.done():
            worker.cancel()

    async def _heartbeat(self, task_id: int, token: str) -> None:
        """持续续租任务运行锁与数据库租约；失锁时仅本机退让，绝不误杀新持有方。"""
        ttl = max(3.0, float(settings.task_run_lock_ttl_seconds))
        interval = max(1.0, ttl / 3.0)
        consecutive_errors = 0
        while True:
            await asyncio.sleep(interval)
            try:
                renewed = await control_store.renew_lock(
                    self._task_lock_name(task_id), token, ttl
                )
                lease_ok = await self._renew_run_lease(task_id, token)
            except (ControlStoreError, Exception) as exc:
                if isinstance(exc, asyncio.CancelledError):
                    raise
                consecutive_errors += 1
                logger.warning(
                    "任务运行锁/租约续租遇到瞬时异常（第 %d/3 次）task=%s: %s",
                    consecutive_errors,
                    task_id,
                    exc,
                )
                if consecutive_errors >= 3:
                    logger.error(
                        "任务运行锁/租约连续 3 次续租失败，本机安全退让以防脑裂 task=%s",
                        task_id,
                    )
                    await self._step_down_local(task_id, token)
                    return
                continue
            consecutive_errors = 0
            if not renewed or not lease_ok:
                logger.error(
                    "任务运行锁/租约已易主或失效，本机安全退让 task=%s",
                    task_id,
                )
                # 不能调用 self.abort()：锁已易主给其他健康实例，写共享 ABORTING 会误杀新持有方。
                await self._step_down_local(task_id, token)
                return

    # ------------------------------------------------------------------ #
    # 单用例重试
    # ------------------------------------------------------------------ #
    async def _run_case_retries(
        self, task_id: int, *, run_token: str | None = None
    ) -> None:
        """顺序消费单用例重试队列，支持跨实例追加、在途终止与按实际完成度收口任务状态。"""
        heartbeat: asyncio.Task[None] | None = None
        if run_token is not None:
            heartbeat = asyncio.create_task(self._heartbeat(task_id, run_token))
        cancelled = False
        shutting_down = False
        finalized = False
        need_next_round = False
        current_case_task: asyncio.Task[None] | None = None
        try:
            while True:
                async with self._lock(task_id):
                    if not await self._not_aborted(task_id):
                        self._retry_queues.pop(task_id, None)
                        need_next_round = await self._close_case_retries(
                            task_id,
                            cancelled=cancelled,
                            shutting_down=False,
                            run_token=run_token,
                            heartbeat=heartbeat,
                        )
                        finalized = True
                        break
                    queue = self._retry_queues.get(task_id)
                    if queue:
                        case_id = queue.popleft()
                    else:
                        # 本地队列空时再查一次持久化队列，兼容多实例跨节点追加的重试请求
                        next_db_case = await self._pop_next_queued_retry_case(task_id)
                        if next_db_case is None:
                            need_next_round = await self._close_case_retries(
                                task_id,
                                cancelled=cancelled,
                                shutting_down=False,
                                run_token=run_token,
                                heartbeat=heartbeat,
                            )
                            finalized = True
                            break
                        case_id = next_db_case
                        self._retry_cases.setdefault(task_id, set()).add(case_id)
                if not await self._claim_retry_request(task_id, case_id):
                    # 另一个 worker 已领取该请求：清理本地缓存并跳过，避免重复执行或残留集合。
                    async with self._lock(task_id):
                        cases = self._retry_cases.get(task_id)
                        if cases is not None:
                            cases.discard(case_id)
                    continue
                case_cancelled = False
                try:
                    # 单条用例重试放在独立任务里，终止指令可立即打断当前 LLM 执行。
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
                    case_cancelled = True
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
                    # 进程优雅停机或失锁退让导致的取消不得改写共享队列状态：
                    # 确保重启或新持有方可继续/重新消费。
                    stepping_down = task_id in self._stepping_down
                    if not (case_cancelled and (self._shutting_down or stepping_down)):
                        lease_ours = run_token is None or await self._owns_run_lease(
                            task_id, run_token
                        )
                        if lease_ours:
                            request_status = (
                                "DONE"
                                if (not case_cancelled and await self._not_aborted(task_id))
                                else "ABORTED"
                            )
                            await self._mark_retry_request(
                                task_id, case_id, request_status
                            )
        except asyncio.CancelledError:
            shutting_down = self._shutting_down or (task_id in self._stepping_down)
            # 失锁退让或停机时不向共享状态写 ABORTED
            cancelled = not shutting_down
            raise
        finally:
            try:
                if current_case_task is not None and not current_case_task.done():
                    current_case_task.cancel()
                    await asyncio.gather(current_case_task, return_exceptions=True)
                if not finalized:
                    async with self._lock(task_id):
                        need_next_round = await self._close_case_retries(
                            task_id,
                            cancelled=cancelled,
                            shutting_down=shutting_down or (task_id in self._stepping_down),
                            run_token=run_token,
                            heartbeat=heartbeat,
                        )
            finally:
                self._stepping_down.discard(task_id)
                if heartbeat is not None:
                    heartbeat.cancel()
                    await asyncio.gather(heartbeat, return_exceptions=True)
                self._cleanup_locks(task_id)
        if need_next_round:
            try:
                await self._start_next_round(task_id)
            except Exception:
                logger.exception("单用例重试完成后推进下一轮失败 task=%s", task_id)

    async def _close_case_retries(
        self,
        task_id: int,
        *,
        cancelled: bool,
        shutting_down: bool,
        run_token: str | None,
        heartbeat: asyncio.Task[None] | None = None,
    ) -> bool:
        """收口单用例重试并清理队列状态；调用方需持有任务内锁。返回是否需推进下一轮。"""
        # 检查租约是否仍归本实例所有：失锁退让时不篡改共享 DB 状态与在途记录。
        lease_still_ours = True
        if run_token is not None:
            async with SessionLocal() as db:
                owner = await db.scalar(
                    select(BatchTask.run_token).where(BatchTask.id == task_id)
                )
                if owner not in {None, run_token}:
                    lease_still_ours = False

        if lease_still_ours and (
            (cancelled and not shutting_down) or not await self._not_aborted(task_id)
        ):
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
        self._retry_queues.pop(task_id, None)
        self._retry_cases.pop(task_id, None)
        need_next_round = False
        try:
            if lease_still_ours:
                need_next_round = await self._finish_case_retry(
                    task_id,
                    cancelled=cancelled,
                    shutting_down=shutting_down,
                )
            else:
                self._retry_origin.pop(task_id, None)
                logger.warning("单用例重试租约已易主，本机跳过终态写入 task=%s", task_id)
        finally:
            if run_token is not None:
                await self._release_run_lease(task_id, run_token)
                await control_store.release_lock(
                    self._task_lock_name(task_id), run_token
                )
                if self._run_tokens.get(task_id) == run_token:
                    self._run_tokens.pop(task_id, None)
            self._retry_mode.discard(task_id)
            if self._workers.get(task_id) is asyncio.current_task():
                self._workers.pop(task_id, None)
        return need_next_round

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

    async def _finish_case_retry(
        self,
        task_id: int,
        *,
        cancelled: bool,
        shutting_down: bool = False,
    ) -> bool:
        """单用例重试结束后收口任务状态并重算指标；返回是否从非完成态转为 COMPLETED。"""
        origin = self._retry_origin.pop(task_id, None)
        previous_status = origin[0] if origin is not None else None
        transitioned_to_completed = False
        async with SessionLocal() as db:
            task = await db.scalar(
                select(BatchTask)
                .where(BatchTask.id == task_id)
                .with_for_update()
            )
            if task is None:
                return False
            state = await control_store.get_state(task_id)
            aborted = cancelled or state in {
                ControlState.ABORTING.value,
                ControlState.ABORTED.value,
            }
            closed: list[int] = []
            if aborted or shutting_down:
                closed = await self._close_running_executions(
                    db,
                    task_id,
                    "服务关闭导致重试中断" if shutting_down else "任务被终止",
                )
            latest = {r.case_id: r for r in await latest_executions(db, task.id)}
            unfinished = sum(
                1
                for raw in (task.case_ids or [])
                if int(raw) not in latest
                or latest[int(raw)].status in UNFINISHED_STATUSES
            )
            metrics = await compute_task_metrics(db, task)
            apply_metrics_to_task(task, metrics)
            if shutting_down and not aborted:
                # 进程正常关闭时恢复原终态，不把已完成的批次误写为 ABORTED
                if origin is not None:
                    task.status, task.control_state, task.error_message = origin
                    final_state = origin[1]
                elif unfinished == 0:
                    task.status = TaskStatus.COMPLETED
                    task.control_state = ControlState.FINISHED.value
                    final_state = ControlState.FINISHED.value
                else:
                    task.status = TaskStatus.ABORTED
                    task.control_state = ControlState.ABORTED.value
                    final_state = ControlState.ABORTED.value
            elif aborted:
                task.status = TaskStatus.ABORTED
                task.control_state = ControlState.ABORTED.value
                final_state = ControlState.ABORTED.value
            elif unfinished > 0:
                # 只重跑了一条用例，整批仍有未完成用例：不能把任务误报为 COMPLETED。
                if origin is not None and origin[0] != TaskStatus.COMPLETED.value:
                    task.status, task.control_state, task.error_message = origin
                    final_state = origin[1]
                else:
                    target_status, target_control = resolve_case_retry_outcome(
                        aborted=False,
                        unfinished_cases=unfinished,
                        previous_status=previous_status,
                    )
                    task.status = target_status
                    task.control_state = target_control
                    task.error_message = "单用例重试后仍有未完成用例，请继续执行"
                    final_state = target_control
            else:
                target_status, target_control = resolve_case_retry_outcome(
                    aborted=False,
                    unfinished_cases=0,
                    previous_status=previous_status,
                )
                task.status = target_status
                task.control_state = target_control
                task.error_message = None
                final_state = target_control
                if (
                    str(target_status) == TaskStatus.COMPLETED.value
                    and previous_status != TaskStatus.COMPLETED.value
                ):
                    transitioned_to_completed = True
            task.finished_at = now()
            await db.commit()
            await self._publish_aborted_executions(closed)
            await control_store.set_state(task_id, final_state)
            await self._publish_status(task)
        logger.info(
            "单用例重试结束 task=%s status=%s aborted=%s shutting_down=%s unfinished=%s",
            task_id,
            task.status,
            aborted,
            shutting_down,
            unfinished > 0,
        )
        return transitioned_to_completed

    # ------------------------------------------------------------------ #
    # 连续轮次链与自愈
    # ------------------------------------------------------------------ #
    ROUND_CHAIN_ATTEMPTS = 3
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
            # 生产模式必须交给 Worker 池：直接 self.start 会在 API 进程内联跑完整轮，
            # 产生的执行记录无租约，进程重启后永久卡死在 RUNNING。
            await self._start_or_enqueue(run_id)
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
                    return
                # D1-02：生产模式（INLINE_WORKER_ENABLED=false）必须交给 Worker 池，与
                # continue_failed_round / resume_round_chains 的 PENDING 分支同口径；直接
                # self.start 会在 cron 进程内联跑完整轮，绕过租约 / 槽位 / 硬超时。
                if self.is_running(run_id) or await self._start_or_enqueue(run_id):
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
        """幂等派生下一轮：已存在则直接复用；无需派生或计划配置行返回 None。"""
        # 延迟导入避免与 schedule 模块（其顶部导入 scheduler）形成循环依赖
        from agent_eval.services.engine.schedule import clone_next_round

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
            # 计划配置行本身不是执行轮次，绝不能直接派生下一轮（防止幽灵轮次链）
            if not task_is_run(task):
                return None
            if not force:
                # 硬守卫：自动派生仅允许「不存在未完成执行」的 COMPLETED 轮次。
                # 仅重试了部分用例的 ABORTED 任务（其余用例最新执行仍为
                # QUEUED/RUNNING/ABORTED）不得被误拉起下一轮；force=True（用户
                # 显式跳过 FAILED 轮）不受此限制。
                unfinished = sum(
                    1
                    for record in await latest_executions(db, task.id)
                    if str(record.status) in UNFINISHED_STATUSES
                )
                if unfinished > 0:
                    logger.warning(
                        "仍有 %d 条用例未完成，禁止自动派生下一轮 task=%s",
                        unfinished,
                        task_id,
                    )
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
            periodic = root is not None and root.schedule_type in PERIODIC_SCHEDULE_TYPES
            # D1：计划停止后不再派生任何后续轮次（含当天周期批次）。
            if root is not None and not root.schedule_active:
                logger.info("计划已停止，不再派生下一轮 task=%s plan=%s", task_id, plan_id)
                return None
            if current_index >= total:
                if not periodic and root is not None and root.schedule_active:
                    root.schedule_active = False
                    await db.commit()
                    await self._publish_status(root)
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
            if await self._start_or_enqueue(run_id):
                started.append(run_id)
                logger.info("恢复扫描：已启动待执行的轮次 task=%s", run_id)

        child_table = aliased(BatchTask)
        root_table = aliased(BatchTask)
        child_exists = exists().where(child_table.round_prev_id == BatchTask.id)
        grace_deadline = datetime.now() - timedelta(seconds=self.ROUND_CHAIN_GRACE_SECONDS)
        async with SessionLocal() as db:
            # 仅查仍可能继续的活跃轮次链（D1：根任务必须仍处于激活态）：
            active_chain_filter = or_(
                (BatchTask.schedule_source_id.is_(None))
                & (BatchTask.schedule_active.is_(True)),
                (BatchTask.schedule_source_id.is_not(None))
                & (root_table.schedule_active.is_(True)),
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
        """轮次链是否仍可继续：计划停止后不再派生任何后续轮次（D1）。"""
        if not task_is_run(task):
            return False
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
            fresh.control_state = ControlState.ABORTED.value
            fresh.finished_at = now()
            fresh.error_message = "计划已停止或带终止意图，待执行批次自动收口"
            await db.commit()
            await self._publish_status(fresh)
        await control_store.set_state(task_id, ControlState.ABORTED.value)

    @staticmethod
    async def _plan_batch_active(run: BatchTask) -> bool:
        """派生批次所属计划是否仍允许该批次执行。

        - 周期计划 / 多轮计划：以 ``root.schedule_active`` 为准（D1 停止计划级联终止）；
        - 1 轮 ``SCHEDULED`` 计划：正常到点派发时会立刻将计划行置 ``COMPLETED`` 且
          ``schedule_active = False``（不再有下一次触发），只要计划行不是被人工
          ``ABORTED``，其派生出的单次批次仍允许启动，避免被孤儿恢复误杀。
        """
        plan_id = run.schedule_source_id
        if plan_id is None:
            return False
        async with SessionLocal() as db:
            root = await db.get(BatchTask, plan_id)
        if root is None:
            return False
        if bool(root.schedule_active):
            return True
        return (
            str(root.schedule_type) == TaskScheduleType.SCHEDULED.value
            and max(1, int(root.repeat_rounds or 1)) <= 1
            and str(root.status) == TaskStatus.COMPLETED.value
            and str(root.control_state) != ControlState.ABORTED.value
        )

    async def resume_start_requested_runs(self, *, limit: int = 20) -> list[int]:
        """后台自愈：拉起“已请求启动但进程崩溃/启动失败”的 PENDING 批次。

        仅处理 ``start_requested_at`` 非空且已过宽限期的任务；用户创建时选择暂不启动
        （auto_start=false）的记录没有该标记，不会被误拉起。
        """
        grace_deadline = datetime.now() - timedelta(seconds=60)
        async with SessionLocal() as db:
            rows = (
                await db.execute(
                    select(BatchTask.id)
                    .where(
                        BatchTask.status == TaskStatus.PENDING.value,
                        BatchTask.task_role == "RUN",
                        BatchTask.schedule_source_id.is_(None),
                        BatchTask.round_prev_id.is_(None),
                        BatchTask.start_requested_at.is_not(None),
                        BatchTask.started_at.is_(None),
                        BatchTask.start_requested_at < grace_deadline,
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
            async with SessionLocal() as db:
                db_ctrl = await db.scalar(
                    select(BatchTask.control_state).where(BatchTask.id == task_id)
                )
            if state in {"ABORTING", "ABORTED"} or str(db_ctrl or "") in {
                "ABORTING",
                "ABORTED",
            }:
                await self._abort_pending_run(task_id)
                continue
            if await self._start_or_enqueue(task_id):
                started.append(task_id)
                logger.warning("恢复扫描：已启动请求后未启动的批次 task=%s", task_id)
        return started

    async def resume_case_retries(self, *, limit: int = 20) -> list[int]:
        """恢复消费持久化的单用例重试请求（同时支持启动恢复与多实例崩溃接管）。

        始终先持有任务的 Redis 分布式锁 + DB 运行租约后，才重置崩溃遗留的 RUNNING
        请求并收口残留执行记录，从而在不打断健康实例的前提下消除多实例接管死锁。

        角色守卫：Worker 队列模式（``inline_worker_enabled=False``）下重试请求由
        Worker 的 ``promote_retry_requests`` 领取并以用例级租约驱动；此时任务级
        Redis 锁 / DB ``run_token`` 无人持有，若继续走下方「拿锁 → 重置 RUNNING →
        收口在途执行 → 进程内重跑」会打断在途 Worker 并造成重复执行。僵死请求改由
        队列侧 ``reconcile_stale_retry_requests`` 基于用例租约收口。
        """
        if not settings.inline_worker_enabled:
            return []
        async with SessionLocal() as db:
            # 扫描 QUEUED 与 RUNNING：健康实例已持锁/租约，
            # 崩溃实例锁过期后可由任意存活实例自动接管，不再永久卡死。
            task_ids = (
                await db.execute(
                    select(CaseRetryRequest.task_id)
                    .where(CaseRetryRequest.status.in_(["QUEUED", "RUNNING"]))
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
                if not await self._acquire_run_lease(task_id, token):
                    await control_store.release_lock(
                        self._task_lock_name(task_id), token
                    )
                    continue
                started_worker = False
                try:
                    async with SessionLocal() as db:
                        task = await db.scalar(
                            select(BatchTask)
                            .where(BatchTask.id == task_id)
                            .with_for_update()
                        )
                        if task is None or not task_is_run(task):
                            continue
                        store_state = await control_store.get_state(task_id)
                        db_ctrl = str(task.control_state or "")
                        # 仅在明确 ABORTING，或任务本就处于 RUNNING 且控制面带终止意图时才收口，
                        # 绝不误杀在已终止（ABORTED）任务上合法追加的单用例重试。
                        abort_intended = (
                            store_state == ControlState.ABORTING.value
                            or db_ctrl == ControlState.ABORTING.value
                            or (
                                str(task.status) == TaskStatus.RUNNING.value
                                and (
                                    store_state == ControlState.ABORTED.value
                                    or db_ctrl == ControlState.ABORTED.value
                                )
                            )
                        )
                        if abort_intended:
                            await db.execute(
                                update(CaseRetryRequest)
                                .where(
                                    CaseRetryRequest.task_id == task_id,
                                    CaseRetryRequest.status.in_(["QUEUED", "RUNNING"]),
                                )
                                .values(status="ABORTED", finished_at=now())
                            )
                            closed = await self._close_running_executions(
                                db, task_id, "服务重启导致执行中断"
                            )
                            if str(task.status) == TaskStatus.RUNNING.value:
                                task.status = TaskStatus.ABORTED
                                task.control_state = ControlState.ABORTED.value
                                task.finished_at = task.finished_at or now()
                                metrics = await compute_task_metrics(db, task)
                                apply_metrics_to_task(task, metrics)
                            await db.commit()
                            await self._publish_aborted_executions(closed)
                            await control_store.set_state(
                                task_id, ControlState.ABORTED.value
                            )
                            await self._publish_status(task)
                            continue

                        # 已拿到分布式锁与 DB 租约，安全重置崩溃遗留的 RUNNING 重试请求。
                        await db.execute(
                            update(CaseRetryRequest)
                            .where(
                                CaseRetryRequest.task_id == task_id,
                                CaseRetryRequest.status == "RUNNING",
                            )
                            .values(status="QUEUED", started_at=None)
                        )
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
                        if not rows:
                            await db.commit()
                            continue

                        if not await control_store.transition(
                            task_id,
                            ControlState.RUNNING.value,
                            expected={None, "RUNNING", "FINISHED", "FAILED", "ABORTED"},
                        ):
                            await db.execute(
                                update(CaseRetryRequest)
                                .where(
                                    CaseRetryRequest.task_id == task_id,
                                    CaseRetryRequest.status.in_(["QUEUED", "RUNNING"]),
                                )
                                .values(status="ABORTED", finished_at=now())
                            )
                            await db.commit()
                            continue

                        # 收口上次崩溃遗留的 RUNNING 执行记录，避免与新重试并存。
                        closed = await self._close_running_executions(
                            db, task_id, "服务重启导致执行中断"
                        )
                        task.status = TaskStatus.RUNNING
                        task.control_state = ControlState.RUNNING.value
                        task.started_at = task.started_at or now()
                        task.finished_at = None
                        await db.commit()
                        await self._publish_aborted_executions(closed)

                    case_ids = [int(item) for item in rows]
                    self._run_tokens[task_id] = token
                    self._retry_mode.add(task_id)
                    self._retry_cases[task_id] = set(case_ids)
                    self._retry_queues[task_id] = deque(case_ids)
                    self._workers[task_id] = asyncio.create_task(
                        self._run_case_retries(task_id, run_token=token)
                    )
                    started_worker = True
                    started.append(task_id)
                finally:
                    if not started_worker:
                        await self._release_run_lease(task_id, token)
                        await control_store.release_lock(
                            self._task_lock_name(task_id), token
                        )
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
            if state in {ControlState.ABORTING.value, ControlState.ABORTED.value}:
                await self._abort_pending_run(run_id)
                logger.info("恢复扫描：批次带终止意图，收口派发未启动的批次 task=%s", run_id)
                continue
            if not await self._plan_batch_active(run):
                await self._abort_pending_run(run_id)
                logger.info("恢复扫描：计划已停止，收口派发未启动的批次 task=%s", run_id)
                continue
            if await self._start_or_enqueue(run_id):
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
            if await self._start_or_enqueue(task_id):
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
        case_code = case_name = owner = None
        case_row = (
            await db.execute(
                select(TestCase.code, TestCase.name, TestCase.owner).where(
                    TestCase.id == record.case_id
                )
            )
        ).one_or_none()
        if case_row is not None:
            case_code, case_name, owner = case_row
        return CaseExecutionItem(
            id=record.id,
            task_id=record.task_id,
            case_id=record.case_id,
            case_code=case_code,
            case_name=case_name,
            owner=owner,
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

    @staticmethod
    async def _record_missing_case_error(
        *,
        task_id: int,
        case_id: int,
        environment_id: int | None,
        source: ExecutionSource,
        attempt_no: int,
    ) -> int:
        """用例已删除时写入终态 ERROR 记录，确保 finished + unfinished == total。"""
        async with SessionLocal() as db:
            current = now()
            record = ExecutionRecord(
                trace_uid=str(uuid.uuid7()),
                task_id=task_id,
                case_id=case_id,
                case_version=0,
                environment_id=environment_id,
                source=source,
                status=ExecutionStatus.ERROR,
                pass_flag=False,
                termination_status=TerminationStatus.ERROR.value,
                attempt_no=attempt_no,
                # P2-19：缺失用例终态同样固化当前阶段，避免按 stage 过滤的任务详情消失。
                project_stage=current_project_stage_var.get(),
                error_kind="BUSINESS",
                error_message="用例不存在或已删除，无法执行",
                started_at=current,
                finished_at=current,
            )
            db.add(record)
            await db.flush()
            project_id = (
                int(record.project_id)
                if record.project_id is not None
                else current_project_id_var.get()
            )
            await db.commit()
            if project_id is not None and str(source or "") != ExecutionSource.SANDBOX.value:
                # C-04：缺失用例终态 ERROR 提交后同步刷新 case_execution_stat 读模型。
                try:
                    from agent_eval.services.case_workbench.exec_stats import (
                        refresh_case_execution_stat,
                    )

                    await refresh_case_execution_stat(
                        db,
                        project_id=project_id,
                        case_id=case_id,
                        environment_id=environment_id,
                    )
                except Exception:
                    logger.warning(
                        "缺失用例终态 ERROR 后刷新用例执行态失败 case=%s",
                        case_id,
                        exc_info=True,
                    )
            return int(record.id)

    async def _publish_case_started(self, task_id: int, execution_id: int) -> None:
        """用例刚开始执行：让批量任务详情页立即插入一条 RUNNING 记录。

        串行化在 _progress_lock 下并在终态跳过，避免与 _publish_progress 竞态导致进度倒退。
        """
        async with self._progress_lock(task_id), SessionLocal() as db:
            task = await db.get(BatchTask, task_id)
            if task is None or str(task.status) in TASK_TERMINAL_STATUSES:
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
                project_id=task.project_id,
                timestamp=datetime.now(),
            )
            await event_bus.publish(task.id, event.model_dump(mode="json"), project_id=task.project_id)

    async def _publish_progress(
        self, task_id: int, execution_id: int, case_id: int, case_version: int
    ) -> None:
        # 按任务串行化进度回写与推送，避免高并发下进度回退或终态后推送陈旧 RUNNING。
        async with self._progress_lock(task_id), SessionLocal() as db:
            # 队列模式下多个 Worker 进程可能同时收口同一任务的用例：进程内锁不够，
            # 再用任务行锁把「重算指标 → 回写 → 推送」串起来，保证进度单调不回退。
            task = await db.scalar(
                select(BatchTask).where(BatchTask.id == task_id).with_for_update()
            )
            if task is None:
                return
            # 任务若已进入终态，跳过进度事件以免覆盖终态快照
            if str(task.status) in TASK_TERMINAL_STATUSES:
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
                retrying_cases=await self.retrying_case_ids_db(task.id),
                execution=item,
                schedule_source_id=task.schedule_source_id,
                round_index=task.round_index,
                repeat_rounds=task.repeat_rounds,
                project_id=task.project_id,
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
            await event_bus.publish(task_id, event.model_dump(mode="json"), project_id=task.project_id)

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
                project_id=fresh.project_id,
                timestamp=datetime.now(),
            )
            await event_bus.publish(fresh.id, event.model_dump(mode="json"), project_id=fresh.project_id)

    async def _publish_status_by_id(self, task_id: int) -> None:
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
                    select(
                        ExecutionRecord.id,
                        ExecutionRecord.task_id,
                        ExecutionRecord.case_id,
                        ExecutionRecord.project_id,
                        ExecutionRecord.environment_id,
                    )
                    .join(
                        BatchTask,
                        ExecutionRecord.task_id == BatchTask.id,
                    )
                    .where(
                        ExecutionRecord.status.in_(["RUNNING", "PENDING", "QUEUED"]),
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
            task_bound_ids = [int(row.id) for row in rows]
            ids = list(task_bound_ids)
            task_ids = {int(row.task_id) for row in rows if row.task_id is not None}
            affected: set[tuple[int, int, int | None]] = {
                (
                    int(row.project_id),
                    int(row.case_id),
                    int(row.environment_id) if row.environment_id is not None else None,
                )
                for row in rows
                if row.project_id is not None and row.case_id is not None
            }
            # M-01：全仓统一加锁顺序 BatchTask（按 id 升序）→ ExecutionRecord，
            # 避免本路径的 Exec→Task 与 finalize_task 的 Task→Exec 构成 AB-BA 死锁。
            if task_ids:
                await db.execute(
                    select(BatchTask.id)
                    .where(BatchTask.id.in_(task_ids))
                    .order_by(BatchTask.id.asc())
                    .with_for_update()
                )
            # P2-06：单用例调试产生的孤儿记录（task_id 为空、无租约、无人收口）
            # 超过 1 小时仍 RUNNING/PENDING/QUEUED 的，收口为 ERROR(HARD_TIMEOUT)。
            orphan_rows = (
                await db.execute(
                    select(
                        ExecutionRecord.id,
                        ExecutionRecord.case_id,
                        ExecutionRecord.project_id,
                        ExecutionRecord.environment_id,
                    )
                    .where(
                        ExecutionRecord.task_id.is_(None),
                        ExecutionRecord.status.in_(["RUNNING", "PENDING", "QUEUED"]),
                        ExecutionRecord.started_at < now() - timedelta(hours=1),
                    )
                    .order_by(ExecutionRecord.id)
                    .limit(limit)
                )
            ).all()
            orphan_ids = [int(row.id) for row in orphan_rows]
            affected.update(
                {
                    (
                        int(row.project_id),
                        int(row.case_id),
                        int(row.environment_id)
                        if row.environment_id is not None
                        else None,
                    )
                    for row in orphan_rows
                    if row.project_id is not None and row.case_id is not None
                }
            )
            if orphan_ids:
                await db.execute(
                    update(ExecutionRecord)
                    .where(ExecutionRecord.id.in_(orphan_ids))
                    .values(
                        status=ExecutionStatus.ERROR,
                        error_kind="HARD_TIMEOUT",
                        pass_flag=False,
                        termination_status=TerminationStatus.ERROR.value,
                        error_message="调试执行超过 1 小时未收口，已自动关闭",
                        finished_at=now(),
                    )
                )
            ids = [*ids, *orphan_ids]
            if task_bound_ids:
                await db.execute(
                    update(ExecutionRecord)
                    .where(ExecutionRecord.id.in_(task_bound_ids))
                    .values(
                        status=ExecutionStatus.ABORTED,
                        # AUDIT-022 / D2-02：任务结束导致的自动收口不是被测 Agent 失败，
                        # pass_flag 置 NULL，与 _mark_aborted / 调试终止口径一致，天然排除出通过率分母。
                        pass_flag=None,
                        error_message="任务已结束，执行记录自动收口",
                        finished_at=now(),
                    )
                )
                # 同步重算受影响任务的汇总指标，避免 BatchTask.summary 残留陈旧统计。
                for task_id in sorted(task_ids):
                    # 行锁已在更新执行行之前按 id 升序统一获取，这里只读即可。
                    task_obj = await db.scalar(
                        select(BatchTask).where(BatchTask.id == task_id)
                    )
                    if task_obj is not None:
                        metrics = await compute_task_metrics(db, task_obj)
                        apply_metrics_to_task(task_obj, metrics)
            if ids:
                await db.commit()
                # ARCH-010：收口后重算执行态读模型；按项目 100 用例/批提交，
                # 失败先回滚再告警，避免 aborted 事务影响后续 case。
                from agent_eval.services.case_workbench.exec_stats import (
                    refresh_case_execution_stat_batch,
                )

                grouped: dict[int, dict[int, set[int]]] = {}
                for project_id, case_id, environment_id in affected:
                    envs = grouped.setdefault(int(project_id), {}).setdefault(
                        int(case_id), set()
                    )
                    if environment_id is not None:
                        envs.add(int(environment_id))
                for project_id, case_map in grouped.items():
                    ordered = sorted(case_map.items(), key=lambda item: item[0])
                    for start in range(0, len(ordered), 100):
                        chunk = ordered[start : start + 100]
                        try:
                            await refresh_case_execution_stat_batch(
                                db,
                                project_id=project_id,
                                targets=[
                                    (case_id, sorted(envs))
                                    for case_id, envs in chunk
                                ],
                                commit=True,
                            )
                        except Exception:
                            await db.rollback()
                            logger.warning(
                                "ARCH-010 孤儿执行收口后刷新读模型失败 project=%s cases=%s",
                                project_id,
                                [case_id for case_id, _ in chunk],
                                exc_info=True,
                            )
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
        message = str(
            redact_secrets(message, current_secret_values_var.get())
        )
        rows = await db.execute(
            update(ExecutionRecord)
            .where(
                ExecutionRecord.task_id == task_id,
                ExecutionRecord.status.in_(
                    [
                        ExecutionStatus.QUEUED.value,
                        ExecutionStatus.RUNNING.value,
                        ExecutionStatus.PENDING.value,
                    ]
                ),
            )
            .values(
                status=ExecutionStatus.ABORTED.value,
                # AUDIT-022：人工终止不是被测 Agent 失败，pass_flag 置 NULL 以便
                # 通过率统计（按 pass_flag 非空计数）天然排除被终止用例。
                pass_flag=None,
                error_message=message,
                finished_at=now(),
            )
            .returning(ExecutionRecord.id)
        )
        await db.execute(
            update(CaseRetryRequest)
            .where(
                CaseRetryRequest.task_id == task_id,
                CaseRetryRequest.status.in_(["QUEUED", "RUNNING"]),
            )
            .values(
                status="ABORTED",
                error_message=message,
                finished_at=now(),
            )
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
