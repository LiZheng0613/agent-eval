"""ARCH-007 扩展点 3：实时三层 RBAC ∩ 勾选矩阵 ∩ 条件规则匹配器。

投递展开前对每个目标用户实时重新计算项目 / 业务域 / 平台权限；用户被移出
项目、降权或禁用后立即停止推送（SEC-01），绝不使用缓存快照放行。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import and_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from agent_eval.core.logging import get_logger
from agent_eval.models.notification import (
    NotificationChannel,
    NotificationDelivery,
    NotificationEvent,
    NotificationPreference,
    NotificationSubscription,
)
from agent_eval.models.user import (
    SysPermission,
    SysRole,
    SysUser,
    sys_role_permission,
    sys_user_role,
)
from agent_eval.models.workspace import (
    DomainMember,
    Project,
    ProjectMember,
)
from agent_eval.services.notifications.catalog import NotificationEventDef, get_event_def
from agent_eval.services.notifications.conditions import evaluate_conditions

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


def _quiet_clock(
    config: dict[str, Any] | None, now: datetime | None
) -> tuple[datetime, Any | None]:
    """AUDIT-056：按可选 IANA ``timezone`` 解析用户免打扰时钟。

    非法时区安全回退到进程本地时钟；``now`` 为 naive 时按系统本地时间理解，
    为 aware 时统一换算到目标时区。
    """
    tz_name = str(_as_dict(config).get("timezone") or "").strip()
    tz = None
    if tz_name:
        try:
            from zoneinfo import ZoneInfo

            tz = ZoneInfo(tz_name)
        except Exception:
            tz = None
    if now is None:
        return (datetime.now(tz) if tz is not None else datetime.now()), tz
    if tz is None:
        return now, None
    aware = now if now.tzinfo is not None else now.astimezone()
    return aware.astimezone(tz), tz


def in_quiet_hours(config: dict[str, Any] | None, *, now: datetime | None = None) -> bool:
    """判断当前时间是否落入免打扰时段。

    支持 ``{"start": "22:00", "end": "08:00"}``（可跨天）、可选的
    ``{"enabled": false}`` 关闭开关与 ``{"timezone": "Asia/Shanghai"}``（IANA
    时区，非法时区回退本地时钟）；非法配置按不启用处理。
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
    current, _tz = _quiet_clock(cfg, now)
    minutes = current.hour * 60 + current.minute
    start_min = start_h * 60 + start_m
    end_min = end_h * 60 + end_m
    if start_min == end_min:
        return False
    if start_min < end_min:
        return start_min <= minutes < end_min
    return minutes >= start_min or minutes < end_min


def quiet_hours_end(config: dict[str, Any] | None, *, now: datetime | None = None) -> datetime | None:
    """AUDIT-028：当前处于免打扰时段时，返回免打扰结束的时刻；否则返回 ``None``。

    P2 修复：支持 ``end="24:00"``（等价于次日 00:00），避免 ``replace(hour=24)`` 抛
    ``ValueError`` 让外部推送在免打扰时段后永久卡住；非法结束时间按「不启用」处理。
    """
    if not in_quiet_hours(config, now=now):
        return None
    cfg = _as_dict(config)
    try:
        end_h, end_m = (int(item) for item in str(cfg.get("end")).strip().split(":", 1))
    except (TypeError, ValueError):
        return None
    current, tz = _quiet_clock(cfg, now)
    if end_h == 24 and end_m == 0:
        midnight = current.replace(hour=0, minute=0, second=0, microsecond=0)
        result = midnight + timedelta(days=1)
    elif not (0 <= end_h <= 23 and 0 <= end_m <= 59):
        return None
    else:
        end_today = current.replace(hour=end_h, minute=end_m, second=0, microsecond=0)
        # 跨天窗口（如 22:00→08:00）：当前时刻已过今日结束点则结束点在明日
        result = end_today if end_today > current else end_today + timedelta(days=1)
    if tz is not None and now is None:
        # 调度器按 naive DB 时间落库：带时区计算后折算回系统本地时间。
        return result.astimezone().replace(tzinfo=None)
    return result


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
    if not permission:
        return True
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
    if found is not None:
        return True
    if permission == "domain:asset_write":
        # ARCH-009 §6.1：同域 QA 项目的维护者（env:manage_shared + capability:write +
        # caliber:write）同样具备 domain:asset_write，必须纳入候选人与验权。
        rows = (
            await db.execute(
                select(SysRole.id, SysRole.code)
                .join(ProjectMember, ProjectMember.role_id == SysRole.id)
                .join(Project, Project.id == ProjectMember.project_id)
                .where(
                    ProjectMember.user_id == user_id,
                    Project.domain_id == domain_id,
                    Project.stage == "QA",
                    Project.is_active.is_(True),
                    SysRole.status == "ACTIVE",
                    SysRole.scope == "PROJECT",
                )
            )
        ).all()
        from agent_eval.core.asset_scope import _role_permission_codes

        for role_id, role_code in rows:
            perms = await _role_permission_codes(db, int(role_id), str(role_code))
            if {
                "env:manage_shared",
                "capability:write",
                "caliber:write",
            }.issubset(perms):
                return True
    return False


