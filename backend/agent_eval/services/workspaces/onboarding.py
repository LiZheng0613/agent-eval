"""工作空间入驻引导领域服务（ARCH-001 §6.2 / §6.3 / §9.3）。

统一承载：邀请码签发与原子核销、业务域成员管理、加入/晋升申请与审批、
新业务域注册申请与原子建域，以及成员变更后的令牌同步吊销。
所有写入均使用 SQLAlchemy ORM 参数化查询；邀请码库内仅存 SHA-256 哈希。
"""

from __future__ import annotations

import hashlib
import secrets
import string
from datetime import datetime
from typing import Any

from fastapi import HTTPException
from sqlalchemy import and_, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from agent_eval.core.audit import write_audit
from agent_eval.core.authz import is_platform_admin
from agent_eval.core.cache import read_cache
from agent_eval.core.config import settings
from agent_eval.core.context import CurrentUser, project_context
from agent_eval.core.exceptions import (
    AppError,
    ConflictError,
    ForbiddenError,
    NotFoundError,
    ValidationError,
)
from agent_eval.core.permissions import SYSTEM_ADMIN_CODE
from agent_eval.core.project_scope import compute_project_permissions
from agent_eval.core.rbac_hierarchy import (
    can_manage_domain_member,
    count_domain_owners,
    is_domain_role_grantable,
    is_project_role_grantable,
)
from agent_eval.core.search import keyword_condition
from agent_eval.db.base import now
from agent_eval.db.session import SessionLocal, temporary_bypass_rls
from agent_eval.models.approval import ApprovalRequest
from agent_eval.models.enums import ApprovalKind, ApprovalStatus
from agent_eval.models.user import SysRole, SysUser, sys_user_role
from agent_eval.models.workspace import (
    AgentDomain,
    DomainMember,
    Project,
    ProjectInvite,
    ProjectMember,
    SysApiToken,
)

INVITE_ALPHABET = "".join(ch for ch in string.ascii_uppercase + string.digits if ch not in "O0I1L")


# --------------------------------------------------------------------------- #
# 通用辅助
# --------------------------------------------------------------------------- #
def mask_email(email: str | None) -> str | None:
    """候选人邮箱脱敏：``a***@xx.com``。"""
    if not email or "@" not in email:
        return email or None
    local, _, domain = email.partition("@")
    head = local[:1]
    return f"{head}***@{domain}"


def generate_invite_code() -> str:
    return "".join(secrets.choice(INVITE_ALPHABET) for _ in range(10))


def hash_invite_code(raw_code: str) -> str:
    return hashlib.sha256(raw_code.strip().upper().encode("utf-8")).hexdigest()


async def lock_user_rows_for_update(db: AsyncSession, *user_ids: int) -> None:
    """A1-06：按 ``SysUser.id`` 升序统一预锁用户行，消除全局加锁顺序反转。"""
    ids = sorted({int(uid) for uid in user_ids if uid is not None})
    if not ids:
        return
    await db.execute(
        select(SysUser.id)
        .where(SysUser.id.in_(ids))
        .order_by(SysUser.id.asc())
        .with_for_update()
    )


async def lock_domain_row_for_update(db: AsyncSession, domain_id: int) -> None:
    """A1-06：锁定业务域父行（全局顺序：SysUser → Domain/Project）。"""
    await db.execute(
        select(AgentDomain.id)
        .where(AgentDomain.id == int(domain_id))
        .order_by(AgentDomain.id.asc())
        .with_for_update()
    )


async def lock_project_row_for_update(db: AsyncSession, project_id: int) -> None:
    """A1-06：锁定项目父行（全局顺序：SysUser → Domain/Project）。"""
    await db.execute(
        select(Project.id)
        .where(Project.id == int(project_id))
        .order_by(Project.id.asc())
        .with_for_update()
    )


async def accessible_project_ids_for_user(db: AsyncSession, user_id: int) -> set[int]:
    """用户当前可访问的全部项目 ID（直属 ∪ 域派生且派生角色非空）。"""
    direct = set(
        (
            await db.execute(
                select(ProjectMember.project_id)
                .join(SysRole, SysRole.id == ProjectMember.role_id)
                .where(
                    ProjectMember.user_id == user_id,
                    SysRole.status == "ACTIVE",
                    SysRole.scope == "PROJECT",
                )
            )
        ).scalars().all()
    )
    domain_rows = (
        await db.execute(
            select(DomainMember.domain_id, SysRole.dev_role_id, SysRole.qa_role_id)
            .join(SysRole, SysRole.id == DomainMember.role_id)
            .where(
                DomainMember.user_id == user_id,
                SysRole.status == "ACTIVE",
                SysRole.scope == "DOMAIN",
            )
        )
    ).all()
    # 派生出的 PROJECT 角色本身也必须是 ACTIVE（禁用态派生角色不带来任何项目访问权）
    candidate_role_ids = {
        int(rid)
        for _did, dev_role_id, qa_role_id in domain_rows
        for rid in (dev_role_id, qa_role_id)
        if rid is not None
    }
    active_derived_ids: set[int] = set()
    if candidate_role_ids:
        active_derived_ids = set(
            (
                await db.execute(
                    select(SysRole.id).where(
                        SysRole.id.in_(candidate_role_ids),
                        SysRole.status == "ACTIVE",
                        SysRole.scope == "PROJECT",
                    )
                )
            ).scalars().all()
        )
    derived: set[int] = set()
    for domain_id, dev_role_id, qa_role_id in domain_rows:
        stage_condition = []
        if dev_role_id is not None and int(dev_role_id) in active_derived_ids:
            stage_condition.append(Project.stage == "DEV")
        if qa_role_id is not None and int(qa_role_id) in active_derived_ids:
            stage_condition.append(Project.stage == "QA")
        if not stage_condition:
            continue
        ids = (
            await db.execute(
                select(Project.id).where(
                    Project.domain_id == domain_id,
                    Project.is_active.is_(True),
                    or_(*stage_condition) if len(stage_condition) > 1 else stage_condition[0],
                )
            )
        ).scalars().all()
        derived.update(int(item) for item in ids)
    return direct | derived


async def token_eligible_project_ids_for_user(
    db: AsyncSession, user_id: int, candidates: set[int]
) -> set[int]:
    """返回用户当前在其中具备令牌使用资格（``project:tokens:self`` / ``project:tokens:manage``）的项目。"""
    from agent_eval.core.project_scope import (
        _has_token_eligibility,
        _role_permissions,
        domain_derived_role_ids,
    )

    eligible: set[int] = set()
    for pid in candidates:
        project = await db.get(Project, int(pid))
        if project is None or not project.is_active:
            continue
        perm_sets: list[frozenset[str]] = []
        direct = (
            await db.execute(
                select(SysRole.id, SysRole.code)
                .join(ProjectMember, ProjectMember.role_id == SysRole.id)
                .where(
                    ProjectMember.project_id == project.id,
                    ProjectMember.user_id == user_id,
                    SysRole.status == "ACTIVE",
                    SysRole.scope == "PROJECT",
                )
            )
        ).first()
        if direct is not None:
            perm_sets.append(await _role_permissions(db, int(direct[0]), str(direct[1])))
        for rid in await domain_derived_role_ids(db, user_id, project.domain_id, project.stage):
            role = await db.get(SysRole, int(rid))
            # A-02：防御性过滤禁用或非 PROJECT 作用域的派生角色。
            if (
                role is None
                or role.status != "ACTIVE"
                or role.scope != "PROJECT"
            ):
                continue
            perm_sets.append(await _role_permissions(db, int(rid), str(role.code)))
        if _has_token_eligibility(perm_sets):
            eligible.add(int(pid))
    return eligible


