"""三层 RBAC 严格上下级权限偏序判定（单一真相源）。

规则约定：
1. 平台超管（``is_platform_admin(actor) == True``，即登录态 ``SYSTEM_ADMIN`` 且非受限 PAT）
   位于层级顶端，免受子集校验（仍受防自锁、内置锁定与最后管理员保护）。
2. 已有成员 / 用户 / 角色的操作（编辑、改角色、移出、停用、解锁、重置密码、升权审批）：
   目标当前权限向量必须 **严格真包含于** 操作者权限向量（``target < actor``），
   平级（相等）与交叉不覆盖均拒绝。
3. 新授角色 / 入组或升权的目标新角色 / 邀请码 / 新建角色授权：
   目标新角色权限向量必须 **包含于（低于或等于）** 操作者权限向量（``target <= actor``）。
"""

from __future__ import annotations

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from agent_eval.core.authz import is_platform_admin
from agent_eval.core.context import CurrentUser
from agent_eval.core.exceptions import AppError
from agent_eval.core.permissions import (
    ALL_PERMISSION_CODES,
    DOMAIN_PERMISSION_CODES,
    PAT_ALLOWED_PLATFORM_PERMISSIONS,
    PLATFORM_PERMISSION_CODES,
    SYSTEM_ADMIN_CODE,
)
from agent_eval.core.project_scope import (
    _role_permissions,
    compute_domain_permissions,
    compute_project_permissions,
    domain_derived_role_ids,
)
from agent_eval.models.user import SysPermission, SysRole, sys_role_permission, sys_user_role
from agent_eval.models.workspace import DomainMember, Project

AuthorityVector = tuple[frozenset[str], ...]


def is_covered_by(target: AuthorityVector, actor: AuthorityVector) -> bool:
    """目标权限向量是否完全被操作者覆盖（``target <= actor``，含相等）。"""
    return len(target) == len(actor) and all(
        t <= a for t, a in zip(target, actor, strict=True)
    )


def is_strictly_lower_than(target: AuthorityVector, actor: AuthorityVector) -> bool:
    """目标权限向量是否严格低于操作者（``target < actor``，每维 ``<=`` 且至少一维 ``<``）。"""
    return is_covered_by(target, actor) and any(
        t < a for t, a in zip(target, actor, strict=True)
    )


def actor_platform_vector(actor: CurrentUser) -> AuthorityVector:
    """操作者的平台层有效权限向量（扣除个人通知自服务权）。"""
    return (frozenset(actor.platform_permissions) - PAT_ALLOWED_PLATFORM_PERMISSIONS,)


async def user_platform_vector(
    db: AsyncSession, user_id: int
) -> tuple[bool, AuthorityVector]:
    """查询目标用户在平台层的有效权限向量，同时返回是否为活跃 SYSTEM_ADMIN。"""
    role_rows = (
        await db.execute(
            select(SysRole)
            .join(sys_user_role, sys_user_role.c.role_id == SysRole.id)
            .where(sys_user_role.c.user_id == user_id, SysRole.status == "ACTIVE")
        )
    ).scalars().all()
    if any(r.code == SYSTEM_ADMIN_CODE for r in role_rows):
        return True, (ALL_PERMISSION_CODES,)
    role_ids = [int(r.id) for r in role_rows]
    if not role_ids:
        return False, (frozenset(),)
    codes = (
        await db.execute(
            select(SysPermission.code)
            .join(
                sys_role_permission,
                sys_role_permission.c.permission_id == SysPermission.id,
            )
            .where(sys_role_permission.c.role_id.in_(role_ids))
        )
    ).scalars().all()
    platform_codes = (
        frozenset(str(c) for c in codes if c in PLATFORM_PERMISSION_CODES)
        - PAT_ALLOWED_PLATFORM_PERMISSIONS
    )
    return False, (platform_codes,)


