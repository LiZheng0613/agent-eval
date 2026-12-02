"""任务状态动作：角色判定、可执行动作与迁移约束。

这里是前后端共享语义的单一来源：API 返回值里的 ``available_actions``
由本模块计算，前端不再自行推导“是否计划/是否可重跑”。
"""

from __future__ import annotations

from datetime import datetime

from billing_qa.models.enums import TaskAction, TaskRole, TaskStatus
from billing_qa.models.task import BatchTask
from billing_qa.services.engine.state_machine import (
    PERIODIC_SCHEDULE_TYPES,
    PLAN_SCHEDULE_TYPES,
    TASK_ACTIVE_STATUSES,
    TASK_TERMINAL_STATUSES,
    is_chain_root_task,
    is_plan_task,
    is_run_task,
    task_role_of,
)

TERMINAL_STATUSES = set(TASK_TERMINAL_STATUSES)


def task_role(task: BatchTask) -> str:
    return task_role_of(task)


def is_plan(task: BatchTask) -> bool:
    return is_plan_task(task)


def is_run(task: BatchTask) -> bool:
    return is_run_task(task)


def is_chain_root(task: BatchTask) -> bool:
    """连续多轮链的根：立即执行多轮任务或指定时间多轮计划行（不含周期计划）。"""
    return is_chain_root_task(task)


def available_actions(
    task: BatchTask,
    *,
    unfinished_cases: int = 0,
    retry_failed_targets: int = 0,
    retry_case_targets: int = 0,
    retrying_cases: int = 0,
    active_run_status: str | None = None,
    chain_status: str | None = None,
) -> list[str]:
    """按当前状态给出用户可执行动作；后端接口使用同一套前置条件校验。"""
    role = task_role(task)
    status = str(task.status)
    actions: list[str] = []

    if role == TaskRole.PLAN.value:
        active = bool(task.schedule_active)
        if status == TaskStatus.SCHEDULED.value and active:
            actions.extend(
                [
                    TaskAction.RUN_NOW.value,
                    TaskAction.STOP_PLAN.value,
                    TaskAction.EDIT_RUNTIME.value,
                ]
            )
        elif status == TaskStatus.ABORTED.value:
            periodic = str(task.schedule_type) in PERIODIC_SCHEDULE_TYPES
            periodic_ready = periodic and bool(getattr(task, "schedule_time", None))
            scheduled_at = getattr(task, "scheduled_at", None)
            # 指定时间计划必须有未来的 scheduled_at 才能原地启用；缺失时
            # 不再下发死按钮（后端会要求重新填写时间）。
            if periodic_ready or (
                scheduled_at is not None and scheduled_at > datetime.now()
            ):
                actions.append(TaskAction.ENABLE_PLAN.value)
        elif status == TaskStatus.COMPLETED.value:
            # 1 轮 SCHEDULED 计划触发后进入 COMPLETED 但派生子批次仍在途时，
            # 或连续多轮定时计划链仍在运行/待续跑（非整链 COMPLETED）时，允许从计划行直接停止。
            chain_done = chain_status == TaskStatus.COMPLETED.value
            if active_run_status in TASK_ACTIVE_STATUSES or (
                active and is_chain_root(task) and not chain_done
            ):
                actions.append(TaskAction.STOP_PLAN.value)
        if active_run_status in TASK_ACTIVE_STATUSES:
            actions = [a for a in actions if a != TaskAction.RUN_NOW.value]
        return list(dict.fromkeys(actions))

    # RUN：可执行批次
    if status == TaskStatus.PENDING.value:
        actions.append(TaskAction.START.value)
        if not is_chain_root(task) or not bool(task.schedule_active):
            actions.append(TaskAction.ABORT.value)
        actions.append(TaskAction.EDIT_RUNTIME.value)
    elif status == TaskStatus.RUNNING.value:
        if not is_chain_root(task) or not bool(task.schedule_active):
            actions.append(TaskAction.ABORT.value)
        actions.append(TaskAction.EDIT_RUNTIME.value)
        # 单用例重试队列运行期间任务也是 RUNNING，但允许继续追加用例。
        if retrying_cases > 0:
            actions.append(TaskAction.RETRY_CASES.value)
    else:
        if unfinished_cases > 0 and status in {
            TaskStatus.ABORTED.value,
            TaskStatus.FAILED.value,
        }:
            actions.append(TaskAction.RESUME.value)
        if retry_failed_targets > 0:
            actions.append(TaskAction.RETRY_FAILED.value)
        if retry_case_targets > 0:
            actions.append(TaskAction.RETRY_CASES.value)
        if status == TaskStatus.FAILED.value and can_continue_rounds(task):
            actions.append(TaskAction.CONTINUE_ROUNDS.value)

    # 连续多轮链根仍可停止后续轮次（整链已 COMPLETED 时不再下发无实际效果的“停止计划”；
    # 自身 FAILED/ABORTED 且整链已无在途轮次时不暴露无意义的停止计划，仅当用户续跑出运行中子轮时允许停止）。
    chain_done = chain_status == TaskStatus.COMPLETED.value
    chain_running = chain_status in TASK_ACTIVE_STATUSES
    if (
        is_chain_root(task)
        and bool(task.schedule_active)
        and not chain_done
        and (
            status
            in {
                TaskStatus.PENDING.value,
                TaskStatus.RUNNING.value,
                TaskStatus.COMPLETED.value,
            }
            or chain_running
        )
    ):
        actions.append(TaskAction.STOP_PLAN.value)

    return list(dict.fromkeys(actions))


def can_continue_rounds(task: BatchTask) -> bool:
    """失败轮是否还存在未执行的后续轮次（不含是否已有子轮，接口会做幂等校验）。"""
    total = max(1, int(task.repeat_rounds or 1))
    current = max(1, int(task.round_index or 1))
    return current < total


__all__ = [
    "PLAN_SCHEDULE_TYPES",
    "TERMINAL_STATUSES",
    "available_actions",
    "can_continue_rounds",
    "is_chain_root",
    "is_plan",
    "is_run",
    "task_role",
]
