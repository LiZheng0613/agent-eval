"""ARCH-007 扩展点 3：实时三层 RBAC ∩ 勾选矩阵 ∩ 条件规则匹配器。

投递展开前对每个目标用户实时重新计算项目 / 业务域 / 平台权限；用户被移出
项目、降权或禁用后立即停止推送（SEC-01），绝不使用缓存快照放行。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import and_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from billing_qa.core.logging import get_logger
from billing_qa.models.notification import (
    NotificationChannel,
    NotificationDelivery,
    NotificationEvent,
    NotificationPreference,
    NotificationSubscription,
)
from billing_qa.models.user import (
    SysPermission,
    SysRole,
    SysUser,
    sys_role_permission,
    sys_user_role,
)
from billing_qa.models.workspace import (
    DomainMember,
    Project,
    ProjectMember,
)
from billing_qa.services.notifications.catalog import NotificationEventDef
from billing_qa.services.notifications.conditions import evaluate_conditions

logger = get_logger(__name__)

DEFAULT_BACKOFF_SECONDS = (5, 30, 120, 600)
MAX_ATTEMPTS = len(DEFAULT_BACKOFF_SECONDS)


@dataclass(frozen=True, slots=True)
class _EventView:
    """条件评估器的只读视图（与 NotificationEvent ORM 解耦）。"""

    event_type: str
    category: str
    level: str
    payload: dict[str, Any]


@dataclass(slots=True)
class _PreferenceView:
    inbox_enabled: bool = True
    websocket_enabled: bool = True
    external_push_enabled: bool = False
    quiet_hours: dict[str, Any] | None = None


def _event_type_matches(rule: str, event_type: str) -> bool:
    rule = (rule or "").strip()
    if not rule:
        return False
    if rule == event_type:
        return True
    if rule.endswith(".*"):
        return event_type.startswith(rule[:-1])
    if rule.endswith("*"):
        return event_type.startswith(rule[:-1])
    return False


def _as_dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def in_quiet_hours(config: dict[str, Any] | None, *, now: datetime | None = None) -> bool:
    """判断当前时间是否落入免打扰时段。

    支持 ``{"start": "22:00", "end": "08:00"}``（可跨天）与可选的
    ``{"enabled": false}`` 关闭开关；非法配置按不启用处理。
    """
    cfg = _as_dict(config)
    if not cfg or cfg.get("enabled") is False:
        return False
    start = str(cfg.get("start") or "").strip()
    end = str(cfg.get("end") or "").strip()
    if not start or not end:
        return False
    try:
        start_h, start_m = (int(item) for item in start.split(":", 1))
        end_h, end_m = (int(item) for item in end.split(":", 1))
    except (TypeError, ValueError):
        return False
    current = now or datetime.now()
    minutes = current.hour * 60 + current.minute
    start_min = start_h * 60 + start_m
    end_min = end_h * 60 + end_m
    if start_min == end_min:
        return False
    if start_min < end_min:
        return start_min <= minutes < end_min
    return minutes >= start_min or minutes < end_min


async def _has_platform_permission(db: AsyncSession, user_id: int, permission: str) -> bool:
    admin = await db.scalar(
        select(SysRole.id)
        .join(sys_user_role, sys_user_role.c.role_id == SysRole.id)
        .where(
            sys_user_role.c.user_id == user_id,
            SysRole.code == "SYSTEM_ADMIN",
            SysRole.status == "ACTIVE",
        )
        .limit(1)
    )
    if admin is not None:
        return True
    found = await db.scalar(
        select(SysPermission.id)
        .join(sys_role_permission, sys_role_permission.c.permission_id == SysPermission.id)
        .join(SysRole, SysRole.id == sys_role_permission.c.role_id)
        .join(sys_user_role, sys_user_role.c.role_id == SysRole.id)
        .where(
            sys_user_role.c.user_id == user_id,
            SysRole.status == "ACTIVE",
            SysRole.scope == "PLATFORM",
            SysPermission.code == permission,
        )
        .limit(1)
    )
    return found is not None


async def _has_domain_permission(
    db: AsyncSession, user_id: int, domain_id: int, permission: str
) -> bool:
    if await _has_platform_permission(db, user_id, permission):
        return True
    found = await db.scalar(
        select(SysPermission.id)
        .join(sys_role_permission, sys_role_permission.c.permission_id == SysPermission.id)
        .join(SysRole, SysRole.id == sys_role_permission.c.role_id)
        .join(DomainMember, DomainMember.role_id == SysRole.id)
        .where(
            DomainMember.user_id == user_id,
            DomainMember.domain_id == domain_id,
            SysRole.status == "ACTIVE",
            SysRole.scope == "DOMAIN",
            SysPermission.code == permission,
        )
        .limit(1)
    )
    return found is not None


async def _has_project_permission(
    db: AsyncSession,
    user_id: int,
    project: Project,
    permission: str,
) -> bool:
    if await _has_platform_permission(db, user_id, permission):
        return True
    direct = await db.scalar(
        select(SysPermission.id)
        .join(sys_role_permission, sys_role_permission.c.permission_id == SysPermission.id)
        .join(SysRole, SysRole.id == sys_role_permission.c.role_id)
        .join(ProjectMember, ProjectMember.role_id == SysRole.id)
        .where(
            ProjectMember.user_id == user_id,
            ProjectMember.project_id == project.id,
            SysRole.status == "ACTIVE",
            SysRole.scope == "PROJECT",
            SysPermission.code == permission,
        )
        .limit(1)
    )
    if direct is not None:
        return True
    # 业务域角色按项目 stage 派生为 DEV / QA 项目角色，再取该角色权限。
    domain_role = aliased(SysRole)
    if str(project.stage).upper() == "QA":
        derived_match = domain_role.qa_role_id == SysRole.id
    else:
        derived_match = domain_role.dev_role_id == SysRole.id
    derived = await db.scalar(
        select(SysPermission.id)
        .join(sys_role_permission, sys_role_permission.c.permission_id == SysPermission.id)
        .join(SysRole, SysRole.id == sys_role_permission.c.role_id)
        .join(
            domain_role,
            and_(
                derived_match,
                domain_role.status == "ACTIVE",
                domain_role.scope == "DOMAIN",
            ),
        )
        .join(
            DomainMember,
            and_(
                DomainMember.role_id == domain_role.id,
                DomainMember.user_id == user_id,
                DomainMember.domain_id == project.domain_id,
            ),
        )
        .where(
            SysRole.status == "ACTIVE",
            SysRole.scope == "PROJECT",
            SysPermission.code == permission,
        )
        .limit(1)
    )
    return derived is not None


async def user_has_permission(
    db: AsyncSession,
    user_id: int,
    defn: NotificationEventDef,
    *,
    project_id: int | None,
    domain_id: int | None,
) -> bool:
    """按事件作用域实时校验目标用户是否仍持有 ``required_permission``。"""
    scope = (defn.scope or "PROJECT").upper()
    if scope == "PLATFORM":
        return await _has_platform_permission(db, user_id, defn.required_permission)
    if scope == "DOMAIN":
        if domain_id is None:
            return False
        return await _has_domain_permission(
            db, user_id, domain_id, defn.required_permission
        )
    if project_id is None:
        return False
    project = await db.get(Project, project_id)
    if project is None or not project.is_active:
        return False
    return await _has_project_permission(
        db, user_id, project, defn.required_permission
    )


async def _default_candidate_ids(
    db: AsyncSession,
    defn: NotificationEventDef,
    *,
    project_id: int | None,
    domain_id: int | None,
) -> set[int]:
    scope = (defn.scope or "PROJECT").upper()
    if scope == "PLATFORM":
        rows = await db.execute(
            select(SysUser.id).where(SysUser.status == "ACTIVE").limit(500)
        )
        return {int(item) for item in rows.scalars().all()}
    if scope == "DOMAIN":
        if domain_id is None:
            return set()
        rows = await db.execute(
            select(DomainMember.user_id).where(DomainMember.domain_id == domain_id)
        )
        ids = {int(item) for item in rows.scalars().all()}
        return ids
    if project_id is None:
        return set()
    ids: set[int] = set()
    rows = await db.execute(
        select(ProjectMember.user_id).where(ProjectMember.project_id == project_id)
    )
    ids.update(int(item) for item in rows.scalars().all())
    project = await db.get(Project, project_id)
    if project is not None:
        rows = await db.execute(
            select(DomainMember.user_id).where(
                DomainMember.domain_id == project.domain_id
            )
        )
        ids.update(int(item) for item in rows.scalars().all())
    return ids


def _scope_matches(
    sub: NotificationSubscription,
    event: NotificationEvent,
) -> bool:
    scope = (sub.scope_type or "ALL_ACCESSIBLE").upper()
    if scope == "OWN_ONLY":
        return event.owner_user_id == sub.user_id or event.actor_user_id == sub.user_id
    if scope == "PROJECT":
        if event.project_id is None:
            return False
        return sub.project_id is None or sub.project_id == event.project_id
    if scope == "DOMAIN":
        if event.domain_id is None:
            return False
        return sub.domain_id is None or sub.domain_id == event.domain_id
    return True


async def _preferences(db: AsyncSession, user_id: int) -> tuple[_PreferenceView, dict | None]:
    row = await db.get(NotificationPreference, user_id)
    if row is None:
        return _PreferenceView(), None
    return (
        _PreferenceView(
            inbox_enabled=bool(row.inbox_enabled),
            websocket_enabled=bool(row.websocket_enabled),
            external_push_enabled=bool(row.external_push_enabled),
            quiet_hours=_as_dict(row.quiet_hours) or None,
        ),
        _as_dict(row.quiet_hours) or None,
    )


async def _load_active_channels(
    db: AsyncSession, channel_ids: set[int]
) -> dict[int, NotificationChannel]:
    if not channel_ids:
        return {}
    rows = await db.execute(
        select(NotificationChannel).where(
            NotificationChannel.id.in_(channel_ids),
            NotificationChannel.is_active.is_(True),
        )
    )
    return {int(item.id): item for item in rows.scalars().all()}


async def match_event(
    db: AsyncSession,
    event: NotificationEvent,
    defn: NotificationEventDef,
    *,
    now: datetime | None = None,
) -> list[NotificationDelivery]:
    """展开事件为 ``INBOX`` / ``WEBSOCKET`` / ``EXTERNAL`` 投递行。

    调用方必须是 ``open_bypass_session()`` 的跨用户上下文；本函数内部会做
    实时权限复核，不依赖 RLS 放行结果。
    """
    current = now or datetime.now()
    view = _EventView(
        event_type=event.event_type,
        category=event.category,
        level=event.level,
        payload=_as_dict(event.payload_json),
    )

    rows = await db.execute(
        select(NotificationSubscription).where(
            NotificationSubscription.enabled.is_(True)
        )
    )
    all_subs = list(rows.scalars().all())
    matching_subs = [
        sub for sub in all_subs if _event_type_matches(sub.event_type, event.event_type)
    ]

    candidates: set[int] = {int(sub.user_id) for sub in matching_subs}
    if event.owner_user_id is not None:
        candidates.add(int(event.owner_user_id))
    if event.category == "PLATFORM" and event.actor_user_id is not None:
        candidates.add(int(event.actor_user_id))
    # 默认开箱即用：没有显式订阅时，向事件作用域内的相关人推送站内 + WebSocket。
    if not matching_subs:
        candidates |= await _default_candidate_ids(
            db, defn, project_id=event.project_id, domain_id=event.domain_id
        )

    active_channels = await _load_active_channels(
        db,
        {
            int(sub.channel_id)
            for sub in matching_subs
            if sub.channel_id is not None and (sub.target_kind or "").upper() == "CHANNEL"
        },
    )

    deliveries: list[NotificationDelivery] = []
    seen: set[tuple[int, str, int]] = set()

    for user_id in sorted(candidates):
        if not await user_has_permission(
            db,
            user_id,
            defn,
            project_id=event.project_id,
            domain_id=event.domain_id,
        ):
            continue
        prefs, pref_quiet = await _preferences(db, user_id)
        user_subs = [sub for sub in matching_subs if int(sub.user_id) == user_id]
        targets: list[tuple[str, int | None, dict | None, dict | None]] = []
        if user_subs:
            for sub in user_subs:
                if not _scope_matches(sub, event):
                    continue
                if not evaluate_conditions(_as_dict(sub.condition_config), view):
                    continue
                kind = (sub.target_kind or "").upper()
                if kind == "INBOX" and prefs.inbox_enabled:
                    targets.append(("INBOX", None, None, pref_quiet))
                elif kind == "WEBSOCKET" and prefs.websocket_enabled:
                    targets.append(("WEBSOCKET", None, None, pref_quiet))
                elif kind == "CHANNEL" and prefs.external_push_enabled:
                    channel = (
                        active_channels.get(int(sub.channel_id))
                        if sub.channel_id is not None
                        else None
                    )
                    if channel is not None and int(channel.user_id) == user_id:
                        targets.append(
                            (
                                "EXTERNAL",
                                int(channel.id),
                                _as_dict(channel.quiet_hours) or None,
                                pref_quiet,
                            )
                        )
        else:
            # 未显式配置：默认站内 + WebSocket 开箱即用（外部推送默认关闭）。
            if prefs.inbox_enabled:
                targets.append(("INBOX", None, None, pref_quiet))
            if prefs.websocket_enabled:
                targets.append(("WEBSOCKET", None, None, pref_quiet))

        for kind, channel_id, channel_quiet, quiet in targets:
            if in_quiet_hours(quiet, now=current) or in_quiet_hours(
                channel_quiet, now=current
            ):
                continue
            key = (user_id, kind, int(channel_id or 0))
            if key in seen:
                continue
            seen.add(key)
            if kind == "INBOX":
                delivery = NotificationDelivery(
                    event_id=event.id,
                    user_id=user_id,
                    delivery_kind="INBOX",
                    status="SENT",
                    sent_at=current,
                )
            elif kind == "WEBSOCKET":
                delivery = NotificationDelivery(
                    event_id=event.id,
                    user_id=user_id,
                    delivery_kind="WEBSOCKET",
                    status="PENDING",
                )
            else:
                delivery = NotificationDelivery(
                    event_id=event.id,
                    user_id=user_id,
                    delivery_kind="EXTERNAL",
                    channel_id=channel_id,
                    status="PENDING",
                    next_retry_at=current,
                )
            db.add(delivery)
            deliveries.append(delivery)

    event.dispatch_status = "DISPATCHED"
    await db.flush()
    return deliveries


__all__ = [
    "DEFAULT_BACKOFF_SECONDS",
    "MAX_ATTEMPTS",
    "in_quiet_hours",
    "match_event",
    "user_has_permission",
]
