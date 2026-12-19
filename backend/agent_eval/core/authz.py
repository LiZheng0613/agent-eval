"""权限依赖：平台级 + 项目级，默认拒绝。"""

from __future__ import annotations

from collections.abc import Awaitable, Callable

from fastapi import Depends, HTTPException, Request, status
from sqlalchemy.ext.asyncio import AsyncSession

from agent_eval.core.context import (
    CurrentUser,
    ProjectInfo,
    current_permissions_var,
    current_project_var,
)
from agent_eval.core.project_scope import resolve_project_for_user
from agent_eval.core.security import get_current_user
from agent_eval.db.session import get_db

_READ_METHODS = {"GET", "HEAD", "OPTIONS"}


def _forbidden() -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_403_FORBIDDEN,
        detail="没有执行该操作的权限",
    )


def _context_required() -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_400_BAD_REQUEST,
        detail="缺少项目上下文，请通过 X-Project-Id 或 X-Project-Code 指定项目",
    )


def effective_permissions(user: CurrentUser) -> frozenset[str]:
    scoped = current_permissions_var.get()
    return scoped if scoped is not None else user.permissions


def is_platform_admin(user: CurrentUser) -> bool:
    """平台管理员：SYSTEM_ADMIN 且非 PAT（PAT 永远不具备平台管理身份）。

    超管全局令牌 ``ae_adm_`` 也不走本判定：其平台权限由
    :func:`require_platform_permission` 按 ``platform_permissions ∩ token.scopes`` 收敛校验。
    """
    return bool(user.is_admin and not user.is_pat)


def has_platform_permission(user: CurrentUser, code: str) -> bool:
    """平台权限唯一真相源：仅看 ``platform_permissions``；PROJECT/USER 令牌恒拒绝。"""
    if user.is_pat and not user.is_global_admin_token:
        return False
    return code in user.platform_permissions


def require_platform_permission(code: str) -> Callable[..., Awaitable[CurrentUser]]:
    """平台级接口依赖（ARCH-001 §5.2）。

    不受 ``X-Project-Id`` 项目上下文覆盖（项目成员带项目权限也无法穿透）；
    PROJECT / USER 令牌恒拒绝；GLOBAL 超管令牌按 ``token.scopes`` 收敛后的平台权限校验。
    """

    async def _checker(user: CurrentUser = Depends(get_current_user)) -> CurrentUser:
        if not has_platform_permission(user, code):
            raise _forbidden()
        return user

    return _checker


def require_permission(code: str) -> Callable[..., Awaitable[CurrentUser]]:
    async def _checker(user: CurrentUser = Depends(get_current_user)) -> CurrentUser:
        if code not in effective_permissions(user):
            raise _forbidden()
        return user

    return _checker


def require_any(*codes: str) -> Callable[..., Awaitable[CurrentUser]]:
    async def _checker(user: CurrentUser = Depends(get_current_user)) -> CurrentUser:
        if not effective_permissions(user).intersection(codes):
            raise _forbidden()
        return user

    return _checker


def require_module_access(
    read: str, write: tuple[str, ...]
) -> Callable[..., Awaitable[CurrentUser]]:
    """按 HTTP 方法做模块级粗粒度校验。

    GET/HEAD/OPTIONS 要求读权限；其余写方法要求任一写权限。
    更细的对象级校验仍在 service 内完成。
    """

    async def _checker(
        request: Request,
        user: CurrentUser = Depends(get_current_user),
    ) -> CurrentUser:
        perms = effective_permissions(user)
        if request.method in _READ_METHODS:
            if read not in perms:
                raise _forbidden()
        elif not perms.intersection(write):
            raise _forbidden()
        return user

    return _checker


async def get_current_project(
    request: Request,
    user: CurrentUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> ProjectInfo:
    """项目级路由强制依赖：解析 Header / PAT 锁定并激活 RLS 上下文。"""
    info = current_project_var.get()
    if info is not None:
        # B-07：同步写入 Request.state，跨 BaseHTTPMiddleware 子任务可见。
        request.state.project_id = int(info.id)
        if info.domain_id is not None:
            request.state.domain_id = int(info.domain_id)
        return info
    project_id_header = request.headers.get("X-Project-Id")
    project_code_header = request.headers.get("X-Project-Code")
    if not (project_id_header or project_code_header or user.is_pat):
        from agent_eval.core.config import settings

        if not settings.default_project_code:
            raise _context_required()
    resolution = await resolve_project_for_user(
        db,
        user,
        project_id_header=project_id_header,
        project_code_header=project_code_header,
    )
    request.state.project_id = int(resolution.project.id)
    if resolution.project.domain_id is not None:
        request.state.domain_id = int(resolution.project.domain_id)
    return resolution.project


def require_project_permission(code: str) -> Callable[..., Awaitable[CurrentUser]]:
    async def _checker(
        project: ProjectInfo = Depends(get_current_project),
        user: CurrentUser = Depends(get_current_user),
    ) -> CurrentUser:
        if code not in effective_permissions(user):
            raise _forbidden()
        return user

    return _checker


def require_project_module_access(
    read: str, write: tuple[str, ...]
) -> Callable[..., Awaitable[CurrentUser]]:
    async def _checker(
        request: Request,
        project: ProjectInfo = Depends(get_current_project),
        user: CurrentUser = Depends(get_current_user),
    ) -> CurrentUser:
        perms = effective_permissions(user)
        if request.method in _READ_METHODS:
            if read not in perms:
                raise _forbidden()
        elif not perms.intersection(write):
            raise _forbidden()
        return user

    return _checker
