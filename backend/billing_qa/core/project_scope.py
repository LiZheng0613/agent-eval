"""项目上下文解析：Header / PAT 锁定 / 成员角色与权限合并。"""

from __future__ import annotations

from dataclasses import dataclass

from fastapi import HTTPException, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from billing_qa.core.config import settings
from billing_qa.core.context import (
    CurrentUser,
    ProjectInfo,
    current_domain_code_var,
    current_domain_id_var,
    current_permissions_var,
    current_project_id_var,
    current_project_stage_var,
    current_project_var,
)
from billing_qa.core.permissions import PROJECT_ROLE_PERMISSIONS, SYSTEM_ADMIN_CODE
from billing_qa.db.session import apply_rls_context
from billing_qa.models.user import SysPermission, SysRole, sys_role_permission
from billing_qa.models.workspace import AgentDomain, Project, ProjectMember


@dataclass(frozen=True, slots=True)
class ProjectResolution:
    project: ProjectInfo
    permissions: frozenset[str]


def _context_required() -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_400_BAD_REQUEST,
        detail="缺少项目上下文，请通过 X-Project-Id 或 X-Project-Code 指定项目",
    )


def _forbidden(message: str = "没有访问该项目的权限") -> HTTPException:
    return HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=message)


def _scope_allows(scopes: frozenset[str], permission: str) -> bool:
    if not scopes or "*" in scopes:
        return True
    for scope in scopes:
        if scope == permission:
            return True
        if scope.endswith(":*") and permission.startswith(scope[:-1]):
            return True
    return False


async def _role_permissions(db: AsyncSession, role_id: int, role_code: str) -> frozenset[str]:
    codes = (
        await db.execute(
            select(SysPermission.code)
            .join(
                sys_role_permission,
                sys_role_permission.c.permission_id == SysPermission.id,
            )
            .where(sys_role_permission.c.role_id == role_id)
        )
    ).scalars().all()
    if codes:
        return frozenset(codes)
    return PROJECT_ROLE_PERMISSIONS.get(role_code, frozenset())


async def resolve_project_for_user(
    db: AsyncSession,
    user: CurrentUser,
    *,
    project_id_header: str | None = None,
    project_code_header: str | None = None,
    allow_default: bool = True,
) -> ProjectResolution:
    """解析并激活项目上下文，返回合并后的权限集合。"""
    raw = (project_id_header or "").strip()
    code = (project_code_header or "").strip()

    project: Project | None = None
    via_default = False
    if raw:
        if raw.isdigit():
            project = await db.get(Project, int(raw))
        else:
            project = (
                await db.execute(select(Project).where(Project.code == raw))
            ).scalar_one_or_none()
    elif code:
        project = (
            await db.execute(select(Project).where(Project.code == code))
        ).scalar_one_or_none()

    if project is None and user.is_pat and user.project_id is not None:
        project = await db.get(Project, user.project_id)
    if project is None and allow_default and settings.default_project_code:
        project = (
            await db.execute(
                select(Project).where(Project.code == settings.default_project_code)
            )
        ).scalar_one_or_none()
        via_default = project is not None

    if project is None:
        if not raw and not code and not user.is_pat:
            raise _context_required()
        raise _forbidden("项目不存在或无权访问")

    if user.is_pat and user.project_id is not None and project.id != user.project_id:
        raise _forbidden("API Token 已锁定其他项目，禁止跨项目访问")
    if not project.is_active:
        raise _forbidden("项目已停用")

    role_perms: frozenset[str] = frozenset()
    if not user.is_admin:
        row = (
            await db.execute(
                select(SysRole.id, SysRole.code, SysRole.status)
                .join(ProjectMember, ProjectMember.role_id == SysRole.id)
                .where(
                    ProjectMember.project_id == project.id,
                    ProjectMember.user_id == user.id,
                )
            )
        ).first()
        if row is None or row.status != "ACTIVE":
            # 仅本地测试的默认项目回退允许非成员进入（生产与显式项目头仍然 403）。
            if via_default and not settings.is_production:
                role_perms = frozenset()
            else:
                raise _forbidden("不是该项目的成员")
        else:
            role_perms = await _role_permissions(db, row.id, row.code)

    merged = frozenset(set(user.permissions) | set(role_perms) | {"project:read"})
    if user.token_scopes:
        merged = frozenset(p for p in merged if _scope_allows(user.token_scopes, p))
    if SYSTEM_ADMIN_CODE in user.roles and not user.is_pat:
        merged = merged | frozenset(p for p in user.permissions)

    info = ProjectInfo(
        id=project.id,
        code=project.code,
        stage=project.stage,
        domain_id=project.domain_id,
    )
    domain_code = await db.scalar(
        select(AgentDomain.code).where(AgentDomain.id == project.domain_id)
    )
    current_project_id_var.set(project.id)
    current_project_stage_var.set(project.stage)
    current_domain_id_var.set(project.domain_id)
    current_domain_code_var.set(str(domain_code) if domain_code else None)
    current_project_var.set(info)
    current_permissions_var.set(merged)
    await apply_rls_context(
        db, project.id, bypass_rls=False, domain_id=project.domain_id
    )
    return ProjectResolution(project=info, permissions=merged)
