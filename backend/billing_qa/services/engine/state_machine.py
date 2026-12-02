"""端到端任务与执行状态机：集中维护角色口径、状态集合与收口规则。

所有模块（models / task_state / chain_state / metrics / scheduler / schedule / tasks）
统一从本模块读取状态常量与公共收口函数，避免多处维护产生漂移。

角色约定（与数据库 ``batch_task.task_role`` 一致）：
- ``PLAN``（``SCHEDULED`` / ``DAILY`` / ``WEEKLY``）：计划配置行，永不原地执行，
  每次触发均克隆独立 ``RUN`` 子批次（1 轮 ``SCHEDULED`` 亦克隆子批次，并在派发后
  标记计划行为 ``COMPLETED``）。
- ``RUN``（``IMMEDIATE`` 及计划克隆出的子批次）：实际执行批次。
"""

from __future__ import annotations

from typing import Any

from billing_qa.models.enums import (
    ControlState,
    ExecutionStatus,
    TaskRole,
    TaskScheduleType,
    TaskStatus,
)

# ------------------------------------------------------------------ #
# 角色与调度类型集合
# ------------------------------------------------------------------ #
PLAN_SCHEDULE_TYPES: frozenset[str] = frozenset(
    {
        TaskScheduleType.SCHEDULED.value,
        TaskScheduleType.DAILY.value,
        TaskScheduleType.WEEKLY.value,
    }
)
PERIODIC_SCHEDULE_TYPES: frozenset[str] = frozenset(
    {TaskScheduleType.DAILY.value, TaskScheduleType.WEEKLY.value}
)
CHAIN_ROOT_SCHEDULE_TYPES: frozenset[str] = frozenset(
    {TaskScheduleType.IMMEDIATE.value, TaskScheduleType.SCHEDULED.value}
)

# ------------------------------------------------------------------ #
# 任务状态集合
# ------------------------------------------------------------------ #
TASK_ACTIVE_STATUSES: frozenset[str] = frozenset(
    {TaskStatus.PENDING.value, TaskStatus.RUNNING.value}
)
TASK_TERMINAL_STATUSES: frozenset[str] = frozenset(
    {TaskStatus.COMPLETED.value, TaskStatus.ABORTED.value, TaskStatus.FAILED.value}
)

# ------------------------------------------------------------------ #
# 执行记录状态集合（finished 与 unfinished 严格互补）
# ------------------------------------------------------------------ #
EXECUTION_FINISHED_STATUSES: frozenset[str] = frozenset(
    {
        ExecutionStatus.PASS.value,
        ExecutionStatus.FAIL.value,
        ExecutionStatus.ERROR.value,
        ExecutionStatus.MAX_TURNS_EXCEEDED.value,
        ExecutionStatus.REPETITION_ABORT.value,
    }
)
EXECUTION_UNFINISHED_STATUSES: frozenset[str] = frozenset(
    {
        ExecutionStatus.QUEUED.value,
        ExecutionStatus.PENDING.value,
        ExecutionStatus.RUNNING.value,
        ExecutionStatus.ABORTED.value,
    }
)
EXECUTION_TERMINAL_STATUSES: frozenset[str] = EXECUTION_FINISHED_STATUSES | frozenset(
    {ExecutionStatus.ABORTED.value}
)
EXECUTION_RETRYABLE_STATUSES: frozenset[str] = frozenset(
    {
        ExecutionStatus.FAIL.value,
        ExecutionStatus.ERROR.value,
        ExecutionStatus.MAX_TURNS_EXCEEDED.value,
        ExecutionStatus.REPETITION_ABORT.value,
        ExecutionStatus.ABORTED.value,
    }
)


def task_role_of(task: Any) -> str:
    """推导任务角色：显式 ``task_role`` 优先，否则按调度类型回退。"""
    role = getattr(task, "task_role", None)
    if role in {TaskRole.PLAN.value, TaskRole.RUN.value}:
        return str(role)
    schedule_type = str(getattr(task, "schedule_type", "") or TaskScheduleType.IMMEDIATE.value)
    return TaskRole.PLAN.value if schedule_type in PLAN_SCHEDULE_TYPES else TaskRole.RUN.value


def is_plan_task(task: Any) -> bool:
    """是否为计划配置行（PLAN，不直接承载用例执行）。"""
    return task_role_of(task) == TaskRole.PLAN.value


def is_run_task(task: Any) -> bool:
    """是否为可执行批次行（RUN）。"""
    return not is_plan_task(task)


def is_chain_root_task(task: Any) -> bool:
    """连续多轮链的根：立即执行多轮任务或指定时间多轮计划行（不含周期计划）。"""
    if getattr(task, "schedule_source_id", None) is not None:
        return False
    schedule_type = str(getattr(task, "schedule_type", "") or TaskScheduleType.IMMEDIATE.value)
    if schedule_type not in CHAIN_ROOT_SCHEDULE_TYPES:
        return False
    return max(1, int(getattr(task, "repeat_rounds", 1) or 1)) > 1


def control_state_for_status(status: str) -> str:
    """把任务终态/运行态映射为对应的 control_state。"""
    if status == TaskStatus.COMPLETED.value:
        return ControlState.FINISHED.value
    if status == TaskStatus.ABORTED.value:
        return ControlState.ABORTED.value
    if status == TaskStatus.FAILED.value:
        return ControlState.FAILED.value
    return ControlState.RUNNING.value


def resolve_case_retry_outcome(
    *,
    aborted: bool,
    unfinished_cases: int,
    previous_status: str | None,
) -> tuple[TaskStatus, str]:
    """决定单用例重试队列结束后任务应落入的 (status, control_state)。

    - 用户主动终止：统一收口为 ABORTED；
    - 所有用例均已有最终判定（unfinished_cases == 0）：收口为 COMPLETED / FINISHED；
    - 仍有未完成用例（如对 ABORTED/FAILED 任务只重试了其中 1 条失败用例）：
      保留原任务终态（默认 ABORTED），避免伪造 COMPLETED 锁死「续做」或误拉起下一轮。
    """
    if aborted:
        return TaskStatus.ABORTED, ControlState.ABORTED.value
    if unfinished_cases <= 0:
        return TaskStatus.COMPLETED, ControlState.FINISHED.value
    if previous_status == TaskStatus.FAILED.value:
        return TaskStatus.FAILED, ControlState.FAILED.value
    return TaskStatus.ABORTED, ControlState.ABORTED.value
