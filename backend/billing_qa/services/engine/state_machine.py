"""端到端任务与执行状态机：集中维护状态集合、计划/批次边界与合法跃迁口径。"""

from __future__ import annotations

from typing import Any

from billing_qa.models.enums import (
    ControlState,
    ExecutionStatus,
    TaskScheduleType,
    TaskStatus,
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
TASK_ALLOWED_TRANSITIONS: dict[str, frozenset[str]] = {
    TaskStatus.SCHEDULED.value: frozenset(
        {
            TaskStatus.SCHEDULED.value,
            TaskStatus.PENDING.value,
            TaskStatus.COMPLETED.value,
            TaskStatus.ABORTED.value,
        }
    ),
    TaskStatus.PENDING.value: frozenset(
        {
            TaskStatus.PENDING.value,
            TaskStatus.RUNNING.value,
            TaskStatus.COMPLETED.value,
            TaskStatus.ABORTED.value,
            TaskStatus.FAILED.value,
        }
    ),
    TaskStatus.RUNNING.value: frozenset(
        {
            TaskStatus.RUNNING.value,
            TaskStatus.COMPLETED.value,
            TaskStatus.ABORTED.value,
            TaskStatus.FAILED.value,
        }
    ),
    TaskStatus.COMPLETED.value: frozenset(
        {
            TaskStatus.COMPLETED.value,
            TaskStatus.RUNNING.value,  # 失败重跑 / 单用例重试
            TaskStatus.SCHEDULED.value,  # 周期计划重新激活
        }
    ),
    TaskStatus.ABORTED.value: frozenset(
        {
            TaskStatus.ABORTED.value,
            TaskStatus.RUNNING.value,  # 续做 / 失败重跑 / 单用例重试
            TaskStatus.SCHEDULED.value,  # 定时计划重新激活
        }
    ),
    TaskStatus.FAILED.value: frozenset(
        {
            TaskStatus.FAILED.value,
            TaskStatus.RUNNING.value,  # 续做 / 失败重跑 / 单用例重试
            TaskStatus.SCHEDULED.value,  # 定时计划重新激活
        }
    ),
}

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

PERIODIC_SCHEDULE_TYPES: frozenset[str] = frozenset(
    {TaskScheduleType.DAILY.value, TaskScheduleType.WEEKLY.value}
)


def is_plan_container(task: Any) -> bool:
    """是否为「计划模板容器行」（本身不直接承载用例执行）。

    - ``DAILY`` / ``WEEKLY``：永远是计划容器，每次触发克隆子批次；
    - ``SCHEDULED`` 且 ``repeat_rounds > 1``：多轮定时计划的根行同样只做配置容器，
      第 1 轮起克隆独立子批次；
    - ``SCHEDULED`` 且 ``repeat_rounds <= 1``：一次性单轮计划到点原地执行，不是容器；
    - ``IMMEDIATE``：立即执行批次（含立即多轮第 1 轮），不是容器。
    """
    schedule_type = str(getattr(task, "schedule_type", "") or TaskScheduleType.IMMEDIATE.value)
    if schedule_type in PERIODIC_SCHEDULE_TYPES:
        return True
    if schedule_type == TaskScheduleType.SCHEDULED.value:
        return max(1, int(getattr(task, "repeat_rounds", 1) or 1)) > 1
    return False


def is_executed_one_shot_schedule(task: Any) -> bool:
    """一次性单轮定时任务是否已进入或经历过实际执行。"""
    schedule_type = str(getattr(task, "schedule_type", "") or "")
    if schedule_type != TaskScheduleType.SCHEDULED.value:
        return False
    if max(1, int(getattr(task, "repeat_rounds", 1) or 1)) > 1:
        return False
    return getattr(task, "started_at", None) is not None or str(
        getattr(task, "status", "") or ""
    ) in {TaskStatus.RUNNING.value, TaskStatus.COMPLETED.value, TaskStatus.FAILED.value}


def can_transition_task_status(current: str, target: str) -> bool:
    """判断任务状态跃迁是否在状态机允许集合内。"""
    allowed = TASK_ALLOWED_TRANSITIONS.get(str(current))
    if allowed is None:
        return True
    return str(target) in allowed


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
