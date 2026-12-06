"""定时计划：下次触发时间、派发到期计划、后台轮询。

约定（与产品口径一致）：

- ``SCHEDULED``：一次性计划，单轮到点后**当前任务**直接开跑，多轮克隆第 1 轮开跑；
- ``DAILY`` / ``WEEKLY``：周期计划，每次触发**克隆出一个新的批量任务**再启动，
  计划行本身只保留配置与下次触发时间，历史任务/指标/失败重跑互不干扰；
- 所有时间都是服务器本地时间；
- 服务停机错过的触发只补跑一次，不会回放每一次历史时刻（下次时间严格大于当前时间）。
"""

from __future__ import annotations

import asyncio
import re
import secrets
import uuid
from datetime import datetime

from sqlalchemy import select

from agent_eval.core.config import settings
from agent_eval.core.context import project_context
from agent_eval.core.control_store import control_store
from agent_eval.core.logging import get_logger
from agent_eval.core.schedule_time import compute_next_run
from agent_eval.db.base import now
from agent_eval.db.session import SessionLocal
from agent_eval.models.enums import ControlState, TaskScheduleType, TaskStatus
from agent_eval.models.task import BatchTask
from agent_eval.models.workspace import AgentDomain, Project
from agent_eval.services.engine.scheduler import scheduler

logger = get_logger(__name__)

PERIODIC_TYPES = {TaskScheduleType.DAILY.value, TaskScheduleType.WEEKLY.value}
PLAN_TYPES = {TaskScheduleType.SCHEDULED.value, *PERIODIC_TYPES}
# 计划行本身的状态：等待下一次触发
IN_FLIGHT_STATUSES = {
    TaskStatus.PENDING.value,
    TaskStatus.RUNNING.value,
    TaskStatus.SCHEDULED.value,
}
# 同一计划派发互斥窗口：覆盖「读计划 → 克隆入库 → 推进 next_run_at」事务过程。
PLAN_TRIGGER_LOCK_SECONDS = 60.0


def generate_task_code() -> str:
    """任务编码：秒级时间戳 + 8 位安全随机十六进制，降低高并发创建时的唯一键碰撞概率（P3-05）。"""
    return f"BATCH{datetime.now():%Y%m%d%H%M%S}{secrets.token_hex(4).upper()}"


_ROUND_SUFFIX_RE = re.compile(r" · 第 \d+/\d+ 轮$")


def round_task_name(name: str, round_index: int, total: int) -> str:
    """给轮次任务名追加统一的「第 k/N 轮」标识。"""
    base = _ROUND_SUFFIX_RE.sub("", (name or "").strip()) or (name or "").strip()
    if total > 1:
        return f"{base} · 第 {round_index}/{total} 轮"
    return base


def initial_next_run(
    *,
    schedule_type: str,
    scheduled_at: datetime | None = None,
    schedule_time: str | None = None,
    schedule_weekdays: list[int] | None = None,
    schedule_timezone: str | None = None,
    base: datetime | None = None,
) -> datetime | None:
    """创建计划时的首次触发时间；立即执行返回 ``None``。"""
    if schedule_type == TaskScheduleType.SCHEDULED.value:
        return scheduled_at
    if schedule_type in PERIODIC_TYPES:
        return compute_next_run(
            schedule_type=schedule_type,
            schedule_time=schedule_time or "00:00",
            weekdays=schedule_weekdays,
            base=base,
            timezone=schedule_timezone,
        )
    return None


