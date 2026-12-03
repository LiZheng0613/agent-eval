"""统一通知：从审计事件投影业务通知，过滤登录/退出等流水。"""

from __future__ import annotations

from sqlalchemy import and_, false, not_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from billing_qa.models.user import SysAuditLog
from billing_qa.schemas.notification import NotificationOut

_PLATFORM_ADMIN_ACTIONS = {
    "user.create",
    "user.update",
    "user.assign_roles",
    "user.reset_password",
    "user.unlock",
    "role.create",
    "role.update",
    "role.update_permissions",
    "role.delete",
}

_PROJECT_DOMAIN_ACTIONS = {
    "case_promotion:submitted",
    "case_promotion:approved",
    "case_promotion:changes_requested",
    "case_promotion:rejected",
    "case_promotion:tier_changed",
    "case_transfer:submitted",
    "case_transfer:approved",
    "case_transfer:changes_requested",
    "case_transfer:rejected",
    "case_transfer:candidate_submitted",
    "prompt:publish_domain",
    "prompt:publish_requested",
    "prompt:version_created",
    "asset:domain_created",
    "asset:domain_updated",
    "asset:domain_deleted",
}

_NOTIFICATION_ACTIONS = _PLATFORM_ADMIN_ACTIONS | _PROJECT_DOMAIN_ACTIONS


def _user_ref(row: SysAuditLog) -> str:
    detail = row.detail or {}
    username = detail.get("username")
    if isinstance(username, str) and username:
        return username
    return f"用户 #{row.resource_id}" if row.resource_id else "用户"


