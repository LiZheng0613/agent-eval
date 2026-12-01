"""任务状态动作：角色判定、可执行动作与迁移约束。

这里是前后端共享语义的单一来源：API 返回值里的 ``available_actions``
由本模块计算，前端不再自行推导“是否计划/是否可重跑”。
"""

from __future__ import annotations

from datetime import datetime

from billing_qa.models.enums import TaskAction, TaskRole, TaskStatus
from billing_qa.models.task import BatchTask

PLAN_SCHEDULE_TYPES = {"SCHEDULED", "DAILY", "WEEKLY"}
TERMINAL_STATUSES = {TaskStatus.COMPLETED.value, TaskStatus.ABORTED.value, TaskStatus.FAILED.value}


def task_role(task: BatchTask) -> str:
    role = getattr(task, "task_role", None)
    if role in {TaskRole.PLAN.value, TaskRole.RUN.value}:
        return str(role)
    return (
        TaskRole.PLAN.value
        if str(task.schedule_type) in PLAN_SCHEDULE_TYPES
        else TaskRole.RUN.value
    )


def is_plan(task: BatchTask) -> bool:
    return task_role(task) == TaskRole.PLAN.value


def is_run(task: BatchTask) -> bool:
    return not is_plan(task)


def is_chain_root(task: BatchTask) -> bool:
    """连续多轮链的根：立即执行多轮任务或指定时间多轮计划行。"""
    if task.schedule_source_id is not None:
        return False
    return max(1, int(task.repeat_rounds or 1)) > 1


def available_actions(
    task: BatchTask,
    *,
    unfinished_cases: int = 0,
    retry_failed_targets: int = 0,
    retry_case_targets: int = 0,
    retrying_cases: int = 0,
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
            periodic = str(task.schedule_type) in {"DAILY", "WEEKLY"}
            periodic_ready = periodic and bool(getattr(task, "schedule_time", None))
            scheduled_at = getattr(task, "scheduled_at", None)
            # 指定时间计划必须有未来的 scheduled_at 才能原地启用；缺失时
            # 不再下发死按钮（后端会要求重新填写时间）。
            if periodic_ready or (
                scheduled_at is not None and scheduled_at > datetime.now()
            ):
                actions.append(TaskAction.ENABLE_PLAN.value)
        elif (
            status == TaskStatus.COMPLETED.value
            and active
            and is_chain_root(task)
        ):
            actions.append(TaskAction.STOP_PLAN.value)
        return actions

    # RUN：可执行批次
    if status == TaskStatus.PENDING.value:
        actions.append(TaskAction.START.value)
        if not is_chain_root(task):
            actions.append(TaskAction.ABORT.value)
        actions.append(TaskAction.EDIT_RUNTIME.value)
    elif status == TaskStatus.RUNNING.value:
        if not is_chain_root(task):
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

    # 连续多轮链根仍可停止后续轮次（不随批次状态消失）。
    # FAILED/ABORTED 的链已经停止，不再下发无实际效果的“停止计划”。
    if (
        is_chain_root(task)
        and bool(task.schedule_active)
        and status
        in {
            TaskStatus.PENDING.value,
            TaskStatus.RUNNING.value,
            TaskStatus.COMPLETED.value,
        }
    ):
        actions.append(TaskAction.STOP_PLAN.value)

    return list(dict.fromkeys(actions))


def can_continue_rounds(task: BatchTask) -> bool:
    """失败轮是否还存在未执行的后续轮次（不含是否已有子轮，接口会做幂等校验）。"""
    total = max(1, int(task.repeat_rounds or 1))
    current = max(1, int(task.round_index or 1))
    return current < total


# 允许的迁移：动作 -> (RUN 前置状态, PLAN 前置状态)
# 仅供文档与接口守卫使用；真正的条件更新由数据库行锁保证。
RUN_ACTION_SOURCE: dict[str, set[str]] = {
    TaskAction.START.value: {TaskStatus.PENDING.value},
    TaskAction.ABORT.value: {TaskStatus.PENDING.value, TaskStatus.RUNNING.value},
    TaskAction.RESUME.value: {TaskStatus.ABORTED.value, TaskStatus.FAILED.value},
    TaskAction.RETRY_FAILED.value: {
        TaskStatus.COMPLETED.value,
        TaskStatus.ABORTED.value,
        TaskStatus.FAILED.value,
    },
    TaskAction.RETRY_CASES.value: {
        TaskStatus.COMPLETED.value,
        TaskStatus.ABORTED.value,
        TaskStatus.FAILED.value,
    },
    TaskAction.CONTINUE_ROUNDS.value: {TaskStatus.FAILED.value},
    TaskAction.STOP_PLAN.value: {
        TaskStatus.PENDING.value,
        TaskStatus.RUNNING.value,
        TaskStatus.COMPLETED.value,
        TaskStatus.FAILED.value,
        TaskStatus.ABORTED.value,
    },
}