def clone_for_run(plan: BatchTask, *, current: datetime | None = None) -> BatchTask:
    """把周期/多轮计划克隆成一次独立执行的任务。"""
    moment = current or now()
    total = max(1, int(plan.repeat_rounds or 1))
    name = round_task_name(f"{plan.name} · {moment:%m-%d %H:%M}", 1, total)
    return BatchTask(
        project_id=plan.project_id,
        code=generate_task_code(),
        name=name,
        description=plan.description,
        status=TaskStatus.PENDING,
        task_role="RUN",
        control_state=ControlState.RUNNING.value,
        start_requested_at=now(),
        environment_id=plan.environment_id,
        case_ids=list(plan.case_ids or []),
        total_cases=plan.total_cases,
        concurrency=plan.concurrency,
        qps_limit=plan.qps_limit,
        retry_on_env_error=plan.retry_on_env_error,
        max_env_retries=plan.max_env_retries,
        retry_on_error=plan.retry_on_error,
        max_error_retries=plan.max_error_retries,
        retry_backoff_seconds=plan.retry_backoff_seconds,
        enable_self_check=plan.enable_self_check,
        schedule_type=TaskScheduleType.IMMEDIATE.value,
        schedule_active=False,
        schedule_source_id=plan.id,
        repeat_rounds=total,
        round_index=1,
        created_by=plan.created_by,
    )


def clone_next_round(previous: BatchTask, *, plan_id: int, round_index: int) -> BatchTask:
    """把已完成的轮次克隆为下一轮，紧随其后串行执行。"""
    total = max(1, int(previous.repeat_rounds or 1))
    return BatchTask(
        project_id=previous.project_id,
        code=generate_task_code(),
        name=round_task_name(previous.name, round_index, total),
        description=previous.description,
        status=TaskStatus.PENDING,
        task_role="RUN",
        control_state=ControlState.RUNNING.value,
        start_requested_at=now(),
        environment_id=previous.environment_id,
        case_ids=list(previous.case_ids or []),
        total_cases=previous.total_cases,
        concurrency=previous.concurrency,
        qps_limit=previous.qps_limit,
        retry_on_env_error=previous.retry_on_env_error,
        max_env_retries=previous.max_env_retries,
        retry_on_error=previous.retry_on_error,
        max_error_retries=previous.max_error_retries,
        retry_backoff_seconds=previous.retry_backoff_seconds,
        enable_self_check=previous.enable_self_check,
        schedule_type=TaskScheduleType.IMMEDIATE.value,
        schedule_active=False,
        schedule_source_id=plan_id,
        repeat_rounds=total,
        round_index=round_index,
        round_prev_id=previous.id,
        created_by=previous.created_by,
    )


async def _latest_run_state(
    db, plan_id: int
) -> tuple[str, int, int] | None:
    """返回最近一次派生批次的（状态、轮次、总轮数）。

    周期计划不能只看最近一条 status：上一轮 COMPLETED、下一轮尚未创建时，
    最近一条仍是 COMPLETED，但整条当天批次还没跑完，此时不能触发下一次。
    """
    row = (
        await db.execute(
            select(
                BatchTask.status,
                BatchTask.round_index,
                BatchTask.repeat_rounds,
            )
            .where(BatchTask.schedule_source_id == plan_id)
            .order_by(BatchTask.id.desc())
            .limit(1)
        )
    ).one_or_none()
    if row is None:
        return None
    return (
        str(row.status),
        max(1, int(row.round_index or 1)),
        max(1, int(row.repeat_rounds or 1)),
    )


def _plan_trigger_lock_name(plan: BatchTask) -> str:
    """同一计划、同一触发时刻共用一把锁：多实例同时扫到到期计划时只有一个派发。"""
    moment = (
        plan.next_run_at.strftime("%Y%m%d%H%M%S") if plan.next_run_at else "immediate"
    )
    return f"{settings.redis_key_prefix}plan:{plan.id}:trigger:{moment}"


def plan_dispatch_lock_name(plan_id: int) -> str:
    """计划级派发互斥锁（覆盖定时触发与手动 run-now 的并发竞态）。"""
    return f"{settings.redis_key_prefix}plan:{plan_id}:dispatch"