async def _has_project_permission(
    db: AsyncSession,
    user_id: int,
    project: Project,
    permission: str,
) -> bool:
    if not permission:
        # D5-01：与 _has_domain_permission 同口径——空权限表示「项目 / 域成员即可」，
        # 候选人阶段（_default_candidate_ids）正是按此展开的，验权阶段不得只剩管理员。
        return True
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


def effective_event_def(event: NotificationEvent) -> NotificationEventDef | None:
    """投递阶段复核权限时使用的「生效定义」。

    D5-01：``approval.withdrawn`` 在发射时按审批 kind 继承对应提交通知的投递作用域 /
    权限（P2-05），但该覆盖只存在于发射器局部变量，``notification_event`` 亦无作用域列。
    WS / 外部渠道投递阶段若直接按目录定义复核，会把合法接收人判死（DEAD）。这里依据
    事件 payload 中的 ``kind`` 用同一规则重推导，保证匹配与投递两阶段口径一致。
    """
    defn = get_event_def(event.event_type)
    if defn is None or event.event_type != "approval.withdrawn":
        return defn
    payload = event.payload_json if isinstance(event.payload_json, dict) else {}
    kind = str((payload or {}).get("kind") or "")
    if not kind:
        return defn
    from dataclasses import replace

    from agent_eval.services.approvals.service import _SUBMITTED_EVENT_BY_KIND

    submitted_event = _SUBMITTED_EVENT_BY_KIND.get(kind)
    submitted_def = get_event_def(submitted_event) if submitted_event else None
    if submitted_def is None:
        return defn
    return replace(
        defn,
        scope=submitted_def.scope,
        required_permission=submitted_def.required_permission,
    )