def _project(row: SysAuditLog) -> NotificationOut | None:
    action = row.action
    detail = row.detail or {}
    actor = row.actor_username
    resource_id = row.resource_id

    if action == "user.create":
        return NotificationOut(
            id=row.id,
            title="新建用户",
            message=f"{actor} 创建了 {_user_ref(row)}",
            level="success",
            actor=actor,
            resource=row.resource,
            resource_id=resource_id,
            created_at=row.created_at,
        )
    if action == "user.update":
        before = detail.get("before") if isinstance(detail.get("before"), dict) else {}
        after = detail.get("after") if isinstance(detail.get("after"), dict) else {}
        if before.get("status") == after.get("status"):
            return None
        return NotificationOut(
            id=row.id,
            title="账号状态变更",
            message=f"{actor} 将 {_user_ref(row)} 设为 {after.get('status', '新状态')}",
            level="info",
            actor=actor,
            resource=row.resource,
            resource_id=resource_id,
            created_at=row.created_at,
        )
    if action == "user.assign_roles":
        roles = detail.get("roles")
        role_text = "、".join(roles) if isinstance(roles, list) and roles else "未分配角色"
        return NotificationOut(
            id=row.id,
            title="角色变更",
            message=f"{actor} 调整了 {_user_ref(row)} 的角色：{role_text}",
            level="info",
            actor=actor,
            resource=row.resource,
            resource_id=resource_id,
            created_at=row.created_at,
        )
    if action == "user.reset_password":
        return NotificationOut(
            id=row.id,
            title="密码重置",
            message=f"{actor} 重置了 {_user_ref(row)} 的密码",
            level="info",
            actor=actor,
            resource=row.resource,
            resource_id=resource_id,
            created_at=row.created_at,
        )
    if action == "user.unlock":
        return NotificationOut(
            id=row.id,
            title="账号解锁",
            message=f"{actor} 解锁了 {_user_ref(row)}",
            level="success",
            actor=actor,
            resource=row.resource,
            resource_id=resource_id,
            created_at=row.created_at,
        )
    if action in {"role.create", "role.update", "role.delete"}:
        titles = {
            "role.create": "新建角色",
            "role.update": "角色更新",
            "role.delete": "角色删除",
        }
        return NotificationOut(
            id=row.id,
            title=titles[action],
            message=f"{actor} {titles[action]} #{resource_id or '-'}",
            level="success" if action == "role.create" else "info",
            actor=actor,
            resource=row.resource,
            resource_id=resource_id,
            created_at=row.created_at,
        )
    if action == "role.update_permissions":
        codes = detail.get("permissions")
        count = len(codes) if isinstance(codes, list) else 0
        return NotificationOut(
            id=row.id,
            title="权限变更",
            message=f"{actor} 更新了角色 #{resource_id or '-'} 的权限（{count} 项）",
            level="info",
            actor=actor,
            resource=row.resource,
            resource_id=resource_id,
            created_at=row.created_at,
        )
    if action.startswith("case_promotion:"):
        case_code = detail.get("source_case_code") or detail.get("target_case_code") or resource_id
        if action == "case_promotion:submitted":
            title = "收到用例晋级申请"
            message = f"{actor} 提交了用例 {case_code} 的晋级申请，等待评审"
            level = "info"
        elif action == "case_promotion:approved":
            title = "用例晋级已通过"
            message = f"{actor} 已批准用例 {case_code} 晋级"
            level = "success"
        elif action == "case_promotion:changes_requested":
            title = "用例晋级退回修改"
            message = f"{actor} 退回了用例 {case_code} 的晋级申请"
            level = "warning"
        elif action == "case_promotion:rejected":
            title = "用例晋级被拒绝"
            message = f"{actor} 拒绝了用例 {case_code} 的晋级申请"
            level = "error"
        else:
            title = "用例层级变更"
            target_tier = detail.get("to")
            tier_text = "黄金集" if target_tier == "QA_GOLDEN" else "基准集"
            message = f"{actor} 将用例 {case_code} 标记为{tier_text}"
            level = "info"
        return NotificationOut(
            id=row.id,
            title=title,
            message=message,
            level=level,
            actor=actor,
            resource=row.resource,
            resource_id=resource_id,
            created_at=row.created_at,
        )
    if action.startswith("case_transfer:"):
        case_code = detail.get("source_case_code") or detail.get("target_case_code") or resource_id
        titles = {
            "case_transfer:submitted": ("收到测试下发用例", "info"),
            "case_transfer:candidate_submitted": ("收到测试坏例转交", "info"),
            "case_transfer:approved": ("测试下发用例已接收", "success"),
            "case_transfer:changes_requested": ("测试下发用例被退回", "warning"),
            "case_transfer:rejected": ("测试下发用例被拒绝", "error"),
        }
        title, level = titles.get(action, ("用例流转更新", "info"))
        return NotificationOut(
            id=row.id,
            title=title,
            message=f"{actor} 处理了用例 {case_code} 的流转",
            level=level,
            actor=actor,
            resource=row.resource,
            resource_id=resource_id,
            created_at=row.created_at,
        )
    if action == "prompt:version_created":
        return NotificationOut(
            id=row.id,
            title="Prompt 新版本已发布",
            message=(
                f"{actor} 发布了 Prompt "
                f"{detail.get('code') or resource_id} v{detail.get('version', 1)}"
            ),
            level="info",
            actor=actor,
            resource=row.resource,
            resource_id=resource_id,
            created_at=row.created_at,
        )
    if action == "prompt:publish_domain":
        return NotificationOut(
            id=row.id,
            title="业务域共享 Prompt 已更新",
            message=f"{actor} 发布了业务域共享 Prompt {detail.get('target_code') or resource_id} v{detail.get('target_version', 1)}",
            level="info",
            actor=actor,
            resource=row.resource,
            resource_id=resource_id,
            created_at=row.created_at,
        )
    if action == "prompt:publish_requested":
        return NotificationOut(
            id=row.id,
            title="开发请求采纳 Prompt",
            message=f"{actor} 请求将 Prompt {detail.get('code') or resource_id} 采纳发布至业务域共享",
            level="info",
            actor=actor,
            resource=row.resource,
            resource_id=resource_id,
            created_at=row.created_at,
        )
    if action.startswith("asset:domain_"):
        return NotificationOut(
            id=row.id,
            title="业务域共享资产变更",
            message=f"{actor} 变更了业务域共享资产 #{resource_id}",
            level="info",
            actor=actor,
            resource=row.resource,
            resource_id=resource_id,
            created_at=row.created_at,
        )
    return None


async def list_notifications(
    db: AsyncSession,
    limit: int = 5,
    project_id: int | None = None,
    domain_id: int | None = None,
    include_platform: bool = False,
) -> list[NotificationOut]:
    conditions = [
        not_(SysAuditLog.action.like("auth.%")),
        SysAuditLog.action.in_(
            sorted(_NOTIFICATION_ACTIONS if include_platform else _PROJECT_DOMAIN_ACTIONS)
        ),
    ]
    visibility = []
    if project_id is not None:
        visibility.append(SysAuditLog.project_id == project_id)
    if domain_id is not None:
        visibility.append(SysAuditLog.domain_id == domain_id)
    if include_platform:
        # 仅在平台视角才合并全平台账号/角色管理事件。
        visibility.append(
            and_(
                SysAuditLog.project_id.is_(None),
                SysAuditLog.domain_id.is_(None),
            )
        )
    conditions.append(or_(*visibility) if visibility else false())
    rows = (
        await db.execute(
            select(SysAuditLog)
            .where(*conditions)
            .order_by(SysAuditLog.created_at.desc(), SysAuditLog.id.desc())
            .limit(max(limit * 6, 30))
        )
    ).scalars().all()

    items: list[NotificationOut] = []
    for row in rows:
        item = _project(row)
        if item is not None:
            items.append(item)
        if len(items) >= limit:
            break
    return items
