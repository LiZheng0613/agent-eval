"""通知中心 PAT 项目范围谓词（R3-A01）。

统一收敛 PROJECT / USER / GLOBAL 三类令牌在个人通知链路上的项目隔离口径：

* 非 PAT 身份：不受限（``None``）；
* PROJECT 令牌：锁定到签发时的单项目；
* USER 令牌：声明 ``allowed_project_ids`` 时限制在白名单内，空集合 fail-closed；
* GLOBAL 超管全局令牌：沿用个人通知全量语义（不附加项目过滤）。
"""

from __future__ import annotations

from typing import Any

from sqlalchemy import false

from agent_eval.core.context import CurrentUser
from agent_eval.models.notification import NotificationEvent


def pat_notification_project_ids(user: CurrentUser) -> frozenset[int] | None:
    """返回当前身份在通知查询/WS 推送中允许访问的项目集合。

    ``None`` 表示不限制；空集合表示 fail-closed（任何项目事件都不可见）。
    """
    if not getattr(user, "is_pat", False):
        return None
    if getattr(user, "is_global_admin_token", False):
        return None
    if user.project_id is not None:
        return frozenset({int(user.project_id)})
    allowed = user.allowed_project_ids
    if allowed is not None:
        return frozenset(int(item) for item in allowed)
    return None


def notification_pat_filter(user: CurrentUser) -> list[Any]:
    """通知事件 SQL 过滤条件列表（空 list 表示不限制）。"""
    ids = pat_notification_project_ids(user)
    if ids is None:
        return []
    if not ids:
        return [false()]
    return [NotificationEvent.project_id.in_(sorted(ids))]


def notification_pat_condition(ids: frozenset[int] | None) -> Any:
    """按已计算的项目集合返回 SQL 条件；``None`` 返回 ``None``。"""
    if ids is None:
        return None
    if not ids:
        return false()
    return NotificationEvent.project_id.in_(sorted(ids))