async def role_effective_permissions(
    db: AsyncSession, role: SysRole
) -> frozenset[str]:
    """获取角色自身权限集合；若是 DOMAIN 角色，合并其有效 DEV/QA 派生角色权限。"""
    own = set(await _role_permissions(db, int(role.id), str(role.code)))
    if role.scope == "DOMAIN":
        for attr in ("dev_role_id", "qa_role_id"):
            derived_id = getattr(role, attr, None)
            if derived_id is None:
                continue
            derived = await db.get(SysRole, int(derived_id))
            if derived is not None and derived.scope == "PROJECT" and derived.status == "ACTIVE":
                own.update(
                    await _role_permissions(db, int(derived.id), str(derived.code))
                )
    return frozenset(own)


async def domain_role_vector(
    db: AsyncSession, role: SysRole
) -> AuthorityVector:
    """将 DOMAIN 角色展开为 3 维向量 ``(domain_perms, dev_perms, qa_perms)``。"""
    own_raw = await _role_permissions(db, int(role.id), str(role.code))
    dom_perms = frozenset(p for p in own_raw if p in DOMAIN_PERMISSION_CODES)
    stage_perms: list[frozenset[str]] = []
    for attr in ("dev_role_id", "qa_role_id"):
        derived_id = getattr(role, attr, None)
        perms: frozenset[str] = frozenset()
        if derived_id is not None:
            derived = await db.get(SysRole, int(derived_id))
            if derived is not None and derived.scope == "PROJECT" and derived.status == "ACTIVE":
                perms = await _role_permissions(db, int(derived.id), str(derived.code))
        stage_perms.append(perms)
    return (dom_perms, stage_perms[0], stage_perms[1])


async def domain_member_vector(
    db: AsyncSession, user_id: int, domain_id: int
) -> tuple[bool, AuthorityVector]:
    """查询用户在指定项目的 3 维权限向量 ``(domain_perms, dev_perms, qa_perms)``。

    同时返回目标用户是否具有平台活跃 ``SYSTEM_ADMIN`` 身份。
    """
    is_admin = bool(
        (
            await db.execute(
                select(SysRole.id)
                .join(sys_user_role, sys_user_role.c.role_id == SysRole.id)
                .where(
                    sys_user_role.c.user_id == user_id,
                    SysRole.code == SYSTEM_ADMIN_CODE,
                    SysRole.status == "ACTIVE",
                )
            )
        ).first()
    )
    if is_admin:
        return True, (DOMAIN_PERMISSION_CODES, ALL_PERMISSION_CODES, ALL_PERMISSION_CODES)

    member = (
        await db.execute(
            select(DomainMember, SysRole)
            .join(SysRole, SysRole.id == DomainMember.role_id)
            .where(
                DomainMember.domain_id == domain_id,
                DomainMember.user_id == user_id,
                SysRole.status == "ACTIVE",
            )
        )
    ).first()
    if member is None:
        return False, (frozenset(), frozenset(), frozenset())
    _dm, role = member
    return False, await domain_role_vector(db, role)


async def actor_domain_vector(
    db: AsyncSession, actor: CurrentUser, domain_id: int
) -> AuthorityVector:
    """计算操作者在指定项目的 3 维权限向量。"""
    if is_platform_admin(actor):
        return (DOMAIN_PERMISSION_CODES, ALL_PERMISSION_CODES, ALL_PERMISSION_CODES)
    dom_perms = await compute_domain_permissions(db, actor, domain_id)
    stage_vecs: list[frozenset[str]] = []
    for stage in ("DEV", "QA"):
        derived_ids = await domain_derived_role_ids(db, actor.id, domain_id, stage)
        merged: frozenset[str] = frozenset()
        for role_id in derived_ids:
            role = await db.get(SysRole, int(role_id))
            # A-02：二次防御性校验派生 PROJECT 角色必须活跃且作用域正确。
            if (
                role is not None
                and role.status == "ACTIVE"
                and role.scope == "PROJECT"
            ):
                merged = merged | await _role_permissions(db, int(role_id), str(role.code))
        stage_vecs.append(merged)
    return (dom_perms, stage_vecs[0], stage_vecs[1])


