"""角色与权限接口。"""

from __future__ import annotations

from fastapi import APIRouter, Depends, Request
from sqlalchemy.ext.asyncio import AsyncSession

from agent_eval.core.authz import require_platform_permission
from agent_eval.core.cache import read_cache
from agent_eval.core.context import CurrentUser
from agent_eval.core.security import get_current_user
from agent_eval.db.session import get_db
from agent_eval.models.user import SysRole
from agent_eval.schemas.role import (
    PermissionOut,
    RoleCreate,
    RoleDetail,
    RoleOut,
    RolePermissionsPayload,
    RoleUpdate,
)
from agent_eval.services.auth.service import (
    can_actor_manage_role,
    create_role,
    delete_role,
    get_role_detail,
    is_role_grantable_by_actor,
    list_permissions,
    list_roles,
    set_role_permissions,
    update_role,
)

router = APIRouter(
    prefix="/roles",
    tags=["角色与权限"],
    dependencies=[Depends(require_platform_permission("role:read"))],
)

_LOCKED_ROLE_CODES = frozenset({"SYSTEM_ADMIN", "PLATFORM_MEMBER"})


def _role_out(
    role: SysRole,
    user_count: int,
    seat_count: int,
    permission_count: int,
    *,
    can_manage: bool = True,
    grantable: bool = True,
) -> RoleOut:
    return RoleOut(
        id=role.id,
        code=role.code,
        name=role.name,
        description=role.description,
        data_scope=role.data_scope,
        scope=role.scope,
        is_system=role.is_system,
        status=role.status,
        user_count=user_count,
        seat_count=seat_count,
        permission_count=permission_count,
        dev_role_id=role.dev_role_id,
        qa_role_id=role.qa_role_id,
        locked=role.code in _LOCKED_ROLE_CODES,
        can_manage=can_manage,
        grantable=grantable,
    )


async def _detail_for_actor(
    db: AsyncSession,
    actor: CurrentUser,
    detail: tuple[SysRole, int, int, int, list[str]],
) -> RoleDetail:
    """AUDIT-041：写接口返回前同样真实计算 can_manage / grantable，与列表 / 详情一致。"""
    role, user_count, seat_count, permission_count, codes = detail
    return _detail(
        role,
        user_count,
        seat_count,
        permission_count,
        codes,
        can_manage=await can_actor_manage_role(db, actor, role),
        grantable=await is_role_grantable_by_actor(db, actor, role),
    )


def _detail(
    role: SysRole,
    user_count: int,
    seat_count: int,
    permission_count: int,
    codes: list[str],
    *,
    can_manage: bool = True,
    grantable: bool = True,
) -> RoleDetail:
    return RoleDetail(
        **_role_out(
            role,
            user_count,
            seat_count,
            permission_count,
            can_manage=can_manage,
            grantable=grantable,
        ).model_dump(),
        permission_codes=codes,
    )