def active_system_admin_user_ids_subquery():
    """活跃 SYSTEM_ADMIN 账号 user_id 子查询，用于成员列表与候选搜索统一隐藏平台超管。"""
    return (
        select(sys_user_role.c.user_id)
        .join(SysRole, SysRole.id == sys_user_role.c.role_id)
        .where(
            SysRole.code == SYSTEM_ADMIN_CODE,
            SysRole.scope == "PLATFORM",
            SysRole.status == "ACTIVE",
        )
    )


async def is_active_system_admin(db: AsyncSession, user_id: int) -> bool:
    """判断用户当前是否持有活跃 SYSTEM_ADMIN 平台角色。"""
    return bool(
        (
            await db.execute(
                select(SysRole.id)
                .join(sys_user_role, sys_user_role.c.role_id == SysRole.id)
                .where(
                    sys_user_role.c.user_id == user_id,
                    SysRole.code == SYSTEM_ADMIN_CODE,
                    SysRole.scope == "PLATFORM",
                    SysRole.status == "ACTIVE",
                )
            )
        ).first()
    )


async def sync_tokens_after_membership_change(
    db: AsyncSession, user_id: int, *, reason: str
) -> list[int]:
    """成员被移出 / 降权后：吊销失去资格项目的 PROJECT 令牌，收敛 USER 令牌白名单。

    返回本次吊销的令牌 ID 列表；升权场景（可访问集合扩大）不会有任何吊销。
    """
    # R2-01：本会话 autoflush=False，资格查询前必须先 flush 待写成员/角色变更。
    await db.flush()
    if await is_active_system_admin(db, user_id):
        # 活跃平台超管对全部活跃业务域下的活跃项目天然具备访问与令牌资格，
        # 避免成员关系调整时误吊销其无需显式成员关系即可签发的 PROJECT / USER PAT。
        active_projects = set(
            int(pid)
            for pid in (
                await db.execute(
                    select(Project.id)
                    .join(AgentDomain, AgentDomain.id == Project.domain_id)
                    .where(AgentDomain.is_active.is_(True), Project.is_active.is_(True))
                )
            )
            .scalars()
            .all()
        )
        accessible = active_projects
        eligible = active_projects
    else:
        accessible = await accessible_project_ids_for_user(db, user_id)
        eligible = await token_eligible_project_ids_for_user(db, user_id, set(accessible))
    tokens = (
        await db.execute(
            select(SysApiToken)
            .where(
                SysApiToken.user_id == user_id,
                SysApiToken.revoked_at.is_(None),
            )
            .order_by(SysApiToken.id.asc())
            .with_for_update()
        )
    ).scalars().all()
    revoked: list[int] = []
    stamp = now()
    for token in tokens:
        scope_type = (token.scope_type or "PROJECT").upper()
        if scope_type == "GLOBAL":
            continue
        if scope_type == "PROJECT":
            if token.project_id is not None and (
                int(token.project_id) not in accessible or int(token.project_id) not in eligible
            ):
                token.revoked_at = stamp
                revoked.append(int(token.id))
            continue
        # USER：白名单非空时剔除已失去资格的项目；白名单清空则整令牌吊销
        raw = token.allowed_project_ids
        if isinstance(raw, list) and raw:
            kept = [int(item) for item in raw if int(item) in eligible]
            if not kept:
                token.revoked_at = stamp
                revoked.append(int(token.id))
            elif len(kept) != len(raw):
                token.allowed_project_ids = kept
    if revoked:
        write_audit(
            db,
            project_id=None,
            user=None,
            actor_id=user_id,
            actor_username="system",
            action="token.revoked_membership_change",
            resource="sys_api_token",
            resource_id=",".join(str(item) for item in revoked)[:64],
            detail={"reason": reason, "count": len(revoked)},
        )
    return revoked