async def _user_context_for_id(
    db: AsyncSession, user_id: int
) -> tuple[bool, CurrentUser]:
    """为项目/团队算权构造目标用户的非 PAT CurrentUser 视图。"""
    roles_rows = (
        await db.execute(
            select(SysRole.code)
            .join(sys_user_role, sys_user_role.c.role_id == SysRole.id)
            .where(sys_user_role.c.user_id == user_id, SysRole.status == "ACTIVE")
        )
    ).scalars().all()
    role_codes = frozenset(str(c) for c in roles_rows)
    is_admin = SYSTEM_ADMIN_CODE in role_codes
    return is_admin, CurrentUser(
        id=user_id,
        username=f"u{user_id}",
        display_name=f"u{user_id}",
        roles=role_codes,
        permissions=frozenset(),
        platform_permissions=frozenset(),
        is_admin=is_admin,
        is_pat=False,
    )


async def _project_governance_flags(
    db: AsyncSession, user_id: int, project: Project
) -> frozenset[str]:
    """提取用户在所属项目上的治理标签，用于区分项目继承主管与直属团队负责人。

    ``DOMAIN_VIEWER`` 仅持 ``domain:read``，不附带团队级治理抬升，避免阻塞团队负责人
    管理同时作为项目访客的直属成员行；仅当项目角色持有写/管权限或为本阶段派生了
    ``project:members:manage`` / ``project:manage`` 时，才在当前团队享有上层项目位阶。
    """
    row = (
        await db.execute(
            select(SysRole)
            .join(DomainMember, DomainMember.role_id == SysRole.id)
            .where(
                DomainMember.domain_id == project.domain_id,
                DomainMember.user_id == user_id,
                SysRole.status == "ACTIVE",
            )
        )
    ).scalar_one_or_none()
    if row is None:
        return frozenset()
    dom_perms = await _role_permissions(db, int(row.id), str(row.code))
    gov = set(dom_perms & DOMAIN_PERMISSION_CODES) - {"domain:read"}
    derived_id = row.qa_role_id if project.stage == "QA" else row.dev_role_id
    if derived_id is not None:
        derived = await db.get(SysRole, int(derived_id))
        if derived is not None and derived.status == "ACTIVE" and derived.scope == "PROJECT":
            derived_perms = await _role_permissions(db, int(derived.id), str(derived.code))
            if {"project:members:manage", "project:manage"} & derived_perms:
                gov.add("__domain_stage_lead__")
    return frozenset(gov)


async def project_authority_vector(
    db: AsyncSession, user_id: int, project: Project, *, actor: CurrentUser | None = None
) -> tuple[bool, AuthorityVector]:
    """计算指定用户在团队内的 2 维权威向量 ``(domain_gov_flags, team_perms)``。"""
    if actor is not None:
        if is_platform_admin(actor):
            return True, (DOMAIN_PERMISSION_CODES | {"__domain_stage_lead__"}, ALL_PERMISSION_CODES)
        gov = await _project_governance_flags(db, actor.id, project) if not actor.is_pat else frozenset()
        try:
            team_perms, _ = await compute_project_permissions(db, actor, project)
        except (AppError, HTTPException):
            team_perms = frozenset()
        return False, (gov, team_perms)

    is_admin, target_user = await _user_context_for_id(db, user_id)
    if is_admin:
        return True, (DOMAIN_PERMISSION_CODES | {"__domain_stage_lead__"}, ALL_PERMISSION_CODES)
    gov = await _project_governance_flags(db, user_id, project)
    try:
        team_perms, _ = await compute_project_permissions(db, target_user, project)
    except (AppError, HTTPException):
        # A-08：目标成员仅持已禁用 PROJECT 角色时 compute_project_permissions 会抛 403；
        # 成员权威向量应视为空权限集合，确保非平台项目管理者仍可列出、改派和移除该成员。
        team_perms = frozenset()
    return False, (gov, team_perms)


