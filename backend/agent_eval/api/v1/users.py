"""用户管理接口。"""

from __future__ import annotations

from fastapi import APIRouter, Depends, Query, Request
from sqlalchemy.ext.asyncio import AsyncSession

from agent_eval.core.authz import (
    effective_permissions,
    is_platform_admin,
    require_platform_permission,
)
from agent_eval.core.cache import read_cache
from agent_eval.core.context import CurrentUser
from agent_eval.core.exceptions import ForbiddenError
from agent_eval.core.security import get_current_user
from agent_eval.db.session import get_db
from agent_eval.models.user import SysRole, SysUser
from agent_eval.schemas.common import Page
from agent_eval.schemas.user import (
    DomainMembership,
    ProjectMembership,
    ResetPasswordOut,
    RoleAssignment,
    RoleBrief,
    UserCreate,
    UserDetail,
    UserDomainRolesPayload,
    UserOut,
    UserUpdate,
)
from agent_eval.services.auth.service import (
    can_actor_manage_user,
    create_user,
    get_user_detail,
    list_users,
    membership_counts_for_users,
    reset_password,
    set_user_domain_roles,
    set_user_roles,
    unlock_user,
    update_user,
    user_domain_assignments,
    user_project_assignments,
)

router = APIRouter(
    prefix="/users",
    tags=["用户管理"],
)


def _role_brief(role: SysRole) -> RoleBrief:
    return RoleBrief(id=role.id, code=role.code, name=role.name, scope=role.scope)


def _user_out(
    user: SysUser,
    roles: list[SysRole],
    detail: bool = False,
    *,
    domain_count: int = 0,
    project_count: int = 0,
    domains: list[DomainMembership] | None = None,
    projects: list[ProjectMembership] | None = None,
    can_manage: bool = True,
) -> UserOut:
    payload = {
        "id": user.id,
        "username": user.username,
        "display_name": user.display_name,
        "email": user.email,
        "phone": user.phone,
        "status": user.status,
        "roles": [_role_brief(role) for role in roles],
        "last_login_at": user.last_login_at,
        "created_at": user.created_at,
        "must_change_password": user.must_change_password,
        "domain_count": domain_count,
        "project_count": project_count,
        "can_manage": can_manage,
    }
    if detail:
        return UserDetail(
            **payload,
            last_login_ip=user.last_login_ip,
            created_by=user.created_by,
            updated_at=user.updated_at,
            domains=domains or [],
            projects=projects or [],
        )
    return UserOut(**payload)


async def _memberships(db: AsyncSession, user_id: int) -> tuple[list[DomainMembership], list[ProjectMembership]]:
    domains = [
        DomainMembership(
            domain_id=int(domain.id),
            domain_code=str(domain.code),
            domain_name=str(domain.name),
            role_id=int(role.id),
            role_code=str(role.code),
            role_name=str(role.name),
        )
        for _member, domain, role in await user_domain_assignments(db, user_id)
    ]
    projects = [
        ProjectMembership(
            project_id=int(project.id),
            project_code=str(project.code),
            project_name=str(project.name),
            stage=str(project.stage),
            role_id=int(role.id),
            role_code=str(role.code),
            role_name=str(role.name),
        )
        for _member, project, role in await user_project_assignments(db, user_id)
    ]
    return domains, projects


def _request_meta(request: Request) -> tuple[str | None, str | None, str]:
    ip = request.client.host if request.client else None
    return ip, request.headers.get("user-agent"), request.url.path


def _actor_can_read_user_detail(actor: CurrentUser) -> bool:
    """R1-01：调用者是否具备读取完整 UserDetail 的 ``user:read`` 口径。"""
    if is_platform_admin(actor):
        return True
    wanted = {"user:read", "user:*"}
    if wanted.intersection(effective_permissions(actor)):
        return True
    if wanted.intersection(actor.permissions):
        return True
    if wanted.intersection(actor.platform_permissions):
        return True
    return bool(wanted.intersection(actor.token_scopes or frozenset()))


