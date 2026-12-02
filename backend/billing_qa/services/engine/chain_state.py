"""轮次链状态：把根任务派生出的多轮执行聚合成一个对外状态。

立即执行的连续多轮任务，根行本身就是第 1 轮；指定时间的连续多轮计划，
根行只是计划配置。两种情况都不能用根行的 ``status`` 代表整条链：
第 1 轮跑完后根行可能是 COMPLETED，而第 2 轮仍在 RUNNING。

这里的纯函数只做状态归并，不访问数据库，便于单测覆盖所有边界。
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from typing import NamedTuple

from billing_qa.services.engine.state_machine import TASK_TERMINAL_STATUSES

# 轮次终态（含失败 / 终止），用于统计已收口轮次
TERMINAL_ROUND_STATUSES = TASK_TERMINAL_STATUSES


class ChainRound(NamedTuple):
    """链上一轮的最小状态行。"""

    id: int
    round_index: int | None
    status: str


@dataclass(frozen=True, slots=True)
class ChainState:
    """轮次链的聚合展示状态。"""

    status: str
    active_run_id: int | None
    finished_rounds: int


def derive_chain_state(
    *,
    schedule_active: bool,
    repeat_rounds: int,
    rounds: Iterable[ChainRound],
) -> ChainState:
    """按轮次状态推导整条链的状态。

    优先级：
    1. 有 RUNNING 轮次 → RUNNING；
    2. 有 PENDING 轮次 → PENDING；
    3. 最后一轮 FAILED / ABORTED → 对应失败 / 终止；
    4. 已达到计划轮数且全部收口 → COMPLETED；
    5. 计划仍有效但下一轮尚未创建 → PENDING；
    6. 计划已停止且未跑满 → ABORTED。
    """
    ordered_by_index: dict[int, ChainRound] = {}
    for item in rounds:
        index = max(1, int(item.round_index or 1))
        existing = ordered_by_index.get(index)
        # 同一轮次出现重复记录时保留最新一条，避免重复派发把条数凑够。
        if existing is None or int(item.id or 0) >= int(existing.id or 0):
            ordered_by_index[index] = item
    ordered = [ordered_by_index[index] for index in sorted(ordered_by_index)]
    statuses = [str(item.status).upper() for item in ordered]
    total_rounds = max(1, int(repeat_rounds or 1))
    finished_rounds = sum(
        1
        for index in range(1, total_rounds + 1)
        if index in ordered_by_index
        and str(ordered_by_index[index].status).upper() in TERMINAL_ROUND_STATUSES
    )

    running = next(
        (
            item
            for item, status in zip(ordered, statuses, strict=False)
            if status == "RUNNING"
        ),
        None,
    )
    if running is not None:
        return ChainState("RUNNING", running.id, finished_rounds)

    pending = next(
        (
            item
            for item, status in zip(ordered, statuses, strict=False)
            if status == "PENDING"
        ),
        None,
    )
    if pending is not None and schedule_active:
        return ChainState("PENDING", pending.id, finished_rounds)

    latest = statuses[-1] if statuses else ""
    if latest == "FAILED":
        return ChainState("FAILED", None, finished_rounds)
    if latest == "ABORTED":
        return ChainState("ABORTED", None, finished_rounds)
    if len(ordered) >= total_rounds and all(
        status in TERMINAL_ROUND_STATUSES for status in statuses
    ) and all(index in ordered_by_index for index in range(1, total_rounds + 1)):
        return ChainState("COMPLETED", None, finished_rounds)
    if not schedule_active:
        return ChainState("ABORTED", None, finished_rounds)
    # 链仍有效，但下一轮还没创建出来（刚完成上一轮 / 等待恢复扫描）
    return ChainState("PENDING", None, finished_rounds)