async def can_manage_domain_member(
    db: AsyncSession, actor: CurrentUser, domain_id: int, target_user_id: int
) -> bool:
    """操作者是否可管理指定项目成员（编辑/移出/升权审批）。"""
    if is_platform_admin(actor):
        return True
    target_is_admin, target_vec = await domain_member_vector(db, target_user_id, domain_id)
    if target_is_admin:
        return False
    if actor.is_global_admin_token:
        # R2-A05：超管全局令牌按 domain:members:manage scope 收敛域成员管理能力。
        return "domain:members:manage" in await compute_domain_permissions(
            db, actor, domain_id
        )
    actor_vec = await actor_domain_vector(db, actor, domain_id)
    return is_strictly_lower_than(target_vec, actor_vec)


async def can_manage_project_member(
    db: AsyncSession, actor: CurrentUser, project: Project, target_user_id: int
) -> bool:
    """操作者是否可管理指定团队成员（编辑/移出/升权审批）。"""
    if is_platform_admin(actor):
        return True
    target_is_admin, target_vec = await project_authority_vector(db, target_user_id, project)
    if target_is_admin:
        return False
    if actor.is_global_admin_token:
        # R2-A05：超管全局令牌按 project:members:manage scope 收敛团队成员管理能力。
        perms, _ = await compute_project_permissions(db, actor, project)
        return "project:members:manage" in perms
    _, actor_vec = await project_authority_vector(db, actor.id, project, actor=actor)
    return is_strictly_lower_than(target_vec, actor_vec)


async def is_domain_role_grantable(
    db: AsyncSession, actor: CurrentUser, domain_id: int, role: SysRole
) -> bool:
    """操作者是否可授予该 PROJECT/DOMAIN 作用域中的 DOMAIN 角色（``<= actor``）。"""
    if is_platform_admin(actor):
        return True
    if actor.is_global_admin_token:
        # R2-A05：超管全局令牌的域角色授予能力按 domain:members:manage scope 收敛。
        return "domain:members:manage" in await compute_domain_permissions(
            db, actor, domain_id
        )
    actor_vec = await actor_domain_vector(db, actor, domain_id)
    target_vec = await domain_role_vector(db, role)
    return is_covered_by(target_vec, actor_vec)


async def is_project_role_grantable(
    db: AsyncSession, actor: CurrentUser, actor_team_perms: frozenset[str], role: SysRole
) -> bool:
    """操作者是否可授予该 PROJECT 角色（``<= actor``）。"""
    if is_platform_admin(actor):
        return True
    if actor.is_global_admin_token:
        # R2-A05：超管全局令牌的项目角色授予能力按 project:members:manage scope 收敛。
        return "project:members:manage" in actor_team_perms
    target = await _role_permissions(db, int(role.id), str(role.code))
    return target.issubset(actor_team_perms)


async def count_domain_owners(db: AsyncSession, domain_id: int, *, for_update: bool = False) -> int:
    """统计项目内活跃 DOMAIN_OWNER 数量（防删/降级最后一位负责人）。

    AUDIT-009：``for_update=True`` 时先锁定业务域父行与全部 OWNER 成员行，使并发的
    「降级 / 移出最后一名负责人」事务串行化，避免两个事务各读到 2 名 OWNER 后各自
    移除对方导致负责人归零。
    """
    if for_update:
        await lock_domain_owner_rows(db, domain_id)
    rows = await db.execute(
        select(DomainMember.id)
        .join(SysRole, SysRole.id == DomainMember.role_id)
        .where(
            DomainMember.domain_id == domain_id,
            SysRole.code == "DOMAIN_OWNER",
            SysRole.status == "ACTIVE",
        )
    )
    return len(rows.all())


async def lock_domain_owner_rows(db: AsyncSession, domain_id: int) -> None:
    """``SELECT ... FOR UPDATE`` 锁定业务域父行及其全部 DOMAIN_OWNER 成员行。"""
    from agent_eval.models.workspace import AgentDomain

    await db.execute(
        select(AgentDomain.id).where(AgentDomain.id == int(domain_id)).with_for_update()
    )
    await db.execute(
        select(DomainMember.id)
        .join(SysRole, SysRole.id == DomainMember.role_id)
        .where(
            DomainMember.domain_id == int(domain_id),
            SysRole.code == "DOMAIN_OWNER",
            SysRole.status == "ACTIVE",
        )
        .order_by(DomainMember.id.asc())
        .with_for_update(of=DomainMember)
    )