@router.get("", response_model=list[RoleOut], summary="角色列表")
async def list_roles_api(
    actor: CurrentUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> list[RoleOut]:
    rows = await list_roles(db)
    items: list[RoleOut] = []
    for role, users, seats, permissions in rows:
        items.append(
            _role_out(
                role,
                users,
                seats,
                permissions,
                can_manage=await can_actor_manage_role(db, actor, role),
                grantable=await is_role_grantable_by_actor(db, actor, role),
            )
        )
    return items


@router.get("/{role_id}", response_model=RoleDetail, summary="角色详情")
async def get_role_api(
    role_id: int,
    actor: CurrentUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> RoleDetail:
    role, user_count, seat_count, permission_count, codes = await get_role_detail(db, role_id)
    return _detail(
        role,
        user_count,
        seat_count,
        permission_count,
        codes,
        can_manage=await can_actor_manage_role(db, actor, role),
        grantable=await is_role_grantable_by_actor(db, actor, role),
    )


def _request_meta(request: Request) -> tuple[str | None, str | None]:
    ip = request.client.host if request.client else None
    return ip, request.headers.get("user-agent")


@router.post("", response_model=RoleDetail, status_code=201, summary="创建角色")
async def create_role_api(
    payload: RoleCreate,
    request: Request,
    actor: CurrentUser = Depends(require_platform_permission("role:write")),
    db: AsyncSession = Depends(get_db),
) -> RoleDetail:
    ip, user_agent = _request_meta(request)
    role = await create_role(
        db,
        code=payload.code,
        name=payload.name,
        description=payload.description,
        data_scope=payload.data_scope,
        permission_codes=payload.permission_codes,
        actor=actor,
        scope=payload.scope,
        dev_role_id=payload.dev_role_id,
        qa_role_id=payload.qa_role_id,
        ip=ip,
        user_agent=user_agent,
        path=request.url.path,
    )
    await read_cache.bump_epoch("roles", "global")
    return await _detail_for_actor(db, actor, await get_role_detail(db, role.id))


@router.patch("/{role_id}", response_model=RoleDetail, summary="更新角色")
async def update_role_api(
    role_id: int,
    payload: RoleUpdate,
    request: Request,
    actor: CurrentUser = Depends(require_platform_permission("role:write")),
    db: AsyncSession = Depends(get_db),
) -> RoleDetail:
    ip, user_agent = _request_meta(request)
    await update_role(
        db,
        role_id=role_id,
        name=payload.name,
        description=payload.description,
        data_scope=payload.data_scope,
        status=payload.status,
        actor=actor,
        dev_role_id=payload.dev_role_id if payload.update_derived_roles else None,
        qa_role_id=payload.qa_role_id if payload.update_derived_roles else None,
        ip=ip,
        user_agent=user_agent,
        path=request.url.path,
    )
    await read_cache.bump_epoch("roles", "global")
    return await _detail_for_actor(db, actor, await get_role_detail(db, role_id))


@router.put("/{role_id}/permissions", response_model=RoleDetail, summary="设置角色权限")
async def set_role_permissions_api(
    role_id: int,
    payload: RolePermissionsPayload,
    request: Request,
    actor: CurrentUser = Depends(require_platform_permission("role:write")),
    db: AsyncSession = Depends(get_db),
) -> RoleDetail:
    ip, user_agent = _request_meta(request)
    await set_role_permissions(
        db,
        role_id=role_id,
        permission_codes=payload.permission_codes,
        actor=actor,
        ip=ip,
        user_agent=user_agent,
        path=request.url.path,
    )
    await read_cache.bump_epoch("roles", "global")
    try:
        from agent_eval.services.notifications.emitter import emit_notification_event

        await emit_notification_event(
            "admin.user_role_changed",
            actor=actor,
            resource_type="sys_role",
            resource_id=role_id,
            title="角色权限变更",
            message=(
                f"{actor.username} 更新了角色 #{role_id} 的权限集合，"
                "相关账号的实时鉴权已立即生效"
            ),
            payload={"role_id": role_id, "permission_codes": payload.permission_codes},
        )
    except Exception:
        pass
    return await _detail_for_actor(db, actor, await get_role_detail(db, role_id))


@router.delete("/{role_id}", status_code=204, summary="删除角色")
async def delete_role_api(
    role_id: int,
    request: Request,
    actor: CurrentUser = Depends(require_platform_permission("role:write")),
    db: AsyncSession = Depends(get_db),
) -> None:
    ip, user_agent = _request_meta(request)
    await delete_role(
        db,
        role_id=role_id,
        actor=actor,
        ip=ip,
        user_agent=user_agent,
        path=request.url.path,
    )
    await read_cache.bump_epoch("roles", "global")


@router.get("/permissions/catalog", response_model=list[PermissionOut], summary="权限目录")
async def permission_catalog_api(
    db: AsyncSession = Depends(get_db),
) -> list[PermissionOut]:
    rows = await list_permissions(db)
    return [PermissionOut.model_validate(row, from_attributes=True) for row in rows]
