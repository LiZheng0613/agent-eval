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


def _normalized_scope_type(user: CurrentUser) -> str:
    """规范化令牌作用域类型（缺失时按历史字段推断）。"""
    scope_type = str(getattr(user, "token_scope_type", "") or "").strip().upper()
    if scope_type in {"GLOBAL", "USER", "PROJECT"}:
        return scope_type
    if getattr(user, "is_global_admin_token", False):
        return "GLOBAL"
    if getattr(user, "allowed_project_ids", None) is not None:
        return "USER"
    if user.project_id is not None:
        return "PROJECT"
    return ""


def pat_notification_project_ids(user: CurrentUser) -> frozenset[int] | None:
    """返回当前身份在通知查询/WS 推送中允许访问的项目集合。

    ``None`` 表示不限制；空集合表示 fail-closed（任何项目事件都不可见）。

    A1-03：严格按 ``token_scope_type`` 分流，禁止把请求头绑定后的 ``USER`` 令牌
    （``X-Project-Id`` 会写入 ``user.project_id``）误判为单项目锁定的 ``PROJECT`` 令牌：
    - ``GLOBAL`` → ``None``；
    - ``USER`` → 始终使用 ``allowed_project_ids``（忽略请求头绑定的 ``project_id``）；
    - ``PROJECT``（或历史无类型、无白名单但有 ``project_id``）→ ``{user.project_id}``。
    """
    if not getattr(user, "is_pat", False):
        return None
    if getattr(user, "is_global_admin_token", False):
        return None
    scope_type = _normalized_scope_type(user)
    if scope_type == "GLOBAL":
        return None
    if scope_type == "USER":
        allowed = user.allowed_project_ids
        if allowed is None:
            return None
        return frozenset(int(item) for item in allowed)
    if scope_type == "PROJECT":
        if user.project_id is None:
            return frozenset()
        return frozenset({int(user.project_id)})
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
