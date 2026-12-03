"""项目上下文解析：Header / PAT 锁定 / 成员角色与权限合并。"""

from __future__ import annotations

from dataclasses import dataclass

from fastapi import HTTPException, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from billing_qa.core.asset_scope import can_manage_domain_assets
from billing_qa.core.config import settings
from billing_qa.core.context import (
    CurrentUser,
    ProjectInfo,
    can_write_domain_var,
    current_domain_code_var,
    current_domain_id_var,
    current_permissions_var,
    current_project_id_var,
    current_project_stage_var,
    current_project_var,
)
from billing_qa.core.permissions import (
    ALL_PERMISSION_CODES,
    PAT_FORBIDDEN_PERMISSIONS,
    PROJECT_ROLE_PERMISSIONS,
)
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
    # Fail-Closed：空 scopes 不授予任何权限，PAT 必须在签发时显式声明范围。
    if not scopes or "*" in scopes:
        return False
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


async def compute_project_permissions(
    db: AsyncSession,
    user: CurrentUser,
    project: Project,
    *,
    via_default: bool = False,
) -> tuple[frozenset[str], bool]:
    """计算用户在指定项目内的真实权限集合与业务域写权（无副作用）。

    ``/workspaces/my`` 与请求解析共用该函数，保证前端拿到的权限与真实鉴权一致。
    """
    from billing_qa.core.authz import is_platform_admin

    platform_admin = is_platform_admin(user)
    if platform_admin:
        merged: frozenset[str] = ALL_PERMISSION_CODES
    else:
        row = (
            await db.execute(
                select(SysRole.id, SysRole.code, SysRole.status)
                .join(ProjectMember, ProjectMember.role_id == SysRole.id)
                .where(
                    ProjectMember.project_id == project.id,
                    ProjectMember.user_id == user.id,
                    SysRole.scope == "PROJECT",
                )
            )
        ).first()
        if row is None or row.status != "ACTIVE":
            if via_default and not settings.is_production and not user.is_pat:
                role_perms = frozenset()
            else:
                raise _forbidden("不是该项目的成员")
        else:
            role_perms = await _role_permissions(db, row.id, row.code)
        # 非平台管理员（含任意 PAT）进入项目后，业务权限严格来源于项目成员角色；
        # 仅对非 PAT 保留平台级只读审计权，绝不并入业务写权。
        platform_keep = (
            (user.permissions & {"audit:read"}) if not user.is_pat else frozenset()
        )
        merged = frozenset(set(role_perms) | set(platform_keep) | {"project:read"})

    if user.is_pat:
        # Fail-Closed：PAT 必须有非空 scopes，且强制剔除平台/项目管理特权。
        if not user.token_scopes:
            merged = frozenset()
        else:
            merged = frozenset(
                p
                for p in merged
                if p not in PAT_FORBIDDEN_PERMISSIONS
                and _scope_allows(user.token_scopes, p)
            )

    can_write_domain = not user.is_pat and (
        platform_admin
        or await can_manage_domain_assets(db, user, project.domain_id)
    )
    return merged, can_write_domain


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

    domain = await db.get(AgentDomain, project.domain_id)
    if domain is None or not domain.is_active:
        raise _forbidden("项目或所属业务域已停用")
    if not project.is_active:
        raise _forbidden("项目已停用")

    merged, can_write_domain = await compute_project_permissions(
        db, user, project, via_default=via_default
    )

    info = ProjectInfo(
        id=project.id,
        code=project.code,
        stage=project.stage,
        domain_id=project.domain_id,
    )
    current_project_id_var.set(project.id)
    current_project_stage_var.set(project.stage)
    current_domain_id_var.set(project.domain_id)
    current_domain_code_var.set(str(domain.code) if domain.code else None)
    current_project_var.set(info)
    current_permissions_var.set(merged)
    can_write_domain_var.set(can_write_domain)
    await apply_rls_context(
        db,
        project.id,
        bypass_rls=False,
        domain_id=project.domain_id,
        can_write_domain=can_write_domain,
    )
    return ProjectResolution(project=info, permissions=merged)