async def user_has_permission(
    db: AsyncSession,
    user_id: int,
    defn: NotificationEventDef,
    *,
    project_id: int | None,
    domain_id: int | None,
    owner_user_id: int | None = None,
) -> bool:
    """按事件作用域实时校验目标用户是否仍持有 ``required_permission``。

    P1-05：账号停用后成员关系 / 订阅关系仍可能残留，因此必须先做
    ``SysUser.status == "ACTIVE"`` 硬校验（角色状态在后续查询中同样要求 ACTIVE）。

    ANTI-P1-01：``USER`` 作用域事件（``approval.approved`` 等）只允许投递给事件
    归属人本人，绝不能因为其他用户订阅了 ``approval.*`` 就扩大接收面。
    """
    status = await db.scalar(select(SysUser.status).where(SysUser.id == int(user_id)))
    if str(status or "").upper() != "ACTIVE":
        return False
    scope = (defn.scope or "PROJECT").upper()
    if scope == "USER":
        return owner_user_id is not None and int(user_id) == int(owner_user_id)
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
    if scope == "USER":
        return set()
    if scope == "PLATFORM":
        # AUDIT-056：不再截断前 500 个活跃账号，改为按事件所需平台权限精准反查：
        # 内置 SYSTEM_ADMIN + 持有该平台权限的活跃用户（显式订阅用户由调用方并集补齐）。
        required = str(defn.required_permission or "").strip()
        conditions = [SysUser.status == "ACTIVE", SysRole.status == "ACTIVE"]
        if required:
            conditions.append(
                or_(
                    SysRole.code == "SYSTEM_ADMIN",
                    and_(
                        SysRole.scope == "PLATFORM",
                        SysPermission.code == required,
                    ),
                )
            )
        else:
            conditions.append(SysRole.code == "SYSTEM_ADMIN")
        stmt = (
            select(sys_user_role.c.user_id)
            .join(SysRole, SysRole.id == sys_user_role.c.role_id)
            .join(SysUser, SysUser.id == sys_user_role.c.user_id)
        )
        if required:
            stmt = stmt.outerjoin(
                sys_role_permission,
                sys_role_permission.c.role_id == SysRole.id,
            ).outerjoin(
                SysPermission,
                SysPermission.id == sys_role_permission.c.permission_id,
            )
        rows = await db.execute(stmt.where(*conditions).distinct())
        return {int(item) for item in rows.scalars().all()}
    if scope == "DOMAIN":
        if domain_id is None:
            return set()
        ids: set[int] = set()
        rows = await db.execute(
            select(DomainMember.user_id)
            .join(SysUser, SysUser.id == DomainMember.user_id)
            .where(
                DomainMember.domain_id == domain_id,
                SysUser.status == "ACTIVE",
            )
        )
        ids.update(int(item) for item in rows.scalars().all())
        # ARCH-009 §6.1：补齐同域 QA 项目维护者与全平台活跃超管
        qa_rows = await db.execute(
            select(ProjectMember.user_id)
            .join(SysUser, SysUser.id == ProjectMember.user_id)
            .join(Project, Project.id == ProjectMember.project_id)
            .where(
                Project.domain_id == domain_id,
                Project.stage == "QA",
                Project.is_active.is_(True),
                SysUser.status == "ACTIVE",
            )
        )
        ids.update(int(item) for item in qa_rows.scalars().all())
        admin_rows = await db.execute(
            select(sys_user_role.c.user_id)
            .join(SysRole, SysRole.id == sys_user_role.c.role_id)
            .join(SysUser, SysUser.id == sys_user_role.c.user_id)
            .where(
                SysRole.code == "SYSTEM_ADMIN",
                SysRole.status == "ACTIVE",
                SysUser.status == "ACTIVE",
            )
        )
        ids.update(int(item) for item in admin_rows.scalars().all())
        return ids
    if project_id is None:
        return set()
    ids: set[int] = set()
    rows = await db.execute(
        select(ProjectMember.user_id)
        .join(SysUser, SysUser.id == ProjectMember.user_id)
        .where(
            ProjectMember.project_id == project_id,
            SysUser.status == "ACTIVE",
        )
    )
    ids.update(int(item) for item in rows.scalars().all())
    project = await db.get(Project, project_id)
    if project is not None:
        rows = await db.execute(
            select(DomainMember.user_id)
            .join(SysUser, SysUser.id == DomainMember.user_id)
            .where(
                DomainMember.domain_id == project.domain_id,
                SysUser.status == "ACTIVE",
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


def _best_subscription(
    rows: list[NotificationSubscription], event: NotificationEvent
) -> NotificationSubscription | None:
    """同一投递目标内选择最匹配的订阅行：精确事件优先于 ``task.*`` 通配。

    只有事件编码与作用域同时命中的行才参与“显式订阅”判定；返回的行即使
    ``enabled=False`` 也会抑制默认开启（P1-03）。
    """
    best: NotificationSubscription | None = None
    best_score: tuple[int, int, int] = (-1, -1, -1)
    scope_ranks = {
        "PROJECT": 3,
        "OWN_ONLY": 3,
        "DOMAIN": 2,
        "ALL_ACCESSIBLE": 1,
    }
    for sub in rows:
        if not _event_type_matches(sub.event_type, event.event_type):
            continue
        if not _scope_matches(sub, event):
            continue
        exact = 1 if (sub.event_type or "").strip() == event.event_type else 0
        scope = (sub.scope_type or "ALL_ACCESSIBLE").strip().upper()
        scope_rank = scope_ranks.get(scope, 0)
        score = (exact, scope_rank, int(sub.id or 0))
        if score > best_score:
            best = sub
            best_score = score
    return best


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

    默认策略按 **用户** 独立判定（P1-02/P1-03 + R1-D08 显式订阅接管）：
    * 默认候选集与显式订阅用户取并集；
    * 只要某用户对当前事件存在**任意**显式订阅行（精确或通配、任意作用域 /
      投递目标），即视为该用户已接管该事件配置——仅按与当前作用域匹配的显式行
      投递，不再对未覆盖的作用域 / 目标回退默认开启；
    * 仅当该用户对当前事件完全没有显式订阅行，且事件定义允许默认开启
      （``default_inbox`` / ``default_websocket``，R1-A37）时才套用默认开箱策略。
    """
    current = now or datetime.now()
    view = _EventView(
        event_type=event.event_type,
        category=event.category,
        level=event.level,
        payload=_as_dict(event.payload_json),
    )

    # 加载全部活跃用户的订阅行（含 enabled=False），用于 per-user 显式退订判定。
    sub_rows = await db.execute(
        select(NotificationSubscription)
        .join(SysUser, SysUser.id == NotificationSubscription.user_id)
        .where(SysUser.status == "ACTIVE")
    )
    all_subs = list(sub_rows.scalars().all())
    matching_subs = [
        sub for sub in all_subs if _event_type_matches(sub.event_type, event.event_type)
    ]
    subs_by_user: dict[int, list[NotificationSubscription]] = {}
    for sub in matching_subs:
        subs_by_user.setdefault(int(sub.user_id), []).append(sub)

    # 默认候选集（按事件作用域内的活跃成员）+ 显式订阅用户 + owner/actor。
    # ANTI-P1-01：USER 作用域事件只投递给事件归属人本人；即使其他用户订阅了
    # ``approval.*`` 也不能进入候选集。
    scope = (defn.scope or "PROJECT").upper()
    if scope == "USER":
        owner = int(event.owner_user_id) if event.owner_user_id is not None else None
        candidates: set[int] = ({owner} & set(subs_by_user)) if owner is not None else set()
        if owner is not None:
            candidates.add(owner)
    else:
        candidates = set(subs_by_user)
        candidates |= await _default_candidate_ids(
            db, defn, project_id=event.project_id, domain_id=event.domain_id
        )
        if event.owner_user_id is not None:
            candidates.add(int(event.owner_user_id))
        if event.category == "PLATFORM" and event.actor_user_id is not None:
            candidates.add(int(event.actor_user_id))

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
    # P1-08：同一事件重复展开时按 (user_id, delivery_kind, channel_id) 幂等去重，
    # 已存在的投递绝不重复创建（上次进程在提交前中断留下的半成品也能安全续跑）。
    existing_rows = await db.execute(
        select(
            NotificationDelivery.user_id,
            NotificationDelivery.delivery_kind,
            NotificationDelivery.channel_id,
        ).where(NotificationDelivery.event_id == event.id)
    )
    existing: set[tuple[int, str, int]] = {
        (int(user_id), str(kind), int(channel_id or 0))
        for user_id, kind, channel_id in existing_rows.all()
    }

    def _add_delivery(
        user_id: int,
        kind: str,
        channel_id: int | None,
        *,
        quiet: bool,
    ) -> None:
        key = (user_id, kind, int(channel_id or 0))
        if key in seen or key in existing:
            return
        seen.add(key)
        existing.add(key)
        if kind == "INBOX":
            # 免打扰只抑制实时 / 外部打扰，站内信必须落库保留可追溯（P2-07）。
            delivery = NotificationDelivery(
                event_id=event.id,
                user_id=user_id,
                delivery_kind="INBOX",
                status="SENT",
                sent_at=current,
            )
        elif kind == "WEBSOCKET":
            if quiet:
                return
            delivery = NotificationDelivery(
                event_id=event.id,
                user_id=user_id,
                delivery_kind="WEBSOCKET",
                status="PENDING",
            )
        else:
            if quiet:
                delivery = NotificationDelivery(
                    event_id=event.id,
                    user_id=user_id,
                    delivery_kind="EXTERNAL",
                    channel_id=channel_id,
                    status="SKIPPED_QUIET",
                    error_message="免打扰时段已抑制外部推送",
                    next_retry_at=None,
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

    for user_id in sorted(candidates):
        if not await user_has_permission(
            db,
            user_id,
            defn,
            project_id=event.project_id,
            domain_id=event.domain_id,
            owner_user_id=event.owner_user_id,
        ):
            continue
        prefs, pref_quiet = await _preferences(db, user_id)
        user_subs = subs_by_user.get(user_id, [])
        # 仅统计站内目标（INBOX / WEBSOCKET）的显式订阅行；纯外部通道（CHANNEL）订阅
        # 不得意外关闭站内默认 INBOX + WEBSOCKET 通知。
        in_app_subs = [
            sub
            for sub in user_subs
            if (sub.target_kind or "").upper() in {"INBOX", "WEBSOCKET"}
        ]
        quiet = in_quiet_hours(pref_quiet, now=current)

        for kind in ("INBOX", "WEBSOCKET"):
            best = _best_subscription(
                [
                    sub
                    for sub in in_app_subs
                    if (sub.target_kind or "").upper() == kind
                ],
                event,
            )
            if best is not None:
                if not bool(best.enabled):
                    continue
                if not evaluate_conditions(_as_dict(best.condition_config), view):
                    continue
                if kind == "INBOX" and prefs.inbox_enabled:
                    _add_delivery(user_id, "INBOX", None, quiet=quiet)
                elif kind == "WEBSOCKET" and prefs.websocket_enabled:
                    _add_delivery(user_id, "WEBSOCKET", None, quiet=quiet)
                continue
            # R1-D08：用户对当前事件存在任意站内显式订阅行（INBOX/WEBSOCKET）即视为已接管
            # 站内配置，未覆盖的作用域/站内目标不回退默认；但纯外部 CHANNEL 订阅不影响站内默认。
            if in_app_subs:
                continue
            # R1-A37：完全没有显式订阅行时，按事件定义的事件级默认开关决定是否投递。
            if kind == "INBOX" and prefs.inbox_enabled and defn.default_inbox:
                _add_delivery(user_id, "INBOX", None, quiet=quiet)
            elif (
                kind == "WEBSOCKET"
                and prefs.websocket_enabled
                and defn.default_websocket
            ):
                _add_delivery(user_id, "WEBSOCKET", None, quiet=quiet)

        # 外部通道默认关闭：只有显式行才可能产生外部投递（enabled=False 严格抑制）。
        channel_ids = {
            int(sub.channel_id)
            for sub in user_subs
            if (sub.target_kind or "").upper() == "CHANNEL"
            and sub.channel_id is not None
            and _event_type_matches(sub.event_type, event.event_type)
            and _scope_matches(sub, event)
        }
        if not prefs.external_push_enabled:
            continue
        for channel_id in sorted(channel_ids):
            best = _best_subscription(
                [
                    sub
                    for sub in user_subs
                    if (sub.target_kind or "").upper() == "CHANNEL"
                    and sub.channel_id is not None
                    and int(sub.channel_id) == channel_id
                ],
                event,
            )
            if best is None or not bool(best.enabled):
                continue
            if not evaluate_conditions(_as_dict(best.condition_config), view):
                continue
            channel = active_channels.get(channel_id)
            if channel is None or int(channel.user_id) != user_id:
                continue
            channel_quiet = quiet or in_quiet_hours(
                _as_dict(channel.quiet_hours) or None, now=current
            )
            _add_delivery(user_id, "EXTERNAL", channel_id, quiet=channel_quiet)

    event.dispatch_status = "DISPATCHED"
    await db.flush()
    return deliveries


__all__ = [
    "DEFAULT_BACKOFF_SECONDS",
    "MAX_ATTEMPTS",
    "in_quiet_hours",
    "match_event",
    "quiet_hours_end",
    "user_has_permission",
]
