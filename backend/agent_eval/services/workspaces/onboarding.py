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
from sqlalchemy import or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from agent_eval.core.audit import write_audit
from agent_eval.core.authz import is_platform_admin
from agent_eval.core.cache import read_cache
from agent_eval.core.context import CurrentUser
from agent_eval.core.exceptions import (
    AppError,
    ConflictError,
    ForbiddenError,
    NotFoundError,
    ValidationError,
)
from agent_eval.db.base import now
from agent_eval.models.user import SysRole, SysUser
from agent_eval.models.workspace import (
    AgentDomain,
    DomainMember,
    DomainRegistrationRequest,
    Project,
    ProjectInvite,
    ProjectJoinRequest,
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
            perm_sets.append(await _role_permissions(db, int(rid), str(role.code if role else "")))
        if _has_token_eligibility(perm_sets):
            eligible.add(int(pid))
    return eligible


async def sync_tokens_after_membership_change(
    db: AsyncSession, user_id: int, *, reason: str
) -> list[int]:
    """成员被移出 / 降权后：吊销失去资格项目的 PROJECT 令牌，收敛 USER 令牌白名单。

    返回本次吊销的令牌 ID 列表；升权场景（可访问集合扩大）不会有任何吊销。
    """
    accessible = await accessible_project_ids_for_user(db, user_id)
    eligible = await token_eligible_project_ids_for_user(db, user_id, set(accessible))
    tokens = (
        await db.execute(
            select(SysApiToken).where(
                SysApiToken.user_id == user_id,
                SysApiToken.revoked_at.is_(None),
            )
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
    role = await db.get(SysRole, role_id)
    if role is None or role.scope != scope or role.status != "ACTIVE":
        raise ValidationError(f"角色不存在、已禁用或不属于 {scope} 作用域")
    return role


async def _active_domain(db: AsyncSession, domain_id: int) -> AgentDomain:
    domain = await db.get(AgentDomain, domain_id)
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
            select(ProjectInvite).where(ProjectInvite.code_hash == code_hash).with_for_update()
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
    if invite.target_type == "PROJECT":
        project = await _active_project(db, int(invite.project_id))
        role = await _active_role(db, invite.role_id, scope="PROJECT")
        exists = (
            await db.execute(
                select(ProjectMember.id).where(
                    ProjectMember.project_id == project.id, ProjectMember.user_id == user_id
                )
            )
        ).scalar_one_or_none()
        if exists is not None:
            raise ConflictError("该用户已是项目成员")
        db.add(ProjectMember(project_id=project.id, user_id=user_id, role_id=role.id))
        result: dict[str, Any] = {"target_type": "PROJECT", "project_id": project.id, "role_code": role.code}
        audit_project_id, audit_domain_id = project.id, project.domain_id
    else:
        domain = await _active_domain(db, int(invite.domain_id))
        role = await _active_role(db, invite.role_id, scope="DOMAIN")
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
async def list_domain_members(db: AsyncSession, domain_id: int) -> list[dict[str, Any]]:
    rows = (
        await db.execute(
            select(DomainMember, SysUser, SysRole)
            .join(SysUser, SysUser.id == DomainMember.user_id)
            .join(SysRole, SysRole.id == DomainMember.role_id)
            .where(DomainMember.domain_id == domain_id)
            .order_by(DomainMember.id)
        )
    ).all()
    return [
        {
            "id": member.id,
            "user_id": account.id,
            "username": account.username,
            "display_name": account.display_name,
            "email_masked": mask_email(account.email),
            "role_id": role.id,
            "role_code": role.code,
            "role_name": role.name,
            "created_at": member.created_at,
        }
        for member, account, role in rows
    ]


async def search_member_candidates(
    db: AsyncSession, keyword: str, *, exclude_ids: set[int] | None = None, limit: int = 20
) -> list[dict[str, Any]]:
    """脱敏候选搜索（≤20 条）：按用户名 / 展示名 / 邮箱前缀匹配，不回显手机号与完整邮箱。"""
    limit = max(1, min(int(limit), 20))
    term = (keyword or "").strip()
    if not term:
        return []
    pattern = f"%{term}%"
    conditions = [
        or_(
            SysUser.username.ilike(pattern),
            SysUser.display_name.ilike(pattern),
            SysUser.email.ilike(pattern),
        ),
        SysUser.status == "ACTIVE",
    ]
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
    """防越权授权：非平台管理员授予的领域角色（含其派生 DEV / QA 项目角色）权限不得超出自身。

    同时校验两层：
    1. 目标角色的 DOMAIN 作用域权限 ⊆ 操作者在本域的域级治理权限；
    2. 目标角色派生的 DEV / QA PROJECT 角色权限 ⊆ 操作者在本域对应阶段派生的项目权限。
    """
    if is_platform_admin(actor):
        return
    from agent_eval.core.permissions import DOMAIN_PERMISSION_CODES
    from agent_eval.core.project_scope import (
        _role_permissions,
        compute_domain_permissions,
        domain_derived_role_ids,
    )

    actor_domain_perms = await compute_domain_permissions(db, actor, domain_id)
    target_domain_perms = frozenset(
        p for p in await _role_permissions(db, int(target_role.id), str(target_role.code))
        if p in DOMAIN_PERMISSION_CODES
    )
    if not target_domain_perms.issubset(actor_domain_perms):
        raise ForbiddenError("不能授予超出自身业务域权限范围的角色")
    for attr, stage in (("dev_role_id", "DEV"), ("qa_role_id", "QA")):
        derived_id = getattr(target_role, attr, None)
        if derived_id is None:
            continue
        derived = await db.get(SysRole, int(derived_id))
        if derived is None or derived.status != "ACTIVE" or derived.scope != "PROJECT":
            continue
        target_perms = await _role_permissions(db, int(derived.id), str(derived.code))
        actor_ids = await domain_derived_role_ids(db, actor.id, domain_id, stage)
        actor_perms: frozenset[str] = frozenset()
        for role_id in actor_ids:
            role = await db.get(SysRole, int(role_id))
            actor_perms = actor_perms | await _role_permissions(db, int(role_id), str(role.code if role else ""))
        if not target_perms.issubset(actor_perms):
            raise ForbiddenError("不能授予派生项目权限超出自身范围的业务域角色")


async def upsert_domain_member(
    db: AsyncSession,
    *,
    domain_id: int,
    user_id: int,
    role_id: int,
    actor: CurrentUser,
    action: str = "domain.member_upsert",
) -> DomainMember:
    domain = await _active_domain(db, domain_id)
    role = await _active_role(db, role_id, scope="DOMAIN")
    await _assert_grantable_domain_role(db, actor, domain.id, role)
    member = (
        await db.execute(
            select(DomainMember).where(
                DomainMember.domain_id == domain.id, DomainMember.user_id == user_id
            )
        )
    ).scalar_one_or_none()
    before_role: str | None = None
    if member is None:
        member = DomainMember(domain_id=domain.id, user_id=user_id, role_id=role.id)
        db.add(member)
    else:
        before_role = (
            await db.execute(select(SysRole.code).where(SysRole.id == member.role_id))
        ).scalar_one_or_none()
        member.role_id = role.id
    write_audit(
        db,
        project_id=None,
        domain_id=domain.id,
        user=actor,
        action=action,
        resource="domain_member",
        resource_id=user_id,
        detail={"domain_code": domain.code, "before_role": before_role, "after_role": role.code},
    )
    await db.flush()
    return member


async def remove_domain_member(
    db: AsyncSession, *, domain_id: int, user_id: int, actor: CurrentUser
) -> None:
    member = (
        await db.execute(
            select(DomainMember).where(
                DomainMember.domain_id == domain_id, DomainMember.user_id == user_id
            )
        )
    ).scalar_one_or_none()
    if member is None:
        raise NotFoundError("该用户不是本业务域成员")
    await db.delete(member)
    await db.flush()
    # 同事务吊销失效项目 PAT（降权 / 移除秒失效）
    await sync_tokens_after_membership_change(db, user_id, reason="domain_member_removed")
    await db.execute(
        SysUser.__table__.update().where(SysUser.id == user_id).values(token_version=SysUser.token_version + 1)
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
    await db.commit()
    await read_cache.bump_epoch("u", user_id)
    await read_cache.bump_epoch("d", domain_id)
    await read_cache.bump_epoch("overview", "global")


# --------------------------------------------------------------------------- #
# 加入 / 晋升申请
# --------------------------------------------------------------------------- #
async def _user_role_codes_in_domain(db: AsyncSession, user_id: int, domain_id: int) -> set[str]:
    return set(
        (
            await db.execute(
                select(SysRole.code)
                .join(DomainMember, DomainMember.role_id == SysRole.id)
                .where(DomainMember.domain_id == domain_id, DomainMember.user_id == user_id)
            )
        ).scalars().all()
    )


async def create_join_request(
    db: AsyncSession,
    *,
    user: CurrentUser,
    target_type: str,
    requested_role_id: int,
    project_id: int | None = None,
    domain_id: int | None = None,
    reason: str | None = None,
) -> ProjectJoinRequest:
    if target_type not in {"PROJECT", "DOMAIN"}:
        raise ValidationError("target_type 仅支持 PROJECT / DOMAIN")
    scope = target_type
    role = await _active_role(db, requested_role_id, scope=scope)
    if target_type == "PROJECT":
        project = await _active_project(db, int(project_id or 0))
        domain_id = project.domain_id
        existing_member = (
            await db.execute(
                select(ProjectMember.id).where(
                    ProjectMember.project_id == project.id, ProjectMember.user_id == user.id
                )
            )
        ).scalar_one_or_none()
        request_kind = "UPGRADE" if existing_member is not None else "JOIN"
    else:
        domain = await _active_domain(db, int(domain_id or 0))
        existing_member = (
            await db.execute(
                select(DomainMember.id).where(
                    DomainMember.domain_id == domain.id, DomainMember.user_id == user.id
                )
            )
        ).scalar_one_or_none()
        request_kind = "UPGRADE" if existing_member is not None else "JOIN"
        # 已持有同一角色则无需申请
        if existing_member is not None and role.code in await _user_role_codes_in_domain(
            db, user.id, domain.id
        ):
            raise ConflictError("您已持有该业务域角色")
    # 待审重条件必须限定 target_type：PROJECT 申请同样写入 domain_id，
    # 否则对同域另一项目的申请会被误判为重复（与部分唯一索引谓词保持一致）。
    pending_filter = [
        ProjectJoinRequest.user_id == user.id,
        ProjectJoinRequest.status == "PENDING",
        ProjectJoinRequest.target_type == target_type,
    ]
    if target_type == "PROJECT":
        pending_filter.append(ProjectJoinRequest.project_id == int(project_id or 0))
    else:
        pending_filter.append(ProjectJoinRequest.domain_id == int(domain_id or 0))
    pending = (await db.execute(select(ProjectJoinRequest.id).where(*pending_filter))).scalars().all()
    if pending:
        raise ConflictError("已有待审批的同类申请，请等待审批或先撤销")
    request = ProjectJoinRequest(
        target_type=target_type,
        request_kind=request_kind,
        project_id=int(project_id) if target_type == "PROJECT" and project_id is not None else None,
        domain_id=int(domain_id) if domain_id is not None else None,
        user_id=user.id,
        requested_role_id=role.id,
        reason=(reason or None)[:1000] if reason else None,
        status="PENDING",
    )
    db.add(request)
    write_audit(
        db,
        project_id=project_id if target_type == "PROJECT" else None,
        domain_id=domain_id,
        user=user,
        action="join_request.create",
        resource="project_join_request",
        resource_id=None,
        detail={"target_type": target_type, "kind": request_kind, "role": role.code},
    )
    try:
        await db.flush()
    except IntegrityError as exc:
        # 并发重复提交由部分唯一索引兜底，统一转换为 409 而非 500
        await db.rollback()
        raise ConflictError("已有待审批的同类申请，请等待审批或先撤销") from exc
    return request


async def create_join_requests(
    db: AsyncSession,
    *,
    user: CurrentUser,
    target_type: str,
    requested_role_id: int,
    project_id: int | None = None,
    domain_id: int | None = None,
    domain_ids: list[int] | None = None,
    reason: str | None = None,
) -> list[ProjectJoinRequest]:
    """单目标申请或批量多领域申请（按域拆单，各自独立审批）。"""
    targets = domain_ids if (target_type == "DOMAIN" and domain_ids) else [domain_id]
    created: list[ProjectJoinRequest] = []
    for item in targets:
        created.append(
            await create_join_request(
                db,
                user=user,
                target_type=target_type,
                requested_role_id=requested_role_id,
                project_id=project_id,
                domain_id=int(item) if item is not None else None,
                reason=reason,
            )
        )
    await db.commit()
    return created


def join_request_out(row: ProjectJoinRequest, extra: dict[str, Any] | None = None) -> dict[str, Any]:
    payload = {
        "id": row.id,
        "target_type": row.target_type,
        "request_kind": row.request_kind,
        "project_id": row.project_id,
        "domain_id": row.domain_id,
        "user_id": row.user_id,
        "requested_role_id": row.requested_role_id,
        "approved_role_id": row.approved_role_id,
        "reason": row.reason,
        "status": row.status,
        "reviewer_id": row.reviewer_id,
        "review_comment": row.review_comment,
        "reviewed_at": row.reviewed_at,
        "created_at": row.created_at,
    }
    if extra:
        payload.update(extra)
    return payload


async def list_my_join_requests(db: AsyncSession, user: CurrentUser) -> list[dict[str, Any]]:
    rows = (
        await db.execute(
            select(ProjectJoinRequest, SysRole.code)
            .join(SysRole, SysRole.id == ProjectJoinRequest.requested_role_id)
            .where(ProjectJoinRequest.user_id == user.id)
            .order_by(ProjectJoinRequest.id.desc())
        )
    ).all()
    return [join_request_out(row, {"requested_role_code": code}) for row, code in rows]


async def cancel_join_request(db: AsyncSession, *, request_id: int, user: CurrentUser) -> None:
    row = await db.get(ProjectJoinRequest, request_id)
    if row is None or row.user_id != user.id:
        raise NotFoundError("申请不存在")
    if row.status != "PENDING":
        raise ConflictError("仅待审批申请可以撤销")
    row.status = "CANCELLED"
    row.reviewer_id = user.id
    row.reviewed_at = now()
    await db.commit()


async def _ensure_reviewer_can_manage(
    db: AsyncSession, actor: CurrentUser, *, target_type: str, project_id: int | None, domain_id: int | None
) -> None:
    """审批人必须实时持有对应的 members:manage 权限（平台管理员直通）。"""
    from agent_eval.core.authz import is_platform_admin
    from agent_eval.core.project_scope import (
        compute_domain_permissions,
        compute_project_permissions,
    )

    if is_platform_admin(actor):
        return
    if target_type == "PROJECT":
        project = await db.get(Project, int(project_id or 0))
        if project is None:
            raise ForbiddenError("没有审批该申请的权限")
        perms, _ = await compute_project_permissions(db, actor, project)
        if "project:members:manage" not in perms:
            raise ForbiddenError("没有审批该申请的权限")
        return
    perms = await compute_domain_permissions(db, actor, int(domain_id or 0))
    if "domain:members:manage" not in perms:
        raise ForbiddenError("没有审批该申请的权限")


async def review_join_request(
    db: AsyncSession,
    *,
    request_id: int,
    action: str,
    actor: CurrentUser,
    approved_role_id: int | None = None,
    comment: str | None = None,
) -> ProjectJoinRequest:
    if action not in {"approve", "reject"}:
        raise ValidationError("action 仅支持 approve / reject")
    row = (
        await db.execute(
            select(ProjectJoinRequest).where(ProjectJoinRequest.id == request_id).with_for_update()
        )
    ).scalar_one_or_none()
    if row is None:
        raise NotFoundError("申请不存在")
    if row.status != "PENDING":
        raise ConflictError("该申请已处理")
    if row.user_id == actor.id and not is_platform_admin(actor):
        raise ForbiddenError("不能审批自己提交的申请")
    await _ensure_reviewer_can_manage(
        db, actor, target_type=row.target_type, project_id=row.project_id, domain_id=row.domain_id
    )
    row.status = "APPROVED" if action == "approve" else "REJECTED"
    row.reviewer_id = actor.id or None
    row.review_comment = (comment or None)[:1000] if comment else None
    row.reviewed_at = now()
    if action == "approve":
        final_role_id = approved_role_id or row.requested_role_id
        role = await _active_role(db, final_role_id, scope=row.target_type)
        if row.target_type == "PROJECT" and not is_platform_admin(actor):
            # 审批时覆写角色同样不得超出审批人自身项目权限
            from agent_eval.core.project_scope import _role_permissions, compute_project_permissions

            project = await db.get(Project, int(row.project_id or 0))
            if project is None:
                raise NotFoundError("项目不存在")
            actor_perms, _ = await compute_project_permissions(db, actor, project)
            target_perms = await _role_permissions(db, int(role.id), str(role.code))
            if not target_perms.issubset(actor_perms):
                raise ForbiddenError("不能授予超出自身项目权限范围的角色")
        row.approved_role_id = role.id
        if row.target_type == "PROJECT":
            member = (
                await db.execute(
                    select(ProjectMember).where(
                        ProjectMember.project_id == row.project_id, ProjectMember.user_id == row.user_id
                    )
                )
            ).scalar_one_or_none()
            if member is None:
                db.add(
                    ProjectMember(
                        project_id=row.project_id, user_id=row.user_id, role_id=role.id
                    )
                )
            else:
                member.role_id = role.id
        else:
            await upsert_domain_member(
                db,
                domain_id=int(row.domain_id),
                user_id=row.user_id,
                role_id=role.id,
                actor=actor,
                action="domain.member_approved",
            )
        # 幂等 Upert 后同步可访问集合（升权零中断：不递增 token_version）
        await sync_tokens_after_membership_change(db, row.user_id, reason="join_request_approved")
    write_audit(
        db,
        project_id=row.project_id,
        domain_id=row.domain_id,
        user=actor,
        action=f"join_request.{action}",
        resource="project_join_request",
        resource_id=row.id,
        detail={"target_type": row.target_type, "user_id": row.user_id},
    )
    await db.commit()
    return row


async def list_pending_join_requests(
    db: AsyncSession,
    *,
    target_type: str,
    project_id: int | None = None,
    domain_id: int | None = None,
) -> list[dict[str, Any]]:
    conditions = [ProjectJoinRequest.target_type == target_type, ProjectJoinRequest.status == "PENDING"]
    if target_type == "PROJECT":
        conditions.append(ProjectJoinRequest.project_id == project_id)
    else:
        conditions.append(ProjectJoinRequest.domain_id == domain_id)
    rows = (
        await db.execute(
            select(ProjectJoinRequest, SysUser, SysRole.code)
            .join(SysUser, SysUser.id == ProjectJoinRequest.user_id)
            .join(SysRole, SysRole.id == ProjectJoinRequest.requested_role_id)
            .where(*conditions)
            .order_by(ProjectJoinRequest.id)
        )
    ).all()
    return [
        join_request_out(
            row,
            {
                "username": account.username,
                "display_name": account.display_name,
                "email_masked": mask_email(account.email),
                "requested_role_code": code,
            },
        )
        for row, account, code in rows
    ]


async def pending_approvals_for_user(db: AsyncSession, user: CurrentUser) -> dict[str, Any]:
    """聚合待我审批箱：所辖项目的入组/升级 + 所辖领域的加入/晋升 + （平台）新域注册。"""
    from agent_eval.core.authz import is_platform_admin
    from agent_eval.core.permissions import PLATFORM_PERMISSION_CODES
    from agent_eval.services.workspaces.access import resolve_workspace_access

    access = await resolve_workspace_access(db, user)
    admin = is_platform_admin(user)
    project_items: list[dict[str, Any]] = []
    project_labels: dict[int, tuple[str, str]] = {}
    seen_projects: set[int] = set()
    for row in access.rows:
        project_labels[int(row.project.id)] = (row.project.code, row.project.name)
        pid = int(row.project.id)
        if pid in seen_projects:
            continue
        seen_projects.add(pid)
        if admin or "project:members:manage" in await _safe_project_perms(db, user, row.project):
            items = await list_pending_join_requests(db, target_type="PROJECT", project_id=pid)
            for item in items:
                item["project_code"], item["project_name"] = project_labels[pid]
            project_items.extend(items)
    domain_items: list[dict[str, Any]] = []
    seen_domains: set[int] = set()
    for row in access.rows:
        did = int(row.domain.id)
        if did in seen_domains:
            continue
        seen_domains.add(did)
        can_manage = admin or "domain:members:manage" in row.domain_permissions
        if not can_manage:
            continue
        items = await list_pending_join_requests(db, target_type="DOMAIN", domain_id=did)
        for item in items:
            item["domain_code"], item["domain_name"] = row.domain.code, row.domain.name
        domain_items.extend(items)
    registration_items: list[dict[str, Any]] = []
    if admin or "domain:manage" in (user.platform_permissions & PLATFORM_PERMISSION_CODES):
        registration_items = await list_domain_registrations(db, status="PENDING")
    return {
        "projects": project_items,
        "domains": domain_items,
        "domain_registrations": registration_items,
        "total": len(project_items) + len(domain_items) + len(registration_items),
    }


async def _safe_project_perms(db: AsyncSession, user: CurrentUser, project: Project) -> frozenset[str]:
    from agent_eval.core.project_scope import compute_project_permissions

    try:
        perms, _ = await compute_project_permissions(db, user, project)
    except (AppError, HTTPException):
        # 非成员 / 令牌越界等场景由 compute_project_permissions 抛 HTTPException(403)，
        # 聚合审批箱应跳过该项目而不是让整个请求 500。
        return frozenset()
    return perms


# --------------------------------------------------------------------------- #
# 新业务域注册申请
# --------------------------------------------------------------------------- #
def registration_out(row: DomainRegistrationRequest, extra: dict[str, Any] | None = None) -> dict[str, Any]:
    payload = {
        "id": row.id,
        "domain_code": row.domain_code,
        "domain_name": row.domain_name,
        "description": row.description,
        "stages": row.stages or ["DEV", "QA"],
        "reason": row.reason,
        "applicant_id": row.applicant_id,
        "status": row.status,
        "reviewer_id": row.reviewer_id,
        "review_comment": row.review_comment,
        "reviewed_at": row.reviewed_at,
        "created_domain_id": row.created_domain_id,
        "created_at": row.created_at,
    }
    if extra:
        payload.update(extra)
    return payload


async def create_domain_registration(
    db: AsyncSession,
    *,
    applicant: CurrentUser,
    domain_code: str,
    domain_name: str,
    description: str | None,
    stages: list[str] | None,
    reason: str | None,
) -> DomainRegistrationRequest:
    import re

    code = (domain_code or "").strip().lower()
    if not re.match(r"^[a-z0-9][a-z0-9-]{1,62}$", code):
        raise ValidationError("业务域编码只能包含小写字母、数字与短横线，长度 2–63")
    if not (domain_name or "").strip():
        raise ValidationError("业务域名称不能为空")
    normalized_stages = sorted({str(s).upper() for s in (stages or ["DEV", "QA"]) if str(s).upper() in {"DEV", "QA"}})
    if not normalized_stages:
        raise ValidationError("至少选择一个阶段（DEV / QA）")
    exists = (
        await db.execute(select(AgentDomain.id).where(AgentDomain.code == code))
    ).scalar_one_or_none()
    if exists is not None:
        raise ConflictError("业务域编码已存在")
    pending_same = (
        await db.execute(
            select(DomainRegistrationRequest.id).where(
                DomainRegistrationRequest.domain_code == code,
                DomainRegistrationRequest.status == "PENDING",
            )
        )
    ).scalar_one_or_none()
    if pending_same is not None:
        raise ConflictError("已有同编码的待审批注册申请")
    row = DomainRegistrationRequest(
        domain_code=code,
        domain_name=domain_name.strip()[:128],
        description=description,
        stages=normalized_stages,
        reason=reason,
        applicant_id=applicant.id,
        status="PENDING",
    )
    db.add(row)
    write_audit(
        db,
        project_id=None,
        domain_id=None,
        user=applicant,
        action="domain_registration.create",
        resource="domain_registration_request",
        resource_id=None,
        detail={"domain_code": code, "stages": normalized_stages},
    )
    await db.flush()
    await db.commit()
    return row


async def list_domain_registrations(
    db: AsyncSession, *, status: str | None = None, applicant_id: int | None = None
) -> list[dict[str, Any]]:
    conditions = []
    if status:
        conditions.append(DomainRegistrationRequest.status == status)
    if applicant_id is not None:
        conditions.append(DomainRegistrationRequest.applicant_id == applicant_id)
    rows = (
        await db.execute(
            select(DomainRegistrationRequest, SysUser)
            .join(SysUser, SysUser.id == DomainRegistrationRequest.applicant_id)
            .where(*conditions)
            .order_by(DomainRegistrationRequest.id.desc())
        )
    ).all()
    return [
        registration_out(
            row, {"applicant_username": account.username, "applicant_display_name": account.display_name}
        )
        for row, account in rows
    ]


async def cancel_domain_registration(db: AsyncSession, *, request_id: int, user: CurrentUser) -> None:
    row = await db.get(DomainRegistrationRequest, request_id)
    if row is None or row.applicant_id != user.id:
        raise NotFoundError("申请不存在")
    if row.status != "PENDING":
        raise ConflictError("仅待审批申请可以撤销")
    row.status = "CANCELLED"
    row.reviewed_at = now()
    await db.commit()


async def review_domain_registration(
    db: AsyncSession,
    *,
    request_id: int,
    action: str,
    actor: CurrentUser,
    comment: str | None = None,
) -> DomainRegistrationRequest:
    """审批通过：单事务创建 Domain + DEV/QA Project + 将申请人绑定为 DOMAIN_OWNER。"""
    if action not in {"approve", "reject"}:
        raise ValidationError("action 仅支持 approve / reject")
    row = (
        await db.execute(
            select(DomainRegistrationRequest)
            .where(DomainRegistrationRequest.id == request_id)
            .with_for_update()
        )
    ).scalar_one_or_none()
    if row is None:
        raise NotFoundError("申请不存在")
    if row.status != "PENDING":
        raise ConflictError("该申请已处理")
    if actor.is_pat and not actor.is_global_admin_token:
        raise ForbiddenError("令牌不能审批业务域注册")
    row.status = "APPROVED" if action == "approve" else "REJECTED"
    row.reviewer_id = actor.id or None
    row.review_comment = (comment or None)[:1000] if comment else None
    row.reviewed_at = now()
    if action == "approve":
        exists = (
            await db.execute(select(AgentDomain.id).where(AgentDomain.code == row.domain_code))
        ).scalar_one_or_none()
        if exists is not None:
            raise ConflictError("业务域编码已存在，无法创建")
        domain = AgentDomain(
            code=row.domain_code,
            name=row.domain_name,
            description=row.description,
            is_active=True,
        )
        db.add(domain)
        await db.flush()
        stages = row.stages or ["DEV", "QA"]
        for stage, suffix, label in (("DEV", "dev", "开发"), ("QA", "qa", "测试")):
            if stage not in stages:
                continue
            db.add(
                Project(
                    domain_id=domain.id,
                    code=f"{row.domain_code}-{suffix}",
                    name=f"{row.domain_name}{label}"[:128],
                    stage=stage,
                    description=row.description,
                    max_concurrency=5,
                    trace_retention_days=180 if stage == "QA" else 14,
                    execution_retention_days=180 if stage == "QA" else 30,
                    task_retention_days=180 if stage == "QA" else 30,
                    is_active=True,
                )
            )
        owner_role = (
            await db.execute(select(SysRole).where(SysRole.code == "DOMAIN_OWNER"))
        ).scalar_one_or_none()
        if owner_role is None:
            raise AppError("内置角色 DOMAIN_OWNER 未初始化", code="SEED_MISSING", status_code=500)
        db.add(DomainMember(domain_id=domain.id, user_id=row.applicant_id, role_id=owner_role.id))
        row.created_domain_id = domain.id
    write_audit(
        db,
        project_id=None,
        domain_id=row.created_domain_id,
        user=actor,
        action=f"domain_registration.{action}",
        resource="domain_registration_request",
        resource_id=row.id,
        detail={"domain_code": row.domain_code},
    )
    await db.commit()
    await read_cache.bump_epoch("u", row.applicant_id)
    if row.created_domain_id is not None:
        await read_cache.bump_epoch("d", row.created_domain_id)
    await read_cache.bump_epoch("overview", "global")
    return row