async def run_due_tasks(reference: datetime | None = None) -> list[int]:
    """派发所有到期的定时计划，返回本次启动的任务 id。

    每个计划在独立短事务内先抢分布式锁再 ``SELECT ... FOR UPDATE`` 重检
    ``schedule_active`` 与 ``next_run_at <= current``，彻底消除陈旧 ORM 导致
    的多实例重复派发、复活已停计划及单计划异常拖垮全轮询的问题。
    """
    current = reference or now()
    started: list[int] = []
    async with SessionLocal() as db:
        due_rows = (
            await db.execute(
                select(BatchTask.id, BatchTask.next_run_at)
                .join(Project, Project.id == BatchTask.project_id)
                .join(AgentDomain, AgentDomain.id == Project.domain_id)
                .where(
                    BatchTask.schedule_type.in_(PLAN_TYPES),
                    BatchTask.schedule_active.is_(True),
                    BatchTask.next_run_at.is_not(None),
                    BatchTask.next_run_at <= current,
                    Project.is_active.is_(True),
                    AgentDomain.is_active.is_(True),
                )
                .order_by(BatchTask.next_run_at, BatchTask.id)
            )
        ).all()

    for plan_id, expected_next_run in due_rows:
        # 兼容既有的触发时刻锁键名（单测依赖 _plan_trigger_lock_name）
        moment_stub = BatchTask(id=int(plan_id), next_run_at=expected_next_run)
        trigger_lock = _plan_trigger_lock_name(moment_stub)
        dispatch_lock = plan_dispatch_lock_name(int(plan_id))
        lock_token = uuid.uuid4().hex
        if not await control_store.acquire_lock(
            trigger_lock, lock_token, PLAN_TRIGGER_LOCK_SECONDS
        ):
            logger.info(
                "计划触发锁被其他实例持有，跳过本次派发 plan=%s moment=%s",
                plan_id,
                expected_next_run,
            )
            continue
        if not await control_store.acquire_lock(
            dispatch_lock, lock_token, PLAN_TRIGGER_LOCK_SECONDS
        ):
            await control_store.release_lock(trigger_lock, lock_token)
            logger.info("计划派发锁被占用，跳过本次派发 plan=%s", plan_id)
            continue
        try:
            async with SessionLocal() as plan_db:
                await _dispatch_plan(
                    plan_db,
                    moment_stub,
                    current,
                    started,
                    moment=expected_next_run,
                )
        except Exception:
            logger.exception("派发到期计划失败 plan=%s", plan_id)
        finally:
            await control_store.release_lock(dispatch_lock, lock_token)
            await control_store.release_lock(trigger_lock, lock_token)
    return started