def _minimal_user_detail(
    user: SysUser,
    *,
    domains: list[DomainMembership],
) -> UserDetail:
    """无 ``user:read`` 时仅返回域角色变更所需最小字段（隐藏邮箱/手机/平台角色/项目）。"""
    return UserDetail(
        id=user.id,
        username=user.username,
        display_name=user.display_name,
        email=None,
        phone=None,
        status=user.status,
        roles=[],
        last_login_at=None,
        created_at=None,
        must_change_password=False,
        domain_count=len(domains),
        project_count=0,
        can_manage=False,
        last_login_ip=None,
        created_by=None,
        updated_at=None,
        domains=domains,
        projects=[],
    )


@router.get(
    "",
    response_model=Page[UserOut],
    summary="用户列表",
    dependencies=[Depends(require_platform_permission("user:read"))],
)
async def list_users_api(
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
    keyword: str | None = Query(default=None, max_length=64),
    status: str | None = Query(default=None),
    role_id: int | None = Query(default=None),
    actor: CurrentUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> Page[UserOut]:
    rows, total = await list_users(
        db,
        page=page,
        page_size=page_size,
        keyword=keyword or None,
        status=status or None,
        role_id=role_id,
    )
    counts = await membership_counts_for_users(db, [user.id for user, _ in rows])
    items: list[UserOut] = []
    for user, roles in rows:
        manageable = await can_actor_manage_user(db, actor, user.id)
        items.append(
            _user_out(
                user,
                roles,
                domain_count=counts.get(user.id, (0, 0))[0],
                project_count=counts.get(user.id, (0, 0))[1],
                can_manage=manageable,
            )
        )
    return Page(
        items=items,
        total=total,
        page=page,
        page_size=page_size,
    )


@router.post(
    "",
    response_model=UserDetail,
    status_code=201,
    summary="创建用户",
    dependencies=[Depends(require_platform_permission("user:read"))],
)
async def create_user_api(
    payload: UserCreate,
    request: Request,
    actor: CurrentUser = Depends(require_platform_permission("user:write")),
    db: AsyncSession = Depends(get_db),
) -> UserDetail:
    # 受限超管令牌（ae_adm_）不具备平台管理身份：必须同时持有 role:assign 且目标角色权限不超出自身
    if payload.role_ids and not is_platform_admin(actor) and "role:assign" not in actor.platform_permissions:
        raise ForbiddenError("创建用户并指定角色需要 role:assign 权限")
    ip, user_agent, path = _request_meta(request)
    user, roles = await create_user(
        db,
        username=payload.username,
        display_name=payload.display_name,
        email=payload.email,
        phone=payload.phone,
        password=payload.password,
        role_ids=payload.role_ids,
        actor=actor,
        ip=ip,
        user_agent=user_agent,
        path=path,
    )
    await read_cache.bump_epoch("u", user.id)
    domains, projects = await _memberships(db, user.id)
    return _user_out(user, roles, detail=True, domains=domains, projects=projects)


@router.get(
    "/{user_id}",
    response_model=UserDetail,
    summary="用户详情（含领域 / 直属项目归属）",
    dependencies=[Depends(require_platform_permission("user:read"))],
)
async def get_user_api(
    user_id: int,
    actor: CurrentUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> UserDetail:
    user, roles = await get_user_detail(db, user_id)
    domains, projects = await _memberships(db, user_id)
    manageable = await can_actor_manage_user(db, actor, user.id)
    return _user_out(
        user,
        roles,
        detail=True,
        domain_count=len(domains),
        project_count=len(projects),
        domains=domains,
        projects=projects,
        can_manage=manageable,
    )


@router.patch("/{user_id}", response_model=UserDetail, summary="更新用户", dependencies=[Depends(require_platform_permission("user:read"))])
async def update_user_api(
    user_id: int,
    payload: UserUpdate,
    request: Request,
    actor: CurrentUser = Depends(require_platform_permission("user:write")),
    db: AsyncSession = Depends(get_db),
) -> UserDetail:
    ip, user_agent, path = _request_meta(request)
    user = await update_user(
        db,
        user_id=user_id,
        display_name=payload.display_name,
        email=payload.email,
        phone=payload.phone,
        status=payload.status,
        actor=actor,
        ip=ip,
        user_agent=user_agent,
        path=path,
    )
    await read_cache.bump_epoch("u", user.id)
    roles = await _roles_for_user(db, user.id)
    domains, projects = await _memberships(db, user.id)
    return _user_out(user, roles, detail=True, domain_count=len(domains), project_count=len(projects), domains=domains, projects=projects)


@router.put("/{user_id}/roles", response_model=UserDetail, summary="分配平台角色", dependencies=[Depends(require_platform_permission("user:read"))])
async def set_roles_api(
    user_id: int,
    payload: RoleAssignment,
    request: Request,
    actor: CurrentUser = Depends(require_platform_permission("role:assign")),
    db: AsyncSession = Depends(get_db),
) -> UserDetail:
    ip, user_agent, path = _request_meta(request)
    roles = await set_user_roles(
        db,
        user_id=user_id,
        role_ids=payload.role_ids,
        actor=actor,
        ip=ip,
        user_agent=user_agent,
        path=path,
    )
    await read_cache.bump_epoch("u", user_id)
    await read_cache.bump_epoch("roles", "global")
    user, _ = await get_user_detail(db, user_id)
    domains, projects = await _memberships(db, user_id)
    return _user_out(user, roles, detail=True, domain_count=len(domains), project_count=len(projects), domains=domains, projects=projects)


@router.put(
    "/{user_id}/domain-roles",
    response_model=UserDetail,
    summary="一键批量设置用户的多业务域角色（员工 → 主管提拔通道）",
)
async def set_domain_roles_api(
    user_id: int,
    payload: UserDomainRolesPayload,
    request: Request,
    actor: CurrentUser = Depends(require_platform_permission("domain:manage")),
    db: AsyncSession = Depends(get_db),
) -> UserDetail:
    ip, user_agent, path = _request_meta(request)
    await set_user_domain_roles(
        db,
        user_id=user_id,
        assignments=[(item.domain_id, item.role_id) for item in payload.assignments],
        actor=actor,
        ip=ip,
        user_agent=user_agent,
        path=path,
    )
    await read_cache.bump_epoch("u", user_id)
    for item in payload.assignments:
        await read_cache.bump_epoch("d", item.domain_id)
    user, roles = await get_user_detail(db, user_id)
    domains, projects = await _memberships(db, user_id)
    if not _actor_can_read_user_detail(actor):
        return _minimal_user_detail(user, domains=domains)
    return _user_out(user, roles, detail=True, domain_count=len(domains), project_count=len(projects), domains=domains, projects=projects)


@router.post(
    "/{user_id}/reset-password",
    response_model=ResetPasswordOut,
    summary="重置密码",
    dependencies=[Depends(require_platform_permission("user:read"))],
)
async def reset_password_api(
    user_id: int,
    request: Request,
    actor: CurrentUser = Depends(require_platform_permission("user:reset_password")),
    db: AsyncSession = Depends(get_db),
) -> ResetPasswordOut:
    ip, user_agent, path = _request_meta(request)
    temp = await reset_password(
        db,
        user_id=user_id,
        actor=actor,
        ip=ip,
        user_agent=user_agent,
        path=path,
    )
    await read_cache.bump_epoch("u", user_id)
    return ResetPasswordOut(temp_password=temp)


@router.post("/{user_id}/unlock", response_model=UserDetail, summary="解锁账号", dependencies=[Depends(require_platform_permission("user:read"))])
async def unlock_user_api(
    user_id: int,
    request: Request,
    actor: CurrentUser = Depends(require_platform_permission("user:write")),
    db: AsyncSession = Depends(get_db),
) -> UserDetail:
    ip, user_agent, path = _request_meta(request)
    user = await unlock_user(
        db,
        user_id=user_id,
        actor=actor,
        ip=ip,
        user_agent=user_agent,
        path=path,
    )
    await read_cache.bump_epoch("u", user.id)
    roles = await _roles_for_user(db, user.id)
    domains, projects = await _memberships(db, user.id)
    return _user_out(user, roles, detail=True, domain_count=len(domains), project_count=len(projects), domains=domains, projects=projects)


async def _roles_for_user(db: AsyncSession, user_id: int) -> list[SysRole]:
    from agent_eval.services.auth.service import roles_for_users

    mapping = await roles_for_users(db, [user_id])
    return mapping.get(user_id, [])