async def _active_role(db: AsyncSession, role_id: int, *, scope: str) -> SysRole:
    role = (
        await db.execute(
            select(SysRole)
            .where(SysRole.id == int(role_id))
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    if role is None or role.scope != scope or role.status != "ACTIVE":
        raise ValidationError(f"角色不存在、已禁用或不属于 {scope} 作用域")
    return role


async def _active_domain(db: AsyncSession, domain_id: int) -> AgentDomain:
    domain = (
        await db.execute(
            select(AgentDomain)
            .where(AgentDomain.id == int(domain_id))
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    if domain is None or not domain.is_active:
        raise NotFoundError("业务域不存在或已停用")
    return domain


async def _active_project(db: AsyncSession, project_id: int) -> Project:
    project = await db.get(Project, project_id)
    if project is None or not project.is_active:
        raise NotFoundError("项目不存在或已停用")
    return project


# --------------------------------------------------------------------------- #
# 邀请码
# --------------------------------------------------------------------------- #
async def create_invite(
    db: AsyncSession,
    *,
    target_type: str,
    role_id: int,
    actor: CurrentUser,
    project_id: int | None = None,
    domain_id: int | None = None,
    label: str | None = None,
    max_uses: int = 1,
    expires_at: datetime | None = None,
) -> tuple[ProjectInvite, str]:
    if (target_type == "PROJECT") == (project_id is None):
        raise ValidationError("项目邀请码必须指定 project_id，领域邀请码不能指定 project_id")
    if (target_type == "DOMAIN") == (domain_id is None):
        raise ValidationError("领域邀请码必须指定 domain_id，项目邀请码不能指定 domain_id")
    if max_uses < 1 or max_uses > 1000:
        raise ValidationError("max_uses 必须在 1–1000 之间")
    if expires_at is not None and expires_at <= now():
        raise ValidationError("过期时间必须晚于当前时间")
    scope = "PROJECT" if target_type == "PROJECT" else "DOMAIN"
    role = await _active_role(db, role_id, scope=scope)
    if target_type == "PROJECT":
        await _active_project(db, int(project_id))
    else:
        domain = await _active_domain(db, int(domain_id))
        # 邀请码即「免审批授权」：签发的领域角色（含派生项目角色）不得超出签发人自身权限
        await _assert_grantable_domain_role(db, actor, domain.id, role)
    raw = generate_invite_code()
    invite = ProjectInvite(
        target_type=target_type,
        project_id=project_id,
        domain_id=domain_id,
        role_id=role.id,
        label=(label or None)[:128] if label else None,
        code_prefix=raw[:4],
        code_hash=hash_invite_code(raw),
        max_uses=max_uses,
        used_count=0,
        expires_at=expires_at,
        created_by=actor.id or None,
    )
    db.add(invite)
    write_audit(
        db,
        project_id=project_id,
        domain_id=domain_id,
        user=actor,
        action="invite.create",
        resource="project_invite",
        resource_id=None,
        detail={"target_type": target_type, "role": role.code, "max_uses": max_uses},
    )
    await db.flush()
    await db.commit()
    return invite, raw


def invite_out(invite: ProjectInvite, role_code: str | None = None) -> dict[str, Any]:
    return {
        "id": invite.id,
        "target_type": invite.target_type,
        "project_id": invite.project_id,
        "domain_id": invite.domain_id,
        "role_id": invite.role_id,
        "role_code": role_code,
        "label": invite.label,
        "code_prefix": invite.code_prefix,
        "max_uses": invite.max_uses,
        "used_count": invite.used_count,
        "expires_at": invite.expires_at,
        "revoked_at": invite.revoked_at,
        "created_at": invite.created_at,
    }


async def list_invites(
    db: AsyncSession, *, target_type: str, project_id: int | None = None, domain_id: int | None = None
) -> list[dict[str, Any]]:
    conditions = [ProjectInvite.target_type == target_type]
    if target_type == "PROJECT":
        conditions.append(ProjectInvite.project_id == project_id)
    else:
        conditions.append(ProjectInvite.domain_id == domain_id)
    rows = (
        await db.execute(
            select(ProjectInvite, SysRole.code)
            .join(SysRole, SysRole.id == ProjectInvite.role_id)
            .where(*conditions)
            .order_by(ProjectInvite.id.desc())
        )
    ).all()
    return [invite_out(invite, code) for invite, code in rows]


async def revoke_invite(
    db: AsyncSession, *, invite_id: int, actor: CurrentUser, target_type: str
) -> None:
    invite = await db.get(ProjectInvite, invite_id)
    if invite is None or invite.target_type != target_type or invite.revoked_at is not None:
        raise NotFoundError("邀请码不存在或已吊销")
    invite.revoked_at = now()
    write_audit(
        db,
        project_id=invite.project_id,
        domain_id=invite.domain_id,
        user=actor,
        action="invite.revoke",
        resource="project_invite",
        resource_id=invite.id,
    )
    await db.commit()


async def revoke_invites_created_by(
    db: AsyncSession,
    *,
    user_id: int,
    project_id: int | None = None,
    domain_id: int | None = None,
    reason: str = "membership_changed",
    all_scopes: bool = False,
) -> int:
    """AUDIT-044：成员被移出 / 降级时，同事务吊销其在该项目 / 域签发的未失效邀请码。

    邀请码是「免审批授权」，签发者失去权限后邀请码必须立即失效，不能继续按旧
    权限授予 OWNER 等角色。返回本次吊销数量。

    R2-D03：``all_scopes=True`` 时吊销该用户签发的全部未失效邀请码（用户进入
    DISABLED / LOCKED 等非 ACTIVE 状态时的安全撤回），不再要求 project/domain。
    """
    if not all_scopes and project_id is None and domain_id is None:
        return 0
    conditions = [
        ProjectInvite.created_by == int(user_id),
        ProjectInvite.revoked_at.is_(None),
    ]
    if not all_scopes and project_id is not None:
        conditions.extend(
            [
                ProjectInvite.target_type == "PROJECT",
                ProjectInvite.project_id == int(project_id),
            ]
        )
    elif not all_scopes:
        # R3-A04：域角色降权/移除同步吊销该用户在该域下属所有项目上签发的 PROJECT 邀请码。
        domain_project_ids = select(Project.id).where(Project.domain_id == int(domain_id))
        conditions.append(
            or_(
                and_(
                    ProjectInvite.target_type == "DOMAIN",
                    ProjectInvite.domain_id == int(domain_id),
                ),
                and_(
                    ProjectInvite.target_type == "PROJECT",
                    ProjectInvite.project_id.in_(domain_project_ids),
                ),
            )
        )
    rows = (
        await db.execute(
            select(ProjectInvite)
            .where(*conditions)
            .order_by(ProjectInvite.id.asc())
            .with_for_update()
        )
    ).scalars().all()
    revoked = 0
    stamp = now()
    for invite in rows:
        invite.revoked_at = stamp
        revoked += 1
    if revoked:
        write_audit(
            db,
            project_id=project_id,
            domain_id=domain_id,
            user=None,
            action=(
                "invite.revoke_by_user_status"
                if all_scopes
                else "invite.revoke_by_membership_change"
            ),
            resource="project_invite",
            resource_id=None,
            detail={"created_by": int(user_id), "count": revoked, "reason": reason},
        )
    return revoked


async def domain_role_permission_snapshot(
    db: AsyncSession, role: SysRole | None
) -> frozenset[str]:
    """R2-A07 / R2-D02：域角色及其派生 DEV/QA 项目角色的有效权限快照。

    派生阶段权限以 ``DEV:`` / ``QA:`` 前缀区分，避免仅交换派生阶段却并集相同
    的变更被误判为“无权限缩减”。
    """
    if role is None or role.status != "ACTIVE":
        return frozenset()
    from agent_eval.core.project_scope import _role_permissions

    perms = set(await _role_permissions(db, int(role.id), str(role.code)))
    for stage, derived_id in (("DEV", role.dev_role_id), ("QA", role.qa_role_id)):
        if derived_id is None:
            continue
        derived = await db.get(SysRole, int(derived_id))
        if derived is None or derived.status != "ACTIVE" or derived.scope != "PROJECT":
            continue
        stage_perms = await _role_permissions(db, int(derived.id), str(derived.code))
        perms.update(f"{stage}:{code}" for code in stage_perms)
    return frozenset(perms)


async def revoke_all_user_credentials(
    db: AsyncSession,
    *,
    user_id: int,
    reason: str,
    actor: CurrentUser | None = None,
) -> dict[str, int]:
    """R2-A03 / R2-D03：用户进入非 ACTIVE 状态时同事务永久吊销全部 PAT 与历史邀请码。

    重新启用账号不会复活已吊销凭据；调用方负责在同一事务递增 ``token_version`` 并提交。
    """
    # A1-06：全局加锁顺序先用户行，再 Token(ORDER BY id)，最后 Invite(ORDER BY id)。
    await lock_user_rows_for_update(db, int(user_id))
    tokens = (
        await db.execute(
            select(SysApiToken)
            .where(
                SysApiToken.user_id == int(user_id),
                SysApiToken.revoked_at.is_(None),
            )
            .order_by(SysApiToken.id.asc())
            .with_for_update()
        )
    ).scalars().all()
    stamp = now()
    for token in tokens:
        token.revoked_at = stamp
    if tokens:
        ids = ",".join(str(int(token.id)) for token in tokens)
        write_audit(
            db,
            project_id=None,
            user=actor,
            actor_id=None if actor is not None else int(user_id),
            actor_username=None if actor is not None else "system",
            action="token.revoked_user_status",
            resource="sys_api_token",
            resource_id=ids[:64],
            detail={
                "user_id": int(user_id),
                "reason": reason,
                "count": len(tokens),
            },
        )
    revoked_invites = await revoke_invites_created_by(
        db, user_id=int(user_id), reason=reason, all_scopes=True
    )
    return {
        "revoked_tokens": len(tokens),
        "revoked_invites": revoked_invites,
    }


async def _stale_inflight_approvals(
    db: AsyncSession,
    *,
    conditions: list[Any],
    actor: CurrentUser | None,
    reason: str,
    message: str,
) -> int:
    rows = (
        await db.execute(
            select(ApprovalRequest)
            .where(
                ApprovalRequest.status.in_(
                    [
                        ApprovalStatus.PENDING.value,
                        ApprovalStatus.CHANGES_REQUESTED.value,
                    ]
                ),
                *conditions,
            )
            .order_by(ApprovalRequest.id)
            .with_for_update()
        )
    ).scalars().all()
    stamp = now()
    reviewer_name = actor.username if actor is not None else "system"
    reviewer_id = actor.id if actor is not None else None
    for row in rows:
        row.status = ApprovalStatus.STALE.value
        row.reviewer_id = reviewer_id
        row.reviewer_name = reviewer_name
        row.reviewed_at = stamp
        row.review_comment = message
        row.last_error = None
        write_audit(
            db,
            project_id=row.target_project_id or row.source_project_id,
            domain_id=row.target_domain_id or row.source_domain_id,
            user=actor,
            actor_username=None if actor is not None else "system",
            action="approval.stale",
            resource="approval_request",
            resource_id=int(row.id),
            detail={
                "kind": row.kind,
                "approval_id": int(row.id),
                "auto_stale": True,
                "reason": reason,
            },
        )
    return len(rows)


async def _trim_user_tokens_for_deactivated_projects(
    db: AsyncSession,
    deactivated_project_ids: set[int],
    *,
    stamp: datetime,
) -> tuple[int, int]:
    """停用项目/业务域时同步收敛 USER 级 PAT 的 allowed_project_ids；清空则吊销。"""
    if not deactivated_project_ids:
        return 0, 0
    user_tokens = (
        await db.execute(
            select(SysApiToken)
            .where(
                SysApiToken.scope_type == "USER",
                SysApiToken.revoked_at.is_(None),
            )
            .order_by(SysApiToken.id.asc())
            .with_for_update()
        )
    ).scalars().all()
    trimmed = 0
    revoked = 0
    for token in user_tokens:
        raw_allowed = token.allowed_project_ids
        if not raw_allowed:
            continue
        allowed = [int(item) for item in raw_allowed]
        remaining = [item for item in allowed if item not in deactivated_project_ids]
        if len(remaining) == len(allowed):
            continue
        token.allowed_project_ids = remaining
        if remaining:
            trimmed += 1
        else:
            token.revoked_at = stamp
            revoked += 1
    return trimmed, revoked


async def cascade_project_deactivated(
    db: AsyncSession,
    *,
    project_id: int,
    actor: CurrentUser | None = None,
    reason: str = "project_deactivated",
) -> dict[str, int]:
    """R2-D03：项目停用时同事务吊销范围 PROJECT PAT 与有效邀请码，并 STALE 在途审批。"""
    pid = int(project_id)
    async with temporary_bypass_rls(db):
        # A1-06：先锁定作用域父行 Project，再按 Token → Invite → Approval 顺序加锁。
        await lock_project_row_for_update(db, pid)
        tokens = (
            await db.execute(
                select(SysApiToken)
                .where(
                    SysApiToken.project_id == pid,
                    SysApiToken.scope_type == "PROJECT",
                    SysApiToken.revoked_at.is_(None),
                )
                .order_by(SysApiToken.id.asc())
                .with_for_update()
            )
        ).scalars().all()
        stamp = now()
        for token in tokens:
            token.revoked_at = stamp
        trimmed_user_tokens, revoked_user_tokens = (
            await _trim_user_tokens_for_deactivated_projects(
                db, {pid}, stamp=stamp
            )
        )
        invites = (
            await db.execute(
                select(ProjectInvite)
                .where(
                    ProjectInvite.target_type == "PROJECT",
                    ProjectInvite.project_id == pid,
                    ProjectInvite.revoked_at.is_(None),
                )
                .order_by(ProjectInvite.id.asc())
                .with_for_update()
            )
        ).scalars().all()
        for invite in invites:
            invite.revoked_at = stamp
        staled = await _stale_inflight_approvals(
            db,
            conditions=[
                or_(
                    ApprovalRequest.target_project_id == pid,
                    ApprovalRequest.source_project_id == pid,
                )
            ],
            actor=actor,
            reason=reason,
            message="项目已停用，在途审批自动失效",
        )
        if tokens:
            write_audit(
                db,
                project_id=pid,
                user=actor,
                actor_username=None if actor is not None else "system",
                action="token.revoked_scope_deactivated",
                resource="sys_api_token",
                resource_id=",".join(str(int(token.id)) for token in tokens)[:64],
                detail={
                    "project_id": pid,
                    "reason": reason,
                    "count": len(tokens),
                },
            )
        if invites:
            write_audit(
                db,
                project_id=pid,
                user=actor,
                actor_username=None if actor is not None else "system",
                action="invite.revoke_scope_deactivated",
                resource="project_invite",
                resource_id=None,
                detail={
                    "project_id": pid,
                    "reason": reason,
                    "count": len(invites),
                },
            )
        if tokens or invites or staled or trimmed_user_tokens or revoked_user_tokens:
            await db.flush()
    return {
        "revoked_tokens": len(tokens) + revoked_user_tokens,
        "trimmed_tokens": trimmed_user_tokens,
        "revoked_invites": len(invites),
        "staled_approvals": staled,
    }


async def cascade_domain_deactivated(
    db: AsyncSession,
    *,
    domain_id: int,
    actor: CurrentUser | None = None,
    reason: str = "domain_deactivated",
) -> dict[str, int]:
    """R2-D03：业务域停用时同事务吊销域内 PROJECT PAT / 邀请码，并 STALE 在途审批。"""
    did = int(domain_id)
    async with temporary_bypass_rls(db):
        # A1-06：先锁定 Domain / Project 父行，再按 Token → Invite → Approval 顺序加锁。
        await lock_domain_row_for_update(db, did)
        project_ids = [
            int(item)
            for item in (
                await db.execute(
                    select(Project.id)
                    .where(Project.domain_id == did)
                    .order_by(Project.id.asc())
                    .with_for_update()
                )
            )
            .scalars()
            .all()
        ]
        if project_ids:
            token_stmt = (
                select(SysApiToken)
                .where(
                    SysApiToken.scope_type == "PROJECT",
                    SysApiToken.revoked_at.is_(None),
                    SysApiToken.project_id.in_(project_ids),
                )
                .order_by(SysApiToken.id.asc())
                .with_for_update()
            )
            tokens = (await db.execute(token_stmt)).scalars().all()
        else:
            # SR-04：域下 0 个项目时不得退化为 project_id IS NULL 误吊销无关令牌。
            tokens = []
        stamp = now()
        for token in tokens:
            token.revoked_at = stamp
        trimmed_user_tokens, revoked_user_tokens = (
            await _trim_user_tokens_for_deactivated_projects(
                db, set(project_ids), stamp=stamp
            )
        )
        invite_conditions: list[Any] = [
            and_(
                ProjectInvite.target_type == "DOMAIN",
                ProjectInvite.domain_id == did,
            )
        ]
        if project_ids:
            invite_conditions.append(
                and_(
                    ProjectInvite.target_type == "PROJECT",
                    ProjectInvite.project_id.in_(project_ids),
                )
            )
        invites = (
            await db.execute(
                select(ProjectInvite)
                .where(
                    ProjectInvite.revoked_at.is_(None),
                    or_(*invite_conditions),
                )
                .order_by(ProjectInvite.id.asc())
                .with_for_update()
            )
        ).scalars().all()
        for invite in invites:
            invite.revoked_at = stamp
        approval_conditions: list[Any] = [
            ApprovalRequest.target_domain_id == did,
            ApprovalRequest.source_domain_id == did,
        ]
        if project_ids:
            approval_conditions.extend(
                [
                    ApprovalRequest.target_project_id.in_(project_ids),
                    ApprovalRequest.source_project_id.in_(project_ids),
                ]
            )
        staled = await _stale_inflight_approvals(
            db,
            conditions=[or_(*approval_conditions)],
            actor=actor,
            reason=reason,
            message="业务域已停用，在途审批自动失效",
        )
        if tokens:
            write_audit(
                db,
                project_id=None,
                domain_id=did,
                user=actor,
                actor_username=None if actor is not None else "system",
                action="token.revoked_scope_deactivated",
                resource="sys_api_token",
                resource_id=",".join(str(int(token.id)) for token in tokens)[:64],
                detail={
                    "domain_id": did,
                    "reason": reason,
                    "count": len(tokens),
                },
            )
        if invites:
            write_audit(
                db,
                project_id=None,
                domain_id=did,
                user=actor,
                actor_username=None if actor is not None else "system",
                action="invite.revoke_scope_deactivated",
                resource="project_invite",
                resource_id=None,
                detail={
                    "domain_id": did,
                    "reason": reason,
                    "count": len(invites),
                },
            )
        if tokens or invites or staled or trimmed_user_tokens or revoked_user_tokens:
            await db.flush()
    return {
        "revoked_tokens": len(tokens) + revoked_user_tokens,
        "trimmed_tokens": trimmed_user_tokens,
        "revoked_invites": len(invites),
        "staled_approvals": staled,
    }


async def revoke_invites_for_role(
    db: AsyncSession, *, role_id: int, reason: str = "role_disabled"
) -> int:
    """AUDIT-044：角色被禁用时吊销仍指向该角色的未失效邀请码。"""
    rows = (
        await db.execute(
            select(ProjectInvite)
            .where(
                ProjectInvite.role_id == int(role_id),
                ProjectInvite.revoked_at.is_(None),
            )
            .order_by(ProjectInvite.id)
            .with_for_update()
        )
    ).scalars().all()
    for invite in rows:
        invite.revoked_at = now()
    if rows:
        write_audit(
            db,
            project_id=None,
            user=None,
            action="invite.revoke_by_role_disable",
            resource="project_invite",
            resource_id=None,
            detail={"role_id": int(role_id), "count": len(rows), "reason": reason},
        )
    return len(rows)


async def complete_pending_join_approvals(
    db: AsyncSession,
    *,
    project_id: int,
    user_id: int,
    reviewer: CurrentUser,
    role_id: int | None = None,
) -> list[ApprovalRequest]:
    """AUDIT-060：管理员直加成员时，同事务完结该用户对该项目的在途 JOIN_PROJECT 审批单。"""
    return await complete_pending_access_approvals(
        db, project_id=project_id, user_id=user_id, reviewer=reviewer, role_id=role_id
    )


async def complete_pending_access_approvals(
    db: AsyncSession,
    *,
    project_id: int | None = None,
    domain_id: int | None = None,
    user_id: int,
    reviewer: CurrentUser | None = None,
    actor_username: str | None = None,
    role_id: int | None = None,
    removed: bool = False,
) -> list[ApprovalRequest]:
    """D3-01：直改成员关系时，同事务收口该用户对同一目标的在途 ACCESS 审批单。

    直改路径（邀请码兑换 / 域成员增改 / 项目角色变更 / 移除成员）与 ``add_member`` 一样
    必须完结在途票据，否则审批通过时会因「用户已是成员 / 已不在项目」反复 409，
    票据却永远停留在 PENDING 并计入 ``incoming_total``。

    * ``JOIN_*``：已成为成员 → ``APPROVED``；被移除 → ``STALE``；
    * ``UPGRADE_*``：直改后的角色已覆盖申请角色 → ``APPROVED``，否则 → ``STALE``
      （申请人如仍需升级可重新提交）。
    """
    from agent_eval.core.project_scope import _role_permissions

    conditions = [
        ApprovalRequest.status == ApprovalStatus.PENDING.value,
        ApprovalRequest.requested_by_id == int(user_id),
    ]
    if project_id is not None:
        # P1-04：PROJECT 作用域的域成员变更不得误收口同域 PROJECT 入组/升级单。
        conditions.extend(
            [
                ApprovalRequest.kind.in_(
                    [
                        ApprovalKind.JOIN_PROJECT.value,
                        ApprovalKind.UPGRADE_PROJECT_ROLE.value,
                    ]
                ),
                ApprovalRequest.target_project_id == int(project_id),
            ]
        )
    elif domain_id is not None:
        # P1-04：DOMAIN 作用域仅匹配域级入组/升级单，不触碰同域下项目级审批。
        conditions.extend(
            [
                ApprovalRequest.kind.in_(
                    [
                        ApprovalKind.JOIN_DOMAIN.value,
                        ApprovalKind.UPGRADE_DOMAIN_ROLE.value,
                    ]
                ),
                ApprovalRequest.target_domain_id == int(domain_id),
            ]
        )
    else:
        return []
    # R2-A02：审批表受 FORCE RLS（p_approval_participant）保护，管理员无项目/域上下文时
    # 普通会话读不到目标用户（requested_by_id=他人）的审批单，会静默返回 0 行。
    # 收口查询、状态更新与审计写入统一在受控短作用域 bypass 内完成并立即 flush，
    # 退出即复位；外层调用方仍保留权限校验与同一事务一致性。
    reviewer_name = reviewer.username if reviewer is not None else (actor_username or "system")
    reviewer_id = reviewer.id if reviewer is not None else None
    async with temporary_bypass_rls(db):
        rows = (
            await db.execute(
                select(ApprovalRequest)
                .where(*conditions)
                .order_by(ApprovalRequest.id)
                .with_for_update()
            )
        ).scalars().all()
        new_perms: frozenset[str] | None = None
        new_role: SysRole | None = None
        if role_id is not None:
            role = await db.get(SysRole, int(role_id))
            if role is not None and role.status == "ACTIVE":
                new_role = role
                new_perms = await _role_permissions(db, int(role.id), str(role.code))
        for row in rows:
            detail = row.detail_json if isinstance(row.detail_json, dict) else {}
            requested_role_id = detail.get("requested_role_id")
            is_join = str(row.kind) in {
                ApprovalKind.JOIN_PROJECT.value,
                ApprovalKind.JOIN_DOMAIN.value,
            }
            if removed:
                final_status = ApprovalStatus.STALE.value
                comment = "成员已被管理员直接移除，在途入组 / 升级申请自动失效"
            elif is_join:
                final_status = ApprovalStatus.APPROVED.value
                comment = "管理员已直接添加成员，审批单自动完结"
            else:
                covered = False
                if new_perms is not None and requested_role_id is not None:
                    requested = await db.get(SysRole, int(requested_role_id))
                    if requested is not None and requested.status == "ACTIVE":
                        # A-07：域角色升级必须比较包含 DEV:/QA: 派生权限的完整快照，
                        # 避免直接权限相同但派生阶段权限不同导致误判已覆盖。
                        if str(row.kind) == ApprovalKind.UPGRADE_DOMAIN_ROLE.value:
                            requested_perms = await domain_role_permission_snapshot(
                                db, requested
                            )
                            effective_new_perms = await domain_role_permission_snapshot(
                                db, new_role
                            )
                        else:
                            requested_perms = await _role_permissions(
                                db, int(requested.id), str(requested.code)
                            )
                            effective_new_perms = new_perms
                        covered = (
                            bool(requested_perms)
                            and requested_perms <= effective_new_perms
                        )
                if covered:
                    final_status = ApprovalStatus.APPROVED.value
                    comment = "管理员已直接将成员角色调整为不低于申请角色，审批单自动完结"
                else:
                    final_status = ApprovalStatus.STALE.value
                    comment = (
                        "成员角色已由管理员直接调整，升级申请不再适用；如仍需升级请重新提交"
                    )
            row.status = final_status
            row.reviewer_id = reviewer_id
            row.reviewer_name = reviewer_name
            row.review_comment = comment
            row.reviewed_at = now()
            row.last_error = None
            write_audit(
                db,
                project_id=row.target_project_id or row.source_project_id,
                domain_id=row.target_domain_id or row.source_domain_id,
                user=reviewer,
                actor_id=None if reviewer is not None else int(user_id),
                actor_username=None if reviewer is not None else actor_username,
                action=(
                    "approval.approved"
                    if final_status == ApprovalStatus.APPROVED.value
                    else "approval.stale"
                ),
                resource="approval_request",
                resource_id=int(row.id),
                detail={
                    "kind": row.kind,
                    "approval_id": int(row.id),
                    "auto_completed_by_direct_action": True,
                    "reason": comment,
                },
            )
        if rows:
            await db.flush()
    return list(rows)


async def _revoke_invite_and_raise_410(
    db: AsyncSession, invite: ProjectInvite, message: str
) -> None:
    """吊销邀请码并返回 410（R1-A01）。

    不得在调用方主事务内 commit（例如 ``register_user`` 已 flush 新用户与角色，
    中途提交会把本应随 410 回滚的账号一并落库）。正确顺序：
    1. 回滚调用方主事务，释放邀请码行锁并撤销账号 / 角色等未提交写入；
    2. 用独立连接 / 独立事务（受控 bypass）持久化 ``revoked_at`` 并提交；
    3. 抛出 410。失败路径不再向主事务写入 ``auth.register`` 审计。
    """
    invite_id = int(invite.id)
    await db.rollback()
    with project_context(None, None, bypass_rls=True):
        async with SessionLocal() as revoke_db:
            await revoke_db.execute(
                update(ProjectInvite)
                .where(
                    ProjectInvite.id == invite_id,
                    ProjectInvite.revoked_at.is_(None),
                )
                .values(revoked_at=now())
            )
            await revoke_db.commit()
    raise AppError(message, code="INVITE_ISSUER_INVALID", status_code=410)


async def _assert_invite_issuer_still_authorized(
    db: AsyncSession, invite: ProjectInvite, role: SysRole
) -> None:
    """AUDIT-044：核销前实时复核签发者仍活跃且仍可授予该邀请角色。

    签发者被禁用 / 移出 / 降权后，即便历史邀请码尚未被吊销，也不得继续兑换；
    失败时先持久化吊销邀请码，再返回 410。
    """
    if invite.created_by is None:
        return
    creator = await db.get(SysUser, int(invite.created_by))
    if creator is None or str(creator.status or "").upper() != "ACTIVE":
        await _revoke_invite_and_raise_410(
            db, invite, "邀请码签发者已失效，邀请码已吊销"
        )
    # 平台管理员拥有全量授权能力，无需逐项复核。
    from agent_eval.core.security import load_user_auth

    creator_roles, creator_perms = await load_user_auth(db, int(creator.id))
    if "SYSTEM_ADMIN" in creator_roles:
        return
    actor = CurrentUser(
        id=int(creator.id),
        username=creator.username,
        display_name=creator.display_name,
        roles=creator_roles,
        permissions=creator_perms,
        is_admin=False,
    )
    allowed = False
    try:
        if invite.target_type == "PROJECT" and invite.project_id is not None:
            project = await db.get(Project, int(invite.project_id))
            if project is not None:
                perms, _ = await compute_project_permissions(db, actor, project)
                allowed = (
                    "project:members:manage" in perms
                    and await is_project_role_grantable(db, actor, perms, role)
                )
        elif invite.domain_id is not None:
            allowed = await is_domain_role_grantable(
                db, actor, int(invite.domain_id), role
            )
    except (HTTPException, AppError):
        # 签发者已不是项目/域成员时按无授权处理，下面统一吊销并返回 410。
        allowed = False
    if not allowed:
        await _revoke_invite_and_raise_410(
            db, invite, "邀请码签发者已无对应授权，邀请码已吊销"
        )


async def redeem_invite_code(
    db: AsyncSession,
    *,
    raw_code: str,
    user_id: int,
    actor: CurrentUser | None = None,
    actor_username: str | None = None,
) -> dict[str, Any]:
    """原子核销邀请码并加入目标项目 / 领域（``SELECT ... FOR UPDATE`` 防并发超发）。

    必须在调用方事务内执行；返回 ``{"target_type", "role_code", "project_id"|"domain_id"}``。
    """
    code_hash = hash_invite_code(raw_code)
    invite = (
        await db.execute(
            select(ProjectInvite).where(ProjectInvite.code_hash == code_hash).order_by(ProjectInvite.id).with_for_update()
        )
    ).scalar_one_or_none()
    if invite is None:
        raise NotFoundError("邀请码无效")
    if invite.revoked_at is not None:
        raise AppError("邀请码已被吊销", code="INVITE_REVOKED", status_code=403)
    if invite.expires_at is not None and invite.expires_at <= now():
        raise AppError("邀请码已过期", code="INVITE_EXPIRED", status_code=403)
    if invite.used_count >= invite.max_uses:
        raise AppError("邀请码使用次数已达上限", code="INVITE_EXHAUSTED", status_code=403)
    if await is_active_system_admin(db, user_id):
        raise ConflictError("系统管理员已拥有全平台项目与团队权限，无需兑换邀请码")
    if invite.target_type == "PROJECT":
        project = await _active_project(db, int(invite.project_id))
        role = await _active_role(db, invite.role_id, scope="PROJECT")
        await _assert_invite_issuer_still_authorized(db, invite, role)
        exists = (
            await db.execute(
                select(ProjectMember.id).where(
                    ProjectMember.project_id == project.id, ProjectMember.user_id == user_id
                )
            )
        ).scalar_one_or_none()
        if exists is not None:
            raise ConflictError("该用户已是项目成员")
        # 防权限冗余与角色遮蔽：若用户已通过所属项目域角色派生了不低于该邀请码的团队权限，不再写入低权直属行
        from agent_eval.core.project_scope import _role_permissions, domain_derived_role_ids

        derived_ids = await domain_derived_role_ids(db, user_id, project.domain_id, project.stage)
        if derived_ids:
            invite_perms = await _role_permissions(db, int(role.id), str(role.code))
            derived_perms: set[str] = set()
            for rid in derived_ids:
                derived_role = await db.get(SysRole, int(rid))
                if derived_role is not None and derived_role.status == "ACTIVE":
                    derived_perms.update(
                        await _role_permissions(db, int(derived_role.id), str(derived_role.code))
                    )
            if invite_perms <= derived_perms:
                raise ConflictError("你已通过项目角色拥有不低于该邀请码的团队权限，无需重复加入")
        db.add(ProjectMember(project_id=project.id, user_id=user_id, role_id=role.id))
        result: dict[str, Any] = {"target_type": "PROJECT", "project_id": project.id, "role_code": role.code}
        audit_project_id, audit_domain_id = project.id, project.domain_id
        # D3-01：兑换即成为成员，同事务完结该用户对该项目的在途 ACCESS 审批单
        result["completed_approvals"] = [
            int(row.id)
            for row in await complete_pending_access_approvals(
                db,
                project_id=project.id,
                user_id=user_id,
                reviewer=actor,
                actor_username=actor_username,
                role_id=role.id,
            )
        ]
    else:
        domain = await _active_domain(db, int(invite.domain_id))
        role = await _active_role(db, invite.role_id, scope="DOMAIN")
        await _assert_invite_issuer_still_authorized(db, invite, role)
        exists = (
            await db.execute(
                select(DomainMember.id).where(
                    DomainMember.domain_id == domain.id, DomainMember.user_id == user_id
                )
            )
        ).scalar_one_or_none()
        if exists is not None:
            raise ConflictError("该用户已是业务域成员")
        db.add(DomainMember(domain_id=domain.id, user_id=user_id, role_id=role.id))
        result = {"target_type": "DOMAIN", "domain_id": domain.id, "role_code": role.code}
        audit_project_id, audit_domain_id = None, domain.id
        # D3-01：兑换即成为域成员，同事务完结该用户对该业务域的在途 ACCESS 审批单
        result["completed_approvals"] = [
            int(row.id)
            for row in await complete_pending_access_approvals(
                db,
                domain_id=domain.id,
                user_id=user_id,
                reviewer=actor,
                actor_username=actor_username,
                role_id=role.id,
            )
        ]
    invite.used_count += 1
    write_audit(
        db,
        project_id=audit_project_id,
        domain_id=audit_domain_id,
        user=actor,
        actor_id=user_id if actor is None else None,
        actor_username=actor_username,
        action="invite.redeem",
        resource="project_invite",
        resource_id=invite.id,
        detail={"target_type": invite.target_type, "role": role.code},
    )
    return result


# --------------------------------------------------------------------------- #
# 业务域成员
# --------------------------------------------------------------------------- #
async def list_domain_members(
    db: AsyncSession, domain_id: int, *, actor: CurrentUser | None = None
) -> list[dict[str, Any]]:
    rows = (
        await db.execute(
            select(DomainMember, SysUser, SysRole)
            .join(SysUser, SysUser.id == DomainMember.user_id)
            .join(SysRole, SysRole.id == DomainMember.role_id)
            .where(
                DomainMember.domain_id == domain_id,
                # 平台超管（含内置管理员与其他活跃 SYSTEM_ADMIN）属于顶层身份，不出现在项目成员列表中。
                SysUser.username_lower != settings.admin_username.strip().lower(),
                SysUser.id.notin_(active_system_admin_user_ids_subquery()),
            )
            .order_by(DomainMember.id)
        )
    ).all()
    items: list[dict[str, Any]] = []
    for member, account, role in rows:
        manageable = (
            await can_manage_domain_member(db, actor, domain_id, int(account.id))
            if actor is not None
            else True
        )
        items.append(
            {
                "id": member.id,
                "user_id": account.id,
                "username": account.username,
                "display_name": account.display_name,
                "email_masked": mask_email(account.email),
                "role_id": role.id,
                "role_code": role.code,
                "role_name": role.name,
                "can_manage": manageable,
                "created_at": member.created_at,
            }
        )
    return items


async def search_member_candidates(
    db: AsyncSession, keyword: str, *, exclude_ids: set[int] | None = None, limit: int = 20
) -> list[dict[str, Any]]:
    """脱敏候选搜索（≤20 条）：按用户名 / 展示名 / 邮箱前缀匹配，不回显手机号与完整邮箱。"""
    limit = max(1, min(int(limit), 20))
    term = (keyword or "").strip()
    if not term:
        return []
    keyword_filter = keyword_condition(
        [SysUser.username, SysUser.display_name, SysUser.email], term
    )
    conditions = [
        SysUser.status == "ACTIVE",
        # 平台超管（含内置管理员与其他活跃 SYSTEM_ADMIN）不可被任何团队 / 业务域添加为普通成员。
        SysUser.username_lower != settings.admin_username.strip().lower(),
        SysUser.id.notin_(active_system_admin_user_ids_subquery()),
    ]
    if keyword_filter is not None:
        conditions.append(keyword_filter)
    if exclude_ids:
        conditions.append(SysUser.id.notin_(list(exclude_ids)))
    rows = (
        await db.execute(select(SysUser).where(*conditions).order_by(SysUser.id).limit(limit))
    ).scalars().all()
    return [
        {
            "id": account.id,
            "username": account.username,
            "display_name": account.display_name,
            "email_masked": mask_email(account.email),
        }
        for account in rows
    ]


async def _assert_grantable_domain_role(
    db: AsyncSession, actor: CurrentUser, domain_id: int, target_role: SysRole
) -> None:
    """防越权授权：非平台管理员授予的项目角色（含其派生 DEV / QA 团队角色）权限不得超出自身。"""
    if not await is_domain_role_grantable(db, actor, domain_id, target_role):
        raise ForbiddenError("不能授予权限超出自身范围的项目角色")


async def assert_can_manage_domain_member(
    db: AsyncSession, actor: CurrentUser, domain_id: int, target_user_id: int
) -> None:
    """严格上下级管理校验：非平台超管仅可操作权限严格低于自身的项目成员。"""
    if not await can_manage_domain_member(db, actor, domain_id, target_user_id):
        raise ForbiddenError("只能操作权限严格低于自身的项目成员")


async def upsert_domain_member(
    db: AsyncSession,
    *,
    domain_id: int,
    user_id: int,
    role_id: int,
    actor: CurrentUser,
    action: str = "domain.member_upsert",
    allow_update: bool = True,
    allow_create: bool = True,
) -> DomainMember:
    # A1-06：全局顺序 SysUser → Domain/Project → Token → Invite → Approval。
    await lock_user_rows_for_update(db, int(user_id))
    await lock_domain_row_for_update(db, int(domain_id))
    # A-01：锁后以 populate_existing 重读目标账号与业务域，复核仍活跃而非平台管理员。
    target_user = (
        await db.execute(
            select(SysUser)
            .where(SysUser.id == int(user_id))
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    if target_user is None or str(target_user.status).upper() != "ACTIVE":
        raise NotFoundError("用户不存在或不可用")
    if (
        str(target_user.username_lower or "").strip().lower()
        == settings.admin_username.strip().lower()
        or await is_active_system_admin(db, int(user_id))
    ):
        raise ForbiddenError("系统管理员账号不能加入业务域或调整业务域角色")
    domain = await _active_domain(db, domain_id)
    role = await _active_role(db, role_id, scope="DOMAIN")
    member = (
        await db.execute(
            select(DomainMember)
            .where(
                DomainMember.domain_id == domain.id, DomainMember.user_id == user_id
            )
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    if member is not None:
        await assert_can_manage_domain_member(db, actor, domain.id, user_id)
    await _assert_grantable_domain_role(db, actor, domain.id, role)
    if member is not None and not allow_update:
        raise ConflictError("该用户已是业务域成员，请通过修改角色接口调整")
    if member is None and not allow_create:
        raise NotFoundError("业务域成员不存在")
    before_role: str | None = None
    before_role_id: int | None = None
    role_downgraded = False
    role_changed = True
    if member is None:
        member = DomainMember(domain_id=domain.id, user_id=user_id, role_id=role.id)
        db.add(member)
    else:
        before_role_obj = await db.get(SysRole, member.role_id)
        before_role = before_role_obj.code if before_role_obj is not None else None
        before_role_id = int(member.role_id)
        if (
            before_role == "DOMAIN_OWNER"
            and role.code != "DOMAIN_OWNER"
            and not is_platform_admin(actor)
            and await count_domain_owners(db, domain.id, for_update=True) <= 1
        ):
            raise ConflictError("项目至少保留一位负责人，不能降级最后一位负责人")
        # R2-A07 / R2-D02：比较权限快照，仅降权（旧权限集合存在新集合缺失项）才吊销
        # 历史邀请码；纯同角色或升权不吊销。
        before_perms = await domain_role_permission_snapshot(db, before_role_obj)
        after_perms = await domain_role_permission_snapshot(db, role)
        role_downgraded = bool(before_perms - after_perms)
        role_changed = (
            before_role_id != int(role.id) or before_perms != after_perms
        )
        member.role_id = role.id
    # R2-01：autoflush=False 下先落库成员角色，再同步收敛 PAT 资格。
    await db.flush()
    # A1-06：在 Invite / Approval 加锁前先锁定并按 id 顺序收敛 PAT（Token）。
    await sync_tokens_after_membership_change(
        db, user_id, reason="domain_role_changed"
    )
    if role_downgraded:
        # AUDIT-044 / R2-D02 / R3-A04：域成员降权后，其在该域历史签发的邀请码
        # （含该域下属项目上的 PROJECT 邀请）立即失效。
        await revoke_invites_created_by(
            db,
            user_id=user_id,
            domain_id=domain.id,
            reason="domain_role_changed",
        )
    write_audit(
        db,
        project_id=None,
        domain_id=domain.id,
        user=actor,
        action=action,
        resource="domain_member",
        resource_id=user_id,
        detail={
            "domain_code": domain.code,
            "before_role": before_role,
            "after_role": role.code,
            "role_downgraded": role_downgraded,
        },
    )
    # D3-01 / R3-A03：仅新增或角色/权限真实变化时收口在途 ACCESS 审批单；
    # 同角色 no-op 保持 PENDING，调用方提交后负责通知。
    member._role_downgraded = role_downgraded  # type: ignore[attr-defined]
    if role_changed:
        member._completed_approvals = await complete_pending_access_approvals(  # type: ignore[attr-defined]
            db, domain_id=domain.id, user_id=user_id, reviewer=actor, role_id=role.id
        )
    else:
        member._completed_approvals = []  # type: ignore[attr-defined]
    await db.flush()
    return member


async def remove_domain_member(
    db: AsyncSession, *, domain_id: int, user_id: int, actor: CurrentUser
) -> None:
    # A1-06：全局顺序 SysUser → Domain → Token → Invite → Approval。
    await lock_user_rows_for_update(db, int(user_id))
    await lock_domain_row_for_update(db, int(domain_id))
    # A-01：锁后重读目标账号与业务域，阻止并发晋升的管理员账号被移除 / 写入停用域。
    target_user = (
        await db.execute(
            select(SysUser)
            .where(SysUser.id == int(user_id))
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    if target_user is not None and (
        str(target_user.username_lower or "").strip().lower()
        == settings.admin_username.strip().lower()
        or await is_active_system_admin(db, int(user_id))
    ):
        raise ForbiddenError("系统管理员账号不能从业务域移除")
    await _active_domain(db, domain_id)
    member = (
        await db.execute(
            select(DomainMember)
            .where(
                DomainMember.domain_id == domain_id, DomainMember.user_id == user_id
            )
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    if member is None:
        raise NotFoundError("该用户不是本业务域成员")
    await assert_can_manage_domain_member(db, actor, domain_id, user_id)
    current_role = await db.get(SysRole, member.role_id)
    if (
        current_role is not None
        and current_role.code == "DOMAIN_OWNER"
        and not is_platform_admin(actor)
        and await count_domain_owners(db, domain_id, for_update=True) <= 1
    ):
        raise ConflictError("项目至少保留一位负责人，不能移除最后一位负责人")
    await db.delete(member)
    await db.flush()
    # A1-06：先写用户 token_version（用户行已锁定），再按 Token → Invite → Approval
    # 收敛令牌 / 邀请码 / 在途审批，消除反向加锁。
    await db.execute(
        SysUser.__table__.update().where(SysUser.id == user_id).values(token_version=SysUser.token_version + 1)
    )
    # 同事务吊销失效项目 PAT（降权 / 移除秒失效）
    await sync_tokens_after_membership_change(db, user_id, reason="domain_member_removed")
    # AUDIT-044：成员被移出业务域后，其签发的邀请码同事务失效。
    await revoke_invites_created_by(
        db,
        user_id=user_id,
        domain_id=domain_id,
        reason="domain_member_removed",
    )
    write_audit(
        db,
        project_id=None,
        domain_id=domain_id,
        user=actor,
        action="domain.member_removed",
        resource="domain_member",
        resource_id=user_id,
    )
    # D3-01：移出业务域后，其在途的入组 / 升级申请自动失效
    closed_approvals = await complete_pending_access_approvals(
        db, domain_id=domain_id, user_id=user_id, reviewer=actor, removed=True
    )
    await db.commit()
    from agent_eval.services.asset_collaboration import notify_completed_asset_approvals

    await notify_completed_asset_approvals(closed_approvals, actor)
    await read_cache.bump_epoch("u", user_id)
    await read_cache.bump_epoch("d", domain_id)
    await read_cache.bump_epoch("overview", "global")