async def _dispatch_plan(
    db,
    plan: BatchTask,
    current: datetime,
    started: list[int],
    *,
    moment: datetime | None = None,
) -> None:
    """派发单个到期计划（锁内重读并校验，保证多实例幂等）。"""
    from agent_eval.services.engine.queue import request_task_start

    plan = await db.scalar(
        select(BatchTask)
        .where(BatchTask.id == plan.id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if plan is None or moment is None:
        return
    if (
        plan.next_run_at != moment
        or not plan.schedule_active
        or plan.status != TaskStatus.SCHEDULED.value
    ):
        # 其他实例已派发/计划已停止/触发时刻已推进：本次直接跳过。
        return
    if plan.schedule_type in PLAN_TYPES and getattr(plan, "task_role", None) == "RUN":
        # 兼容测试/历史脏数据：计划类型行不应以 RUN 身份参与派发。
        plan.task_role = "PLAN"
    if plan.schedule_type == TaskScheduleType.SCHEDULED.value:
        total = max(1, int(plan.repeat_rounds or 1))
        # 指定时间计划：始终克隆独立执行行，计划行只保留配置。
        run = clone_for_run(plan, current=current)
        db.add(run)
        await db.flush()
        plan.next_run_at = None
        plan.last_run_at = current
        plan.schedule_active = total > 1
        plan.status = TaskStatus.COMPLETED
        plan.control_state = ControlState.FINISHED.value
        plan.finished_at = current
        await db.commit()
        await scheduler.publish_status(plan.id)
        if await request_task_start(run.id):
            started.append(run.id)
            logger.info(
                "指定时间计划已启动第 1/%d 轮 plan=%s run=%s",
                total,
                plan.id,
                run.id,
            )
        return

    latest = await _latest_run_state(db, plan.id)
    latest_status = latest[0] if latest else None
    latest_round = latest[1] if latest else 0
    latest_total = latest[2] if latest else 0
    if latest_status in IN_FLIGHT_STATUSES or (
        latest_status == TaskStatus.COMPLETED.value and latest_round < latest_total
    ):
        # 上一轮还没跑完，或当天多轮批次尚未跑满：跳过本次触发，避免周期任务堆叠。
        plan.next_run_at = compute_next_run(
            schedule_type=plan.schedule_type,
            schedule_time=plan.schedule_time or "00:00",
            weekdays=plan.schedule_weekdays,
            base=current,
            timezone=plan.schedule_timezone,
        )
        await db.commit()
        logger.warning(
            "周期任务上一批次仍未结束，跳过本次触发 plan=%s status=%s round=%s/%s next=%s",
            plan.id,
            latest_status,
            latest_round,
            latest_total,
            plan.next_run_at,
        )
        return

    run = clone_for_run(plan, current=current)
    db.add(run)
    await db.flush()
    plan.last_run_at = current
    plan.next_run_at = compute_next_run(
        schedule_type=plan.schedule_type,
        schedule_time=plan.schedule_time or "00:00",
        weekdays=plan.schedule_weekdays,
        base=current,
        timezone=plan.schedule_timezone,
    )
    await db.commit()
    await scheduler.publish_status(plan.id)
    if await request_task_start(run.id):
        started.append(run.id)
        logger.info(
            "周期任务已生成并启动 plan=%s run=%s next=%s",
            plan.id,
            run.id,
            plan.next_run_at,
        )


class ScheduleDispatcher:
    """后台轮询：到点即派发定时计划 + 自愈扫描。"""

    def __init__(self, interval_seconds: float | None = None) -> None:
        self._interval = interval_seconds
        self._worker: asyncio.Task[None] | None = None

    @property
    def interval(self) -> float:
        return max(1.0, float(self._interval or settings.schedule_poll_interval_seconds))

    @property
    def running(self) -> bool:
        return self._worker is not None and not self._worker.done()

    async def start(self) -> None:
        if self.running:
            return
        self._worker = asyncio.create_task(self._loop())
        logger.info("定时派发已启动，轮询间隔 %.1fs", self.interval)

    async def stop(self) -> None:
        worker = self._worker
        self._worker = None
        if worker is None:
            return
        worker.cancel()
        await asyncio.gather(worker, return_exceptions=True)

    async def tick(self, reference: datetime | None = None) -> list[int]:
        return await run_due_tasks(reference)

    async def _loop(self) -> None:
        steps = (
            ("定时派发", self.tick),
            ("连续轮次链自愈", scheduler.resume_round_chains),
            ("孤儿计划批次自愈", scheduler.resume_orphaned_plan_runs),
            ("待启动批次自愈", scheduler.resume_start_requested_runs),
            ("单用例重试队列自愈", scheduler.resume_case_retries),
            ("中断任务接管自愈", scheduler.adopt_interrupted_tasks),
            ("孤儿执行记录收口", scheduler.close_orphaned_executions),
        )
        while True:
            for label, action in steps:
                try:
                    with project_context(None, None, True):
                        await action()
                except asyncio.CancelledError:
                    raise
                except Exception:
                    logger.exception("%s失败", label)
            await asyncio.sleep(self.interval)


schedule_dispatcher = ScheduleDispatcher()
