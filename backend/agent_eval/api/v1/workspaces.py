"""两级空间管理：Domain / Project / Member / Project-Scoped PAT。"""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from pydantic import BaseModel, Field, model_validator
from sqlalchemy import case, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from agent_eval.core.audit import write_audit
from agent_eval.core.authz import is_platform_admin, require_platform_permission
from agent_eval.core.cache import read_cache
from agent_eval.core.client_ip import resolve_client_ip
from agent_eval.core.config import settings
from agent_eval.core.context import CurrentUser
from agent_eval.core.control_store import control_store
from agent_eval.core.exceptions import (
    AppError,
    ConflictError,
    ForbiddenError,
    NotFoundError,
    ValidationError,
)
from agent_eval.core.permissions import ALL_PERMISSION_CODES
from agent_eval.core.project_scope import compute_domain_permissions, compute_project_permissions
from agent_eval.core.rbac_hierarchy import (
    can_manage_project_member,
    is_domain_role_grantable,
    is_project_role_grantable,
)
from agent_eval.core.schedule_time import normalize_local
from agent_eval.core.search import keyword_condition
from agent_eval.core.security import get_current_user
from agent_eval.db.base import now
from agent_eval.db.session import get_db, open_bypass_session
from agent_eval.models.approval import ApprovalRequest
from agent_eval.models.user import SysRole, SysUser
from agent_eval.models.workspace import (
    AgentDomain,
    DomainMember,
    Project,
    ProjectInvite,
    ProjectMember,
    SysApiToken,
)
from agent_eval.schemas.user import UserOptionOut
from agent_eval.services.maintenance.retention import RetentionPolicy
from agent_eval.services.workspaces.access import resolve_workspace_access
from agent_eval.services.workspaces.onboarding import (
    active_system_admin_user_ids_subquery,
    cascade_domain_deactivated,
    cascade_project_deactivated,
    complete_pending_access_approvals,
    complete_pending_join_approvals,
    create_invite,
    invite_out,
    is_active_system_admin,
    list_domain_members,
    list_invites,
    lock_project_row_for_update,
    lock_user_rows_for_update,
    redeem_invite_code,
    remove_domain_member,
    revoke_invite,
    revoke_invites_created_by,
    search_member_candidates,
    sync_tokens_after_membership_change,
    upsert_domain_member,
)

router = APIRouter(prefix="/workspaces", tags=["工作空间"])

PAT_PREFIX = "ae_pat_"


def _request_meta(request: Request) -> tuple[str | None, str | None, str]:
    ip = resolve_client_ip(request)
    return ip, request.headers.get("user-agent"), request.url.path


class DomainCreate(BaseModel):
    code: str = Field(pattern=r"^[a-z0-9][a-z0-9-]{1,62}$")
    name: str = Field(min_length=1, max_length=128)
    description: str | None = None
    provision_default_projects: bool = True


class DomainUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=128)
    description: str | None = None
    is_active: bool | None = None


class ProjectCreate(BaseModel):
    domain_id: int
    code: str = Field(pattern=r"^[a-z0-9][a-z0-9-]{1,62}$")
    name: str = Field(min_length=1, max_length=128)
    stage: str = Field(pattern=r"^(DEV|QA)$")
    description: str | None = None
    max_concurrency: int = Field(default=5, ge=1, le=2000)
    trace_retention_days: int = Field(default=14, ge=1, le=3650)
    execution_retention_days: int = Field(default=30, ge=1, le=3650)
    task_retention_days: int = Field(default=30, ge=1, le=3650)

    @model_validator(mode="after")
    def _retention_order(self) -> ProjectCreate:
        # AUDIT-026：跨字段校验 TASK ≥ EXECUTION ≥ TRACE，非法组合在入口即 422，
        # 不再等到每日清理循环里让 RetentionPolicy.validate() 把全平台清理打断。
        message = retention_order_error(
            self.trace_retention_days,
            self.execution_retention_days,
            self.task_retention_days,
        )
        if message:
            raise ValueError(message)
        return self


class ProjectUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=128)
    description: str | None = None
    max_concurrency: int | None = Field(default=None, ge=1, le=2000)
    trace_retention_days: int | None = Field(default=None, ge=1, le=3650)
    execution_retention_days: int | None = Field(default=None, ge=1, le=3650)
    task_retention_days: int | None = Field(default=None, ge=1, le=3650)
    is_active: bool | None = None


def retention_order_error(trace_days: int, execution_days: int, task_days: int) -> str | None:
    """AUDIT-026：项目留存窗口必须满足 TASK ≥ EXECUTION ≥ TRACE（与清理策略同口径）。"""
    if execution_days < trace_days:
        return (
            "EXECUTION_RETENTION_DAYS 不能小于 TRACE_RETENTION_DAYS"
            f"（trace={trace_days}, execution={execution_days}）"
        )
    if task_days < execution_days:
        return (
            "TASK_RETENTION_DAYS 不能小于 EXECUTION_RETENTION_DAYS"
            f"（execution={execution_days}, task={task_days}）"
        )
    return None


def validate_retention_order(trace_days: int, execution_days: int, task_days: int) -> None:
    message = retention_order_error(trace_days, execution_days, task_days)
    if message:
        raise ValidationError(message)


class MemberCreate(BaseModel):
    user_id: int
    role_code: str | None = None
    role_id: int | None = None


class MemberUpdate(BaseModel):
    role_code: str | None = None
    role_id: int | None = None


class TokenCreate(BaseModel):
    name: str = Field(min_length=1, max_length=128)
    scopes: list[str] = Field(min_length=1)
    expires_at: datetime | None = None
    # MCP-09：项目令牌同样必须设置有效期，支持按天数声明
    expires_in_days: float | None = Field(default=None, gt=0, le=365)


async def reject_non_global_token(
    user: CurrentUser = Depends(get_current_user),
) -> CurrentUser:
    """入驻 / 邀请码 / 申请 / 新域注册 / 令牌等身份敏感接口：PROJECT / USER 令牌一律 403。

    仅超管全局令牌 ``ae_adm_`` 可继续进入后续权限校验（受 ``token.scopes`` 收敛）。
    """
    if user.is_pat and not user.is_global_admin_token:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="API 令牌不能执行该操作，请使用登录会话")
    return user


def _domain_out(domain: AgentDomain) -> dict:
    return {
        "id": domain.id,
        "code": domain.code,
        "name": domain.name,
        "description": domain.description,
        "is_active": domain.is_active,
    }


def _project_out(
    project: Project,
    role_code: str | None = None,
    permissions: list[str] | None = None,
    can_manage_domain: bool | None = None,
    *,
    role_name: str | None = None,
    role_source: str | None = None,
) -> dict:
    return {
        "id": project.id,
        "domain_id": project.domain_id,
        "code": project.code,
        "name": project.name,
        "stage": project.stage,
        "description": project.description,
        "max_concurrency": project.max_concurrency,
        "trace_retention_days": project.trace_retention_days,
        "execution_retention_days": project.execution_retention_days,
        "task_retention_days": project.task_retention_days,
        "is_active": project.is_active,
        "role": role_code,
        "role_name": role_name,
        "role_source": role_source,
        "permissions": sorted(permissions) if permissions is not None else None,
        "can_manage_domain": can_manage_domain,
    }


async def _project_role(db: AsyncSession, project_id: int, user_id: int) -> str | None:
    return await db.scalar(
        select(SysRole.code)
        .join(ProjectMember, ProjectMember.role_id == SysRole.id)
        .where(
            ProjectMember.project_id == project_id,
            ProjectMember.user_id == user_id,
            SysRole.status == "ACTIVE",
        )
    )


def _is_user_scoped_pat(user: CurrentUser) -> bool:
    """A1-03：严格按 token_scope_type 判断 USER PAT（忽略请求头绑定的 project_id）。"""
    scope_type = str(getattr(user, "token_scope_type", "") or "").strip().upper()
    if scope_type:
        return scope_type == "USER"
    if getattr(user, "is_global_admin_token", False):
        return False
    return getattr(user, "allowed_project_ids", None) is not None


def _workspace_access_user(user: CurrentUser) -> CurrentUser:
    """A1-03：USER PAT 的 /workspaces/my 不受请求头绑定项目收窄。

    ``resolve_workspace_access`` 仍以 ``user.project_id is not None`` 作为项目锁；
    在受管范围内传入 ``project_id=None`` 副本，使 USER 令牌按
    ``allowed_project_ids`` 白名单返回全部可见项目（不改写其它路由的项目上下文）。
    """
    if user.is_pat and _is_user_scoped_pat(user) and user.project_id is not None:
        return replace(user, project_id=None)
    return user


def _assert_pat_project_lock(user: CurrentUser, project: Project) -> None:
    """AUDIT-008 / A1-03：PROJECT 令牌单项目锁定对路径参数同样生效。

    ``_bind_request_project`` 只校验 ``X-Project-Id`` 指向的项目；按路径参数另起炉灶的
    接口（成员列表 / 候选成员 / 调整配置等）若不复查锁定，持锁定团队 A 令牌的用户
    仍可读取其同时所属团队 B 的成员信息。USER 令牌按 ``allowed_project_ids`` 白名单
    由 ``compute_project_permissions`` 校验，不视为单项目锁定的 PROJECT 令牌。
    """
    scope_type = str(getattr(user, "token_scope_type", "") or "").strip().upper()
    legacy_project_lock = not scope_type and getattr(user, "allowed_project_ids", None) is None
    is_project_locked = user.is_pat and not user.is_global_admin_token and (
        scope_type == "PROJECT" or legacy_project_lock
    )
    if is_project_locked and user.project_id is not None and int(project.id) != int(user.project_id):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="项目级令牌已锁定到指定项目，不能访问其他项目",
        )


async def _load_manageable_project(
    db: AsyncSession, project_id: int, user: CurrentUser, permission: str
) -> Project:
    """按项目路径解析并校验权限（不以 X-Project-Id 为准）。"""
    project = await db.get(Project, project_id)
    if project is None:
        raise NotFoundError("项目不存在")
    _assert_pat_project_lock(user, project)
    if is_platform_admin(user):
        return project
    domain = await db.get(AgentDomain, project.domain_id)
    if domain is None or not domain.is_active or not project.is_active:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN, detail="项目或所属业务域已停用"
        )
    perms, _ = await compute_project_permissions(db, user, project)
    if permission not in perms:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN, detail="没有执行该操作的权限"
        )
    return project


async def _count_owners(db: AsyncSession, project_id: int, *, for_update: bool = False) -> int:
    """项目内活跃 PROJECT_OWNER 数量；``for_update=True`` 时锁定父行与 OWNER 成员行（AUDIT-009）。"""
    if for_update:
        await db.execute(select(Project.id).where(Project.id == project_id).with_for_update())
    stmt = (
        select(ProjectMember.id, SysRole.code)
        .join(SysRole, SysRole.id == ProjectMember.role_id)
        .where(
            ProjectMember.project_id == project_id,
            SysRole.code == "PROJECT_OWNER",
            SysRole.status == "ACTIVE",
        )
        .order_by(ProjectMember.id.asc())
    )
    if for_update:
        stmt = stmt.with_for_update(of=ProjectMember)
    return len((await db.execute(stmt)).all())


@router.get("/my", summary="我的业务域与项目（三层合并）")
async def my_workspaces(
    include_inactive: bool = Query(default=False),
    db: AsyncSession = Depends(get_db),
    user: CurrentUser = Depends(get_current_user),
) -> dict:
    """ARCH-001 §9.3：返回三层合并后的可见领域与项目（含 ``role_source`` / ``role_name`` / 域治理权限）。"""
    admin_like = is_platform_admin(user) or bool(
        getattr(user, "is_global_admin_token", False)
    )
    if include_inactive and not admin_like:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="仅平台管理员可查看已停用业务域与项目",
        )
    access = await resolve_workspace_access(
        db, _workspace_access_user(user), include_inactive=include_inactive
    )
    domains: dict[int, dict] = {}
    for row in access.rows:
        project, domain = row.project, row.domain
        if is_platform_admin(user):
            permissions: frozenset[str] = ALL_PERMISSION_CODES
            can_manage_domain = True
        else:
            try:
                permissions, can_manage_domain = await compute_project_permissions(
                    db, user, project
                )
            except HTTPException:
                permissions = frozenset({"project:read"})
                can_manage_domain = False
        entry = domains.get(domain.id)
        if entry is None:
            entry = {
                "domain": _domain_out(domain),
                "projects": [],
                "domain_role": row.domain_role_code,
                "domain_role_name": row.domain_role_name,
                "domain_permissions": sorted(row.domain_permissions),
            }
            domains[domain.id] = entry
        entry["projects"].append(
            _project_out(
                project,
                row.role_code,
                permissions=permissions,
                can_manage_domain=can_manage_domain,
                role_name=row.role_name,
                role_source=row.role_source,
            )
        )
    return {
        "domains": list(domains.values()),
        "current_project_id": user.project_id,
        "has_domain_role": bool(access.domain_role_codes),
    }


@router.post("/domains", status_code=201, summary="新建业务域")
async def create_domain(
    payload: DomainCreate,
    request: Request,
    db: AsyncSession = Depends(get_db),
    user: CurrentUser = Depends(require_platform_permission("domain:manage")),
) -> dict:
    ip, user_agent, path = _request_meta(request)
    exists = (
        await db.execute(select(AgentDomain.id).where(AgentDomain.code == payload.code))
    ).scalar_one_or_none()
    if exists:
        raise ConflictError(f"业务域编码 {payload.code} 已存在")
    domain = AgentDomain(
        code=payload.code,
        name=payload.name,
        description=payload.description,
        is_active=True,
    )
    db.add(domain)
    await db.flush()
    # ARCH-001 §6.2：创建人自动绑定为该业务域 DOMAIN_OWNER（平台管理员创建时同样绑定，便于治理）
    owner_role = (
        await db.execute(select(SysRole).where(SysRole.code == "DOMAIN_OWNER"))
    ).scalar_one_or_none()
    if owner_role is not None:
        db.add(DomainMember(domain_id=domain.id, user_id=user.id, role_id=owner_role.id))
    projects: list[Project] = []
    if payload.provision_default_projects:
        for stage, suffix, label in (("DEV", "dev", "开发"), ("QA", "qa", "测试")):
            is_qa = stage == "QA"
            project = Project(
                domain_id=domain.id,
                code=f"{payload.code}-{suffix}",
                name=f"{payload.name}{label}",
                stage=stage,
                max_concurrency=5,
                trace_retention_days=180 if is_qa else 14,
                execution_retention_days=180 if is_qa else 30,
                task_retention_days=180 if is_qa else 30,
                is_active=True,
            )
            db.add(project)
            projects.append(project)
        await db.flush()
    # R2-A09：业务域创建/停用/变更必须落审计（含操作者、IP、UA、路径与前后值）。
    write_audit(
        db,
        project_id=None,
        domain_id=domain.id,
        user=user,
        action="domain.create",
        resource="domain",
        resource_id=domain.id,
        detail={
            "after": {
                "code": domain.code,
                "name": domain.name,
                "description": domain.description,
                "is_active": domain.is_active,
            },
            "provisioned_project_ids": [int(item.id) for item in projects],
            "actor": user.username,
            "ip": ip,
            "user_agent": user_agent,
            "path": path,
        },
        method="POST",
        path=path,
        ip=ip,
        user_agent=user_agent,
        status_code=201,
    )
    await db.commit()
    await read_cache.bump_epoch("d", domain.id)
    await read_cache.bump_epoch("overview", "global")
    return {
        "domain": _domain_out(domain),
        "projects": [_project_out(item) for item in projects],
    }


@router.patch("/domains/{domain_id}", summary="更新业务域")
async def update_domain(
    domain_id: int,
    payload: DomainUpdate,
    request: Request,
    db: AsyncSession = Depends(get_db),
    user: CurrentUser = Depends(require_platform_permission("domain:manage")),
) -> dict:
    ip, user_agent, path = _request_meta(request)
    domain = await db.get(AgentDomain, domain_id)
    if domain is None:
        raise NotFoundError("业务域不存在")
    updates = payload.model_dump(exclude_unset=True)
    if "code" in updates:
        raise ValidationError("业务域编码创建后不可修改")
    before = {
        "name": domain.name,
        "description": domain.description,
        "is_active": domain.is_active,
    }
    for key, value in updates.items():
        setattr(domain, key, value)
    cascade_counts: dict[str, int] | None = None
    if updates.get("is_active") is False and before["is_active"] is not False:
        # R2-D03：域停用同事务吊销范围 PROJECT PAT / 邀请码并 STALE 在途审批。
        cascade_counts = await cascade_domain_deactivated(
            db, domain_id=domain.id, actor=user, reason="domain_deactivated"
        )
    after = {
        "name": domain.name,
        "description": domain.description,
        "is_active": domain.is_active,
    }
    audit_detail: dict[str, object] = {
        "before": before,
        "after": after,
        "actor": user.username,
        "ip": ip,
        "user_agent": user_agent,
        "path": path,
    }
    if cascade_counts is not None:
        audit_detail["cascade"] = cascade_counts
    write_audit(
        db,
        project_id=None,
        domain_id=domain.id,
        user=user,
        action="domain.update",
        resource="domain",
        resource_id=domain.id,
        detail=audit_detail,
        method="PATCH",
        path=path,
        ip=ip,
        user_agent=user_agent,
        status_code=200,
    )
    await db.commit()
    await read_cache.bump_epoch("d", domain_id)
    await read_cache.bump_epoch("overview", "global")
    return _domain_out(domain)


@router.get("/projects", summary="项目列表（三层合并）")
async def list_projects(
    db: AsyncSession = Depends(get_db),
    user: CurrentUser = Depends(get_current_user),
) -> list[dict]:
    access = await resolve_workspace_access(db, _workspace_access_user(user))
    return [
        _project_out(row.project, row.role_code, role_name=row.role_name, role_source=row.role_source)
        for row in access.rows
    ]


@router.post("/projects", status_code=201, summary="新建项目")
async def create_project(
    payload: ProjectCreate,
    request: Request,
    db: AsyncSession = Depends(get_db),
    user: CurrentUser = Depends(require_platform_permission("domain:manage")),
) -> dict:
    ip, user_agent, path = _request_meta(request)
    domain = await db.get(AgentDomain, payload.domain_id)
    if domain is None:
        raise NotFoundError("业务域不存在")
    exists = (
        await db.execute(select(Project.id).where(Project.code == payload.code))
    ).scalar_one_or_none()
    if exists:
        raise ConflictError(f"项目编码 {payload.code} 已存在")
    stage_exists = (
        await db.execute(
            select(Project.id).where(
                Project.domain_id == payload.domain_id,
                Project.stage == payload.stage,
            )
        )
    ).scalar_one_or_none()
    if stage_exists:
        raise ConflictError("该业务域下此阶段项目已存在")
    project = Project(**payload.model_dump())
    db.add(project)
    await db.flush()
    # R2-A09：项目创建审计（含前后值/操作者/IP/UA/path）。
    write_audit(
        db,
        project_id=project.id,
        domain_id=project.domain_id,
        user=user,
        action="project.create",
        resource="project",
        resource_id=project.id,
        detail={
            "after": {
                "code": project.code,
                "name": project.name,
                "stage": project.stage,
                "description": project.description,
                "max_concurrency": project.max_concurrency,
                "trace_retention_days": project.trace_retention_days,
                "execution_retention_days": project.execution_retention_days,
                "task_retention_days": project.task_retention_days,
                "is_active": project.is_active,
            },
            "actor": user.username,
            "ip": ip,
            "user_agent": user_agent,
            "path": path,
        },
        method="POST",
        path=path,
        ip=ip,
        user_agent=user_agent,
        status_code=201,
    )
    await db.commit()
    await read_cache.bump_epoch("d", project.domain_id)
    await read_cache.bump_epoch("overview", "global")
    return _project_out(project)


@router.patch("/projects/{project_id}", summary="调整团队配置")
async def update_project(
    project_id: int,
    payload: ProjectUpdate,
    request: Request,
    db: AsyncSession = Depends(get_db),
    user: CurrentUser = Depends(get_current_user),
) -> dict:
    ip, user_agent, path = _request_meta(request)
    project = await db.get(Project, project_id)
    if project is None:
        raise NotFoundError("团队不存在")
    _assert_pat_project_lock(user, project)
    if not is_platform_admin(user):
        domain = await db.get(AgentDomain, project.domain_id)
        if domain is None or not domain.is_active or not project.is_active:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN, detail="团队或所属项目已停用"
            )
        proj_perms, _ = await compute_project_permissions(db, user, project)
        if "project:manage" not in proj_perms:
            dom_perms = await compute_domain_permissions(db, user, project.domain_id)
            if "domain:projects:manage" not in dom_perms:
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN, detail="没有执行该操作的权限"
                )
    updates = payload.model_dump(exclude_none=True)
    # AUDIT-026：PATCH 部分更新时与项目当前值合并后再做跨字段校验，非法返回 422。
    # P2 修复：历史项目可能残留 NULL 留存列，不能再 `or 0`（会把缺失值当成 0，
    # 导致仅更新 trace 也被误判为 0 < trace 的非法组合）；统一回退到全局保留策略。
    defaults = RetentionPolicy.from_settings()
    trace_days = updates.get("trace_retention_days", project.trace_retention_days)
    execution_days = updates.get(
        "execution_retention_days", project.execution_retention_days
    )
    task_days = updates.get("task_retention_days", project.task_retention_days)
    validate_retention_order(
        int(defaults.trace_retention_days if trace_days is None else trace_days),
        int(
            defaults.execution_retention_days
            if execution_days is None
            else execution_days
        ),
        int(defaults.task_retention_days if task_days is None else task_days),
    )
    before = {
        "name": project.name,
        "description": project.description,
        "max_concurrency": project.max_concurrency,
        "trace_retention_days": project.trace_retention_days,
        "execution_retention_days": project.execution_retention_days,
        "task_retention_days": project.task_retention_days,
        "is_active": project.is_active,
    }
    for key, value in updates.items():
        setattr(project, key, value)
    cascade_counts: dict[str, int] | None = None
    if updates.get("is_active") is False and before["is_active"] is not False:
        # R2-D03：项目停用同事务吊销锁定本项目的 PROJECT PAT / 邀请码并 STALE 在途审批。
        cascade_counts = await cascade_project_deactivated(
            db, project_id=project.id, actor=user, reason="project_deactivated"
        )
    after = {
        "name": project.name,
        "description": project.description,
        "max_concurrency": project.max_concurrency,
        "trace_retention_days": project.trace_retention_days,
        "execution_retention_days": project.execution_retention_days,
        "task_retention_days": project.task_retention_days,
        "is_active": project.is_active,
    }
    audit_detail: dict[str, object] = {
        "before": before,
        "after": after,
        "actor": user.username,
        "ip": ip,
        "user_agent": user_agent,
        "path": path,
    }
    if cascade_counts is not None:
        audit_detail["cascade"] = cascade_counts
    # R2-A09：项目配置 / 启停变更审计。
    write_audit(
        db,
        project_id=project.id,
        domain_id=project.domain_id,
        user=user,
        action="project.update",
        resource="project",
        resource_id=project.id,
        detail=audit_detail,
        method="PATCH",
        path=path,
        ip=ip,
        user_agent=user_agent,
        status_code=200,
    )
    await db.commit()
    await read_cache.bump_epoch("p", project_id)
    await read_cache.bump_epoch("d", project.domain_id)
    await read_cache.bump_epoch("overview", "global")
    return _project_out(project)


def _is_builtin_admin_username(username: str | None) -> bool:
    """内置管理员（``settings.admin_username``，默认 ``admin``）的平台身份。

    该账号是引导用的系统顶层身份，不属于任何团队的普通成员：成员列表必须隐藏，
    且任何调用方（含平台超管本人）都不得通过团队 / 业务域成员接口改其角色或移除。
    """
    return (username or "").strip().lower() == settings.admin_username.strip().lower()


async def _assert_not_platform_admin_account(
    db: AsyncSession, account: SysUser | None, *, action: str
) -> None:
    """保护平台超管账号（内置管理员及全部活跃 SYSTEM_ADMIN）不被当普通项目/团队成员操作或踢下线。"""
    if account is None:
        return
    if _is_builtin_admin_username(account.username):
        raise ForbiddenError(f"内置管理员账号不可{action}")
    if await is_active_system_admin(db, int(account.id)):
        raise ForbiddenError(f"系统管理员账号不可{action}")


def _member_out(
    member_id: int,
    account: SysUser,
    role: SysRole,
    created_at,
    *,
    can_manage: bool = True,
) -> dict:
    return {
        "id": member_id,
        "user_id": account.id,
        "username": account.username,
        "display_name": account.display_name,
        "role_id": role.id,
        "role_code": role.code,
        "role_name": role.name,
        "can_manage": can_manage,
        "created_at": created_at,
    }


async def _resolve_project_role(db: AsyncSession, *, role_code: str | None = None, role_id: int | None = None) -> SysRole:
    """动态解析活跃的项目角色（原生支持自定义项目角色，不再硬编码 PROJECT_ROLE_CODES）。"""
    conditions = [SysRole.scope == "PROJECT", SysRole.status == "ACTIVE"]
    if role_id is not None:
        conditions.append(SysRole.id == role_id)
    else:
        conditions.append(SysRole.code == (role_code or "").strip())
    role = (await db.execute(select(SysRole).where(*conditions))).scalar_one_or_none()
    if role is None:
        raise NotFoundError("项目角色不存在或已禁用")
    return role


async def _role_perm_codes(db: AsyncSession, role_id: int, role_code: str) -> frozenset[str]:
    from agent_eval.core.project_scope import _role_permissions

    return await _role_permissions(db, role_id, role_code)


async def _assert_grantable_project_role(
    db: AsyncSession, user: CurrentUser, role: SysRole, actor_perms: frozenset[str]
) -> None:
    """防越权授权：非平台管理员不能授予超出自身项目权限集合的角色。"""
    if not await is_project_role_grantable(db, user, actor_perms, role):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="不能授予超出自身项目权限范围的角色",
        )


async def _assert_can_manage_project_member(
    db: AsyncSession, user: CurrentUser, project: Project, target_user_id: int
) -> None:
    """严格上下级管理校验：非平台超管仅可操作权限严格低于自身的团队成员。"""
    if not await can_manage_project_member(db, user, project, target_user_id):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="只能操作权限严格低于自身的团队成员",
        )


@router.get("/projects/{project_id}/members", summary="项目成员（直属 + 域继承）")
async def list_members(
    project_id: int,
    db: AsyncSession = Depends(get_db),
    user: CurrentUser = Depends(get_current_user),
) -> dict:
    """ARCH-001 §9.3：放宽至 ``project:read``；返回 ``direct_members`` 与 ``inherited_members``。"""
    project = await _load_manageable_project(db, project_id, user, "project:read")
    actor_perms, _ = await compute_project_permissions(db, user, project)
    has_manage = is_platform_admin(user) or ("project:members:manage" in actor_perms)
    admin_username_lower = settings.admin_username.strip().lower()
    admin_user_ids_sq = active_system_admin_user_ids_subquery()
    rows = (
        await db.execute(
            select(ProjectMember, SysUser, SysRole)
            .join(SysUser, SysUser.id == ProjectMember.user_id)
            .join(SysRole, SysRole.id == ProjectMember.role_id)
            .where(
                ProjectMember.project_id == project_id,
                SysUser.username_lower != admin_username_lower,
                SysUser.id.notin_(admin_user_ids_sq),
            )
            .order_by(ProjectMember.id)
        )
    ).all()
    direct = [
        _member_out(
            member.id,
            account,
            role,
            member.created_at,
            can_manage=(
                has_manage and await can_manage_project_member(db, user, project, int(account.id))
            ),
        )
        for member, account, role in rows
    ]
    direct_perms_by_uid: dict[int, frozenset[str]] = {}
    for _member, account, role in rows:
        if role.status == "ACTIVE":
            direct_perms_by_uid[int(account.id)] = await _role_perm_codes(
                db, int(role.id), str(role.code)
            )
    # 域继承：同域 DomainMember 按 stage 派生的项目角色
    project = await db.get(Project, project_id)
    inherited: list[dict] = []
    if project is not None:
        domain_rows = (
            await db.execute(
                select(DomainMember, SysUser, SysRole)
                .join(SysUser, SysUser.id == DomainMember.user_id)
                .join(SysRole, SysRole.id == DomainMember.role_id)
                .where(
                    DomainMember.domain_id == project.domain_id,
                    SysRole.status == "ACTIVE",
                    SysRole.scope == "DOMAIN",
                    SysUser.username_lower != admin_username_lower,
                    SysUser.id.notin_(admin_user_ids_sq),
                )
                .order_by(DomainMember.id)
            )
        ).all()
        derived_attr = "qa_role_id" if (project.stage or "").upper() == "QA" else "dev_role_id"
        for member, account, domain_role in domain_rows:
            derived_id = getattr(domain_role, derived_attr)
            if derived_id is None:
                continue
            derived = await db.get(SysRole, derived_id)
            if derived is None or derived.status != "ACTIVE":
                continue
            uid = int(account.id)
            if uid in direct_perms_by_uid:
                derived_perms = await _role_perm_codes(db, int(derived.id), str(derived.code))
                # 仅当直属角色权限已完整覆盖域派生权限时省略继承行；
                # 若域派生带来更高权限，必须保留展示避免低权直属行遮蔽真实权限。
                if derived_perms <= direct_perms_by_uid[uid]:
                    continue
            # R1-A07：项目成员接口无法操作无 ProjectMember 行的域继承成员，
            # 不得沿用 _member_out 默认 can_manage=True（普通 viewer 会误见可管理标记）。
            item = _member_out(
                member.id, account, derived, member.created_at, can_manage=False
            )
            item["inherited_from"] = {
                "type": "DOMAIN",
                "domain_id": project.domain_id,
                "domain_role_code": domain_role.code,
                "domain_role_name": domain_role.name,
            }
            inherited.append(item)
    return {"direct_members": direct, "inherited_members": inherited}


@router.get("/projects/{project_id}/member-candidates", summary="项目候选成员搜索（脱敏）")
async def project_member_candidates(
    project_id: int,
    keyword: str = Query(default="", max_length=64),
    db: AsyncSession = Depends(get_db),
    user: CurrentUser = Depends(get_current_user),
) -> list[dict]:
    await _load_manageable_project(db, project_id, user, "project:members:manage")
    existing = set(
        (
            await db.execute(
                select(ProjectMember.user_id).where(ProjectMember.project_id == project_id)
            )
        ).scalars().all()
    )
    return await search_member_candidates(db, keyword, exclude_ids={int(x) for x in existing})


@router.get(
    "/projects/{project_id}/user-options",
    response_model=list[UserOptionOut],
    summary="责任人 / 负责人候选用户搜索（仅身份展示字段）",
)
async def project_user_options(
    project_id: int,
    keyword: str = Query(default="", max_length=64),
    db: AsyncSession = Depends(get_db),
    user: CurrentUser = Depends(get_current_user),
) -> list[UserOptionOut]:
    """项目内任何只读成员均可搜索的轻量用户目录，用于用例 / 口径责任人下拉。

    只返回启用账号的 ``id / username / display_name``，不回显邮箱或手机号。
    AUDIT-042：普通 ``project:read`` 成员只能看到本项目直属成员 + 所属业务域
    派生成员，杜绝枚举全平台账号（含内置 admin）；具备 ``project:members:manage``
    的负责人拉新成员时才允许搜索全部活跃非内置管理员账号。
    """
    project = await _load_manageable_project(db, project_id, user, "project:read")
    actor_perms, _ = await compute_project_permissions(db, user, project)
    has_manage = is_platform_admin(user) or ("project:members:manage" in actor_perms)
    term = (keyword or "").strip()
    conditions = [
        SysUser.status == "ACTIVE",
        SysUser.username_lower != settings.admin_username.strip().lower(),
    ]
    keyword_filter = keyword_condition(
        [SysUser.username, SysUser.display_name], term
    )
    if keyword_filter is not None:
        conditions.append(keyword_filter)
    if not has_manage:
        direct_ids = select(ProjectMember.user_id).where(
            ProjectMember.project_id == project_id
        )
        derived_attr = (
            SysRole.qa_role_id
            if (project.stage or "").upper() == "QA"
            else SysRole.dev_role_id
        )
        domain_ids = (
            select(DomainMember.user_id)
            .join(SysRole, SysRole.id == DomainMember.role_id)
            .where(
                DomainMember.domain_id == project.domain_id,
                SysRole.status == "ACTIVE",
                SysRole.scope == "DOMAIN",
                # 仅返回当前阶段确实派生到该项目的业务域成员。
                derived_attr.isnot(None),
            )
        )
        conditions.append(
            or_(SysUser.id.in_(direct_ids), SysUser.id.in_(domain_ids))
        )
    rows = (
        await db.execute(
            select(SysUser)
            .where(*conditions)
            .order_by(SysUser.display_name, SysUser.username)
            .limit(30)
        )
    ).scalars().all()
    return [
        UserOptionOut(id=row.id, username=row.username, display_name=row.display_name)
        for row in rows
    ]


@router.post("/projects/{project_id}/members", status_code=201, summary="添加项目成员")
async def add_member(
    project_id: int,
    payload: MemberCreate,
    db: AsyncSession = Depends(get_db),
    user: CurrentUser = Depends(get_current_user),
) -> dict:
    await _load_manageable_project(db, project_id, user, "project:members:manage")
    account = await db.get(SysUser, payload.user_id)
    if account is None or account.status != "ACTIVE":
        raise NotFoundError("用户不存在或不可用")
    await _assert_not_platform_admin_account(db, account, action="加入团队或调整团队角色")
    role = await _resolve_project_role(db, role_code=payload.role_code, role_id=payload.role_id)
    perms, _ = await compute_project_permissions(db, user, await db.get(Project, project_id))
    await _assert_grantable_project_role(db, user, role, perms)
    # A1-06：全局加锁顺序 SysUser → Project → ... → Approval。
    await lock_user_rows_for_update(db, int(payload.user_id))
    await lock_project_row_for_update(db, int(project_id))
    # A-01：锁后以 populate_existing 重读目标账号，复核仍为 ACTIVE 且非平台管理员。
    account = (
        await db.execute(
            select(SysUser)
            .where(SysUser.id == int(payload.user_id))
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    if account is None or account.status != "ACTIVE":
        raise NotFoundError("用户不存在或不可用")
    await _assert_not_platform_admin_account(db, account, action="加入团队或调整团队角色")
    project_row = (
        await db.execute(
            select(Project)
            .where(Project.id == int(project_id))
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    if project_row is None or not project_row.is_active:
        raise NotFoundError("项目不存在或已停用")
    domain_row = (
        await db.execute(
            select(AgentDomain)
            .where(AgentDomain.id == int(project_row.domain_id))
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    if domain_row is None or not domain_row.is_active:
        raise NotFoundError("项目所属业务域不存在或已停用")
    exists = (
        await db.execute(
            select(ProjectMember.id).where(
                ProjectMember.project_id == project_id,
                ProjectMember.user_id == payload.user_id,
            )
        )
    ).scalar_one_or_none()
    if exists:
        raise ConflictError("该用户已是项目成员")
    member = ProjectMember(project_id=project_id, user_id=payload.user_id, role_id=role.id)
    db.add(member)
    write_audit(
        db,
        project_id=project_id,
        user=user,
        action="project.member_add",
        resource="project_member",
        resource_id=member.user_id,
        detail={"role": role.code},
    )
    # AUDIT-060：管理员直加成员时同事务完结该用户对该项目的在途 JOIN_PROJECT 审批单。
    completed_approvals = await complete_pending_join_approvals(
        db,
        project_id=project_id,
        user_id=int(payload.user_id),
        reviewer=user,
        role_id=int(role.id),
    )
    await db.commit()
    if completed_approvals:
        from agent_eval.services.asset_collaboration import (
            notify_completed_asset_approvals,
        )

        await notify_completed_asset_approvals(completed_approvals, user)
    await read_cache.bump_epoch("u", payload.user_id)
    await read_cache.bump_epoch("p", project_id)
    await read_cache.bump_epoch("overview", "global")
    return {
        "id": member.id,
        "project_id": project_id,
        "user_id": payload.user_id,
        "role_code": role.code,
    }


@router.patch("/projects/{project_id}/members/{member_id}", summary="行内调整成员角色")
async def update_member(
    project_id: int,
    member_id: int,
    payload: MemberUpdate,
    db: AsyncSession = Depends(get_db),
    user: CurrentUser = Depends(get_current_user),
) -> dict:
    project = await _load_manageable_project(db, project_id, user, "project:members:manage")
    member = await db.get(ProjectMember, member_id)
    if member is None or member.project_id != project_id:
        raise NotFoundError("项目成员不存在")
    await _assert_not_platform_admin_account(db, await db.get(SysUser, member.user_id), action="调整团队角色")
    await _assert_can_manage_project_member(db, user, project, int(member.user_id))
    role = await _resolve_project_role(db, role_code=payload.role_code, role_id=payload.role_id)
    perms, _ = await compute_project_permissions(db, user, project)
    await _assert_grantable_project_role(db, user, role, perms)
    # A1-06：全局加锁顺序 SysUser → Project → Token → Invite → Approval。
    await lock_user_rows_for_update(db, int(member.user_id))
    await lock_project_row_for_update(db, int(project_id))
    # R2-03：持父行锁后以 FOR UPDATE + populate_existing 重读成员最新行，
    # 防止基于锁前旧 role_id 绕过最后负责人保护或覆盖并发降权。
    member = (
        await db.execute(
            select(ProjectMember)
            .where(ProjectMember.id == member_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    if member is None or member.project_id != project_id:
        raise NotFoundError("项目成员不存在")
    # A-01：锁后重读项目 / 业务域，防止向并发停用项目或业务域写入成员角色，
    # 并复核目标账号仍非平台管理员与操作者层级未变化。
    project_row = (
        await db.execute(
            select(Project)
            .where(Project.id == int(project_id))
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    if project_row is None or not project_row.is_active:
        raise NotFoundError("项目不存在或已停用")
    domain_row = (
        await db.execute(
            select(AgentDomain)
            .where(AgentDomain.id == int(project_row.domain_id))
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    if domain_row is None or not domain_row.is_active:
        raise NotFoundError("项目所属业务域不存在或已停用")
    target_account = (
        await db.execute(
            select(SysUser)
            .where(SysUser.id == int(member.user_id))
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    await _assert_not_platform_admin_account(db, target_account, action="调整团队角色")
    await _assert_can_manage_project_member(db, user, project, int(member.user_id))
    current_role = await db.get(SysRole, member.role_id)
    if (
        current_role is not None
        and current_role.code == "PROJECT_OWNER"
        and role.code != "PROJECT_OWNER"
        and not is_platform_admin(user)
        and await _count_owners(db, project_id, for_update=True) <= 1
    ):
        raise ConflictError("项目至少保留一位负责人，不能降级最后一位负责人")
    old_role_code = current_role.code if current_role is not None else None
    old_role_id = int(member.role_id)
    old_perms = await _role_perm_codes(db, member.role_id, old_role_code or "") if current_role else frozenset()
    new_perms = await _role_perm_codes(db, int(role.id), str(role.code))
    role_changed = old_role_id != int(role.id) or old_perms != new_perms
    member.role_id = role.id
    if old_perms - new_perms:
        # R2-01：autoflush=False 下先落库成员新角色，ensure 令牌资格同步读取最新实时权限。
        await db.flush()
        # 降权：秒失效
        await db.execute(
            SysUser.__table__.update()
            .where(SysUser.id == member.user_id)
            .values(token_version=SysUser.token_version + 1)
        )
        await sync_tokens_after_membership_change(db, member.user_id, reason="project_member_downgraded")
        # AUDIT-044：成员降权后，其在该项目历史签发的邀请码立即失效。
        await revoke_invites_created_by(
            db,
            user_id=int(member.user_id),
            project_id=project_id,
            reason="project_member_downgraded",
        )
    write_audit(
        db,
        project_id=project_id,
        user=user,
        action="project.member_role_changed",
        resource="project_member",
        resource_id=member.user_id,
        detail={"before": old_role_code, "after": role.code},
    )
    # D3-01 / R3-A03：仅新增或角色/权限真实变化时收口在途 ACCESS 审批单；
    # 同角色 no-op PATCH 不得误将在途升级审批置为 STALE（与批量接口口径一致）。
    if role_changed:
        completed_approvals = await complete_pending_access_approvals(
            db,
            project_id=project_id,
            user_id=int(member.user_id),
            reviewer=user,
            role_id=int(role.id),
        )
    else:
        completed_approvals = []
    await db.commit()
    if completed_approvals:
        from agent_eval.services.asset_collaboration import (
            notify_completed_asset_approvals,
        )

        await notify_completed_asset_approvals(completed_approvals, user)
    await read_cache.bump_epoch("u", member.user_id)
    await read_cache.bump_epoch("p", project_id)
    await read_cache.bump_epoch("overview", "global")
    return {"id": member.id, "role_code": role.code}


@router.delete("/projects/{project_id}/members/{member_id}", summary="移除项目成员")
async def delete_member(
    project_id: int,
    member_id: int,
    db: AsyncSession = Depends(get_db),
    user: CurrentUser = Depends(get_current_user),
) -> dict:
    project = await _load_manageable_project(db, project_id, user, "project:members:manage")
    member = await db.get(ProjectMember, member_id)
    if member is None or member.project_id != project_id:
        raise NotFoundError("项目成员不存在")
    await _assert_not_platform_admin_account(db, await db.get(SysUser, member.user_id), action="移出团队")
    await _assert_can_manage_project_member(db, user, project, int(member.user_id))
    # A1-06：全局加锁顺序 SysUser → Project → Token → Invite → Approval。
    await lock_user_rows_for_update(db, int(member.user_id))
    await lock_project_row_for_update(db, int(project_id))
    # R2-03：锁后重读成员最新行，避免并发升为唯一 OWNER 后被旧快照误删。
    member = (
        await db.execute(
            select(ProjectMember)
            .where(ProjectMember.id == member_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    if member is None or member.project_id != project_id:
        raise NotFoundError("项目成员不存在")
    # A-01：锁后重读目标账号并重新执行平台管理员 / 层级复核，防止并发晋升后越权移除。
    target_account = (
        await db.execute(
            select(SysUser)
            .where(SysUser.id == int(member.user_id))
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    await _assert_not_platform_admin_account(db, target_account, action="移出团队")
    await _assert_can_manage_project_member(db, user, project, int(member.user_id))
    current_role = await db.get(SysRole, member.role_id)
    if (
        current_role is not None
        and current_role.code == "PROJECT_OWNER"
        and not is_platform_admin(user)
        and await _count_owners(db, project_id, for_update=True) <= 1
    ):
        raise ConflictError("项目至少保留一位负责人，不能移除最后一位负责人")
    await db.delete(member)
    await db.flush()
    # 人走失效：写用户 token_version（用户行已锁定），先按 Token 顺序收敛 PAT。
    await db.execute(
        SysUser.__table__.update()
        .where(SysUser.id == member.user_id)
        .values(token_version=SysUser.token_version + 1)
    )
    await sync_tokens_after_membership_change(db, member.user_id, reason="project_member_removed")
    await db.execute(
        update(SysApiToken)
        .where(
            SysApiToken.project_id == project_id,
            SysApiToken.user_id == member.user_id,
            SysApiToken.revoked_at.is_(None),
        )
        .values(revoked_at=now())
    )
    # AUDIT-044：成员被移出项目后，其在该项目历史签发的邀请码立即失效。
    await revoke_invites_created_by(
        db,
        user_id=int(member.user_id),
        project_id=project_id,
        reason="project_member_removed",
    )
    write_audit(
        db,
        project_id=project_id,
        user=user,
        action="project.member_removed",
        resource="project_member",
        resource_id=member.user_id,
    )
    # D3-01：移出项目后，其在途的入组 / 升级申请自动失效
    completed_approvals = await complete_pending_access_approvals(
        db, project_id=project_id, user_id=int(member.user_id), reviewer=user, removed=True
    )
    await db.commit()
    if completed_approvals:
        from agent_eval.services.asset_collaboration import (
            notify_completed_asset_approvals,
        )

        await notify_completed_asset_approvals(completed_approvals, user)
    await read_cache.bump_epoch("u", member.user_id)
    await read_cache.bump_epoch("p", project_id)
    await read_cache.bump_epoch("overview", "global")
    return {"deleted": True}


async def _project_token_mode(db: AsyncSession, project_id: int, user: CurrentUser) -> str:
    """令牌分权：``project:tokens:manage`` 可管全员；``project:tokens:self`` 仅本人。"""
    project = await db.get(Project, project_id)
    if project is None or not project.is_active:
        raise NotFoundError("项目不存在或已停用")
    _assert_pat_project_lock(user, project)
    if is_platform_admin(user):
        return "manage"
    perms, _ = await compute_project_permissions(db, user, project)
    if "project:tokens:manage" in perms:
        return "manage"
    if "project:tokens:self" in perms:
        return "self"
    raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="没有执行该操作的权限")


@router.get("/projects/{project_id}/tokens", summary="项目令牌列表（manage 全员 / self 仅本人）", dependencies=[Depends(reject_non_global_token)])
async def list_tokens(
    project_id: int,
    db: AsyncSession = Depends(get_db),
    user: CurrentUser = Depends(get_current_user),
) -> list[dict]:
    mode = await _project_token_mode(db, project_id, user)
    stmt = select(SysApiToken).where(SysApiToken.project_id == project_id)
    if mode == "self":
        stmt = stmt.where(SysApiToken.user_id == user.id)
    rows = (await db.execute(stmt.order_by(SysApiToken.id.desc()))).scalars().all()
    return [
        {
            "id": row.id,
            "user_id": row.user_id,
            "name": row.name,
            "token_prefix": row.token_prefix,
            "scopes": row.scopes,
            "expires_at": row.expires_at,
            "last_used_at": row.last_used_at,
            "revoked_at": row.revoked_at,
            "created_at": row.created_at,
        }
        for row in rows
    ]


@router.post("/projects/{project_id}/tokens", status_code=201, summary="签发本人项目令牌", dependencies=[Depends(reject_non_global_token)])
async def create_token(
    project_id: int,
    payload: TokenCreate,
    db: AsyncSession = Depends(get_db),
    user: CurrentUser = Depends(get_current_user),
) -> dict:
    """签发锁定本项目的 ``ae_pat_`` 令牌（需 ``project:tokens:self`` 或 ``project:tokens:manage``）。"""
    from agent_eval.services.auth.tokens import issue_token, token_out

    project = await db.get(Project, project_id)
    if project is None or not project.is_active:
        raise NotFoundError("项目不存在或已停用")
    expires_at: datetime | None = None
    if payload.expires_at is not None:
        # 本地时间按项目口径归一化后必须晚于当前时间，透传写入 SysApiToken.expires_at
        expires_at = normalize_local(payload.expires_at)
        if expires_at is None or expires_at <= now():
            raise ValidationError("令牌过期时间必须晚于当前时间")
    elif payload.expires_in_days is not None:
        # MCP-09：项目令牌同样必须设置有效期，支持按天数声明
        expires_at = now() + timedelta(days=float(payload.expires_in_days))
    token, raw = await issue_token(
        db,
        user=user,
        name=payload.name,
        scopes=payload.scopes,
        scope_type="PROJECT",
        project_id=project_id,
        expires_at=expires_at,
    )
    return {**token_out(token), "token": raw, "note": "令牌明文可随时在令牌列表中再次查看，请妥善保管"}


@router.delete("/projects/{project_id}/tokens/{token_id}", summary="吊销项目令牌（manage 全员 / self 仅本人）", dependencies=[Depends(reject_non_global_token)])
async def revoke_token(
    project_id: int,
    token_id: int,
    db: AsyncSession = Depends(get_db),
    user: CurrentUser = Depends(get_current_user),
) -> dict:
    mode = await _project_token_mode(db, project_id, user)
    token = await db.get(SysApiToken, token_id)
    if token is None or token.project_id != project_id:
        raise NotFoundError("项目令牌不存在")
    if mode == "self" and token.user_id != user.id:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="仅可吊销本人签发的令牌")
    token.revoked_at = now()
    write_audit(
        db,
        project_id=project_id,
        user=user,
        action="project.token_revoke",
        resource="sys_api_token",
        resource_id=token.id,
    )
    await db.commit()
    return {"revoked": True}


# =========================================================================== #
# ARCH-001 §6.2 / §6.3 / §9.3：引导中心、多领域总览、聚合审批、域成员、邀请码、新域注册
# =========================================================================== #
class DomainMemberCreate(BaseModel):
    user_id: int
    role_id: int


class DomainMemberUpdate(BaseModel):
    role_id: int


class InviteCreate(BaseModel):
    role_id: int
    label: str | None = Field(default=None, max_length=128)
    max_uses: int = Field(default=1, ge=1, le=1000)
    expires_in_hours: int | None = Field(default=None, ge=1, le=24 * 365)


class InviteRedeem(BaseModel):
    code: str = Field(min_length=4, max_length=32)


async def _load_domain(db: AsyncSession, domain_id: int) -> AgentDomain:
    domain = await db.get(AgentDomain, domain_id)
    if domain is None or not domain.is_active:
        raise NotFoundError("业务域不存在或已停用")
    return domain


async def _require_domain_permission(
    db: AsyncSession, user: CurrentUser, domain_id: int, code: str
) -> AgentDomain:
    """域级权限校验：平台管理员直通；否则按 DomainMember 实时计算域级治理权限。"""
    domain = await _load_domain(db, domain_id)
    if is_platform_admin(user):
        return domain
    perms = await compute_domain_permissions(db, user, domain_id)
    if code not in perms:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="没有执行该操作的权限")
    return domain


@router.get("/roles", summary="活跃角色目录（按作用域）")
async def workspace_roles(
    scope: str = Query(default="PROJECT", pattern="^(PROJECT|DOMAIN)$"),
    project_id: int | None = Query(default=None),
    domain_id: int | None = Query(default=None),
    db: AsyncSession = Depends(get_db),
    user: CurrentUser = Depends(get_current_user),
) -> list[dict]:
    rows = (
        await db.execute(
            select(SysRole)
            .where(SysRole.scope == scope, SysRole.status == "ACTIVE")
            .order_by(SysRole.id)
        )
    ).scalars().all()
    actor_team_perms: frozenset[str] | None = None
    if scope == "PROJECT" and project_id is not None:
        proj = await db.get(Project, project_id)
        if proj is not None:
            actor_team_perms, _ = await compute_project_permissions(db, user, proj)
        else:
            actor_team_perms = frozenset()
    items = []
    for role in rows:
        item: dict[str, object] = {
            "id": role.id,
            "code": role.code,
            "name": role.name,
            "scope": role.scope,
            "is_system": role.is_system,
        }
        if scope == "DOMAIN":
            dev = await db.get(SysRole, role.dev_role_id) if role.dev_role_id else None
            qa = await db.get(SysRole, role.qa_role_id) if role.qa_role_id else None
            item["dev_role_id"] = role.dev_role_id
            item["qa_role_id"] = role.qa_role_id
            item["dev_role_code"] = dev.code if dev else None
            item["qa_role_code"] = qa.code if qa else None
            if domain_id is not None:
                item["grantable"] = await is_domain_role_grantable(db, user, domain_id, role)
        elif actor_team_perms is not None:
            item["grantable"] = await is_project_role_grantable(db, user, actor_team_perms, role)
        items.append(item)
    return items


@router.get("/directory", summary="公开业务域 / 项目目录（无 PII）", dependencies=[Depends(reject_non_global_token)])
async def directory(
    db: AsyncSession = Depends(get_db),
    user: CurrentUser = Depends(get_current_user),
) -> dict:
    """仅公开元信息（名称 / 编码 / 描述 / 阶段 / 人数 / 负责人展示名），附当前用户加入与待审状态。"""
    access = await resolve_workspace_access(
        db,
        _workspace_access_user(user),
        include_inactive=is_platform_admin(user)
        or bool(getattr(user, "is_global_admin_token", False)),
    )
    joined_project_ids = {int(row.project.id) for row in access.rows}
    joined_domain_ids = {int(row.domain.id) for row in access.rows}
    pending_rows = (
        await db.execute(
            select(ApprovalRequest).where(
                ApprovalRequest.requested_by_id == user.id,
                ApprovalRequest.status == "PENDING",
                ApprovalRequest.kind.in_(
                    [
                        "JOIN_PROJECT",
                        "UPGRADE_PROJECT_ROLE",
                        "JOIN_DOMAIN",
                        "UPGRADE_DOMAIN_ROLE",
                    ]
                ),
            )
        )
    ).scalars().all()
    # 仅按 target_scope 标记待审状态：PROJECT 申请同样携带 source_domain_id，
    # 不能让单个项目的申请把整个业务域标为 pending。
    pending_project_ids = {
        int(r.target_project_id)
        for r in pending_rows
        if r.target_scope == "PROJECT" and r.target_project_id is not None
    }
    pending_domain_ids = {
        int(r.target_domain_id)
        for r in pending_rows
        if r.target_scope == "DOMAIN" and r.target_domain_id is not None
    }
    projects = (await db.execute(select(Project).where(Project.is_active.is_(True)).order_by(Project.id))).scalars().all()
    domains = (await db.execute(select(AgentDomain).where(AgentDomain.is_active.is_(True)).order_by(AgentDomain.id))).scalars().all()
    member_counts = dict(
        (
            await db.execute(
                select(ProjectMember.project_id, func.count(func.distinct(ProjectMember.user_id))).group_by(
                    ProjectMember.project_id
                )
            )
        ).all()
    )
    domain_counts = dict(
        (
            await db.execute(
                select(DomainMember.domain_id, func.count(func.distinct(DomainMember.user_id))).group_by(
                    DomainMember.domain_id
                )
            )
        ).all()
    )
    owner_names: dict[int, list[str]] = {}
    owner_rows = (
        await db.execute(
            select(ProjectMember.project_id, SysUser.display_name)
            .join(SysUser, SysUser.id == ProjectMember.user_id)
            .join(SysRole, SysRole.id == ProjectMember.role_id)
            .where(SysRole.code == "PROJECT_OWNER")
            .order_by(ProjectMember.id)
        )
    ).all()
    for pid, name in owner_rows:
        owner_names.setdefault(int(pid), []).append(str(name)[:3] + ("*" if len(str(name)) > 3 else ""))
    domain_owner_names: dict[int, list[str]] = {}
    domain_owner_rows = (
        await db.execute(
            select(DomainMember.domain_id, SysUser.display_name)
            .join(SysUser, SysUser.id == DomainMember.user_id)
            .join(SysRole, SysRole.id == DomainMember.role_id)
            .where(SysRole.code == "DOMAIN_OWNER")
            .order_by(DomainMember.id)
        )
    ).all()
    for did, name in domain_owner_rows:
        domain_owner_names.setdefault(int(did), []).append(str(name)[:3] + ("*" if len(str(name)) > 3 else ""))
    domain_items = [
        {
            "id": d.id,
            "code": d.code,
            "name": d.name,
            "description": d.description,
            "member_count": int(domain_counts.get(d.id, 0)),
            "owner_display_names": domain_owner_names.get(int(d.id), [])[:3],
            "joined": int(d.id) in joined_domain_ids,
            "pending": int(d.id) in pending_domain_ids,
        }
        for d in domains
    ]
    project_items = [
        {
            "id": p.id,
            "domain_id": p.domain_id,
            "code": p.code,
            "name": p.name,
            "stage": p.stage,
            "description": p.description,
            "member_count": int(member_counts.get(p.id, 0)),
            "owner_display_names": owner_names.get(int(p.id), [])[:3],
            "joined": int(p.id) in joined_project_ids,
            "pending": int(p.id) in pending_project_ids,
        }
        for p in projects
    ]
    return {"domains": domain_items, "projects": project_items}


@router.get("/domains/overview", summary="多领域 / 多项目总览（严格按可见项目硬过滤）")
async def domains_overview(
    db: AsyncSession = Depends(get_db),
    user: CurrentUser = Depends(get_current_user),
) -> dict:
    """按用户权限集合严格隔离的多领域总览（ARCH-005 §4.3 域 3）。

    Key 强制 ``u{user_id}`` + 用户/角色/总览三重 Epoch，**严禁**复用项目级
    ``p{project_id}`` 统计键；命中同样只替代只读聚合，权限过滤仍由 DB 实时计算。

    D3-05：总览是跨项目聚合，访问列表已由 ``resolve_workspace_access`` 硬过滤到用户
    有权项目，聚合必须在 bypass 会话中执行；若沿用请求会话，TestCase / BatchTask /
    ExecutionRecord 会被 ORM 租户守卫塌缩为当前 ``X-Project-Id`` 项目，且按用户缓存
    的结果会被首次绑定的项目污染。
    """
    compute = _compute_domains_overview_bypass
    if user.is_pat or not settings.cache_enabled:
        return await compute(user)
    eu = await read_cache.get_epoch("u", user.id)
    er = await read_cache.get_epoch("roles", "global")
    eo = await read_cache.get_epoch("overview", "global")
    key = f"cache:domains_overview:u{user.id}:v{eu}.{er}.{eo}"
    cached = await read_cache.get_json(key, domain="overview")
    if isinstance(cached, dict):
        return cached
    payload = await compute(user)
    await read_cache.set_json(
        key, payload, ttl=settings.cache_stats_ttl_seconds
    )
    return payload


async def _compute_domains_overview_bypass(user: CurrentUser) -> dict:
    async with open_bypass_session() as db:
        return await _compute_domains_overview(db, user)


async def _compute_domains_overview(
    db: AsyncSession,
    user: CurrentUser,
) -> dict:
    """仅聚合当前用户有权访问的领域 / 项目：所有统计均带 ``project_id IN (<allowed_ids>)``。"""
    from agent_eval.models.execution import ExecutionRecord
    from agent_eval.models.task import BatchTask
    from agent_eval.models.test_case import TestCase

    access = await resolve_workspace_access(
        db,
        _workspace_access_user(user),
        include_inactive=is_platform_admin(user)
        or bool(getattr(user, "is_global_admin_token", False)),
    )
    allowed = access.allowed_project_ids
    if not allowed:
        return {"domains": [], "totals": {"projects": 0, "cases": 0, "running_tasks": 0, "pending_promotions": 0, "pending_requests": 0}}
    case_counts = dict(
        (
            await db.execute(
                select(TestCase.project_id, func.count())
                .where(TestCase.project_id.in_(allowed), TestCase.deleted_at.is_(None), TestCase.status != "DRAFT")
                .group_by(TestCase.project_id)
            )
        ).all()
    )
    running_counts = dict(
        (
            await db.execute(
                select(BatchTask.project_id, func.count())
                .where(BatchTask.project_id.in_(allowed), BatchTask.control_state == "RUNNING")
                .group_by(BatchTask.project_id)
            )
        ).all()
    )
    since = now() - timedelta(days=30)
    pass_rows = (
        await db.execute(
            select(ExecutionRecord.project_id, func.count(), func.coalesce(func.sum(case((ExecutionRecord.pass_flag.is_(True), 1), else_=0)), 0))
            .where(
                ExecutionRecord.project_id.in_(allowed),
                ExecutionRecord.status.in_(["PASS", "FAIL"]),
                ExecutionRecord.started_at >= since,
            )
            .group_by(ExecutionRecord.project_id)
        )
    ).all()
    pass_map = {int(pid): (int(total), int(passed)) for pid, total, passed in pass_rows}
    pending_target = dict(
        (
            await db.execute(
                select(ApprovalRequest.target_project_id, func.count())
                .where(
                    ApprovalRequest.target_project_id.in_(allowed),
                    ApprovalRequest.status == "PENDING",
                    ApprovalRequest.kind.in_(["CASE_PROMOTION", "CASE_TRANSFER"]),
                )
                .group_by(ApprovalRequest.target_project_id)
            )
        ).all()
    )
    domain_ids = access.domain_ids()
    pending_join = (
        dict(
            (
                await db.execute(
                    select(ApprovalRequest.target_domain_id, func.count())
                    .where(
                        ApprovalRequest.target_domain_id.in_(domain_ids),
                        ApprovalRequest.target_scope == "DOMAIN",
                        ApprovalRequest.status == "PENDING",
                    )
                    .group_by(ApprovalRequest.target_domain_id)
                )
            ).all()
        )
        if domain_ids
        else {}
    )
    pending_join_project = dict(
        (
            await db.execute(
                select(ApprovalRequest.target_project_id, func.count())
                .where(
                    ApprovalRequest.target_project_id.in_(allowed),
                    ApprovalRequest.target_scope == "PROJECT",
                    ApprovalRequest.status == "PENDING",
                    ApprovalRequest.category == "ACCESS",
                )
                .group_by(ApprovalRequest.target_project_id)
            )
        ).all()
    )
    domains: dict[int, dict] = {}
    for row in access.rows:
        did = int(row.domain.id)
        manage_members = "domain:members:manage" in row.domain_permissions or is_platform_admin(user)
        if did in domains:
            entry = domains[did]
        else:
            entry = {
                "domain": _domain_out(row.domain),
                "domain_role": row.domain_role_code,
                "can_manage_members": manage_members,
                "projects": [],
                "totals": {"cases": 0, "running_tasks": 0, "pending_promotions": 0, "pending_requests": 0},
            }
            # 领域级待审入组申请仅在域初始化时计入一次，且仅对具备域成员管理权者可见
            if manage_members:
                entry["totals"]["pending_requests"] += int(pending_join.get(did, 0))
            domains[did] = entry
        pid = int(row.project.id)
        total, passed = pass_map.get(pid, (0, 0))
        entry["projects"].append(
            {
                **_project_out(row.project, row.role_code, role_name=row.role_name, role_source=row.role_source),
                "case_count": int(case_counts.get(pid, 0)),
                "recent_pass_rate": round(passed / total, 4) if total else None,
                "recent_executions": total,
                "running_tasks": int(running_counts.get(pid, 0)),
                "pending_promotions": int(pending_target.get(pid, 0)),
                "pending_join_requests": int(pending_join_project.get(pid, 0)),
            }
        )
        entry["totals"]["cases"] += int(case_counts.get(pid, 0))
        entry["totals"]["running_tasks"] += int(running_counts.get(pid, 0))
        entry["totals"]["pending_promotions"] += int(pending_target.get(pid, 0))
        entry["totals"]["pending_requests"] += int(pending_join_project.get(pid, 0))
    totals = {
        "projects": len(allowed),
        "cases": sum(d["totals"]["cases"] for d in domains.values()),
        "running_tasks": sum(d["totals"]["running_tasks"] for d in domains.values()),
        "pending_promotions": sum(d["totals"]["pending_promotions"] for d in domains.values()),
        "pending_requests": sum(d["totals"]["pending_requests"] for d in domains.values()),
    }
    return {"domains": list(domains.values()), "totals": totals}


# ------------------------------ 业务域成员 ------------------------------ #
@router.get("/domains/{domain_id}/members", summary="业务域成员")
async def list_domain_members_api(
    domain_id: int,
    db: AsyncSession = Depends(get_db),
    user: CurrentUser = Depends(get_current_user),
) -> list[dict]:
    await _require_domain_permission(db, user, domain_id, "domain:read")
    return await list_domain_members(db, domain_id, actor=user)


@router.get("/domains/{domain_id}/member-candidates", summary="域候选成员搜索（脱敏，≤20 条）")
async def domain_member_candidates(
    domain_id: int,
    keyword: str = Query(default="", max_length=64),
    db: AsyncSession = Depends(get_db),
    user: CurrentUser = Depends(get_current_user),
) -> list[dict]:
    await _require_domain_permission(db, user, domain_id, "domain:members:manage")
    existing = set(
        (await db.execute(select(DomainMember.user_id).where(DomainMember.domain_id == domain_id))).scalars().all()
    )
    return await search_member_candidates(db, keyword, exclude_ids={int(x) for x in existing})


@router.post("/domains/{domain_id}/members", status_code=201, summary="新增业务域成员")
async def upsert_domain_member_api(
    domain_id: int,
    payload: DomainMemberCreate,
    db: AsyncSession = Depends(get_db),
    user: CurrentUser = Depends(get_current_user),
) -> dict:
    await _require_domain_permission(db, user, domain_id, "domain:members:manage")
    account = await db.get(SysUser, payload.user_id)
    if account is None or account.status != "ACTIVE":
        raise NotFoundError("用户不存在或不可用")
    await _assert_not_platform_admin_account(db, account, action="加入业务域或调整业务域角色")
    member = await upsert_domain_member(
        db,
        domain_id=domain_id,
        user_id=payload.user_id,
        role_id=payload.role_id,
        actor=user,
        allow_update=False,
    )
    role = await db.get(SysRole, member.role_id)
    after_code = role.code if role else None
    completed_approvals = list(getattr(member, "_completed_approvals", []) or [])
    await db.commit()
    if completed_approvals:
        from agent_eval.services.asset_collaboration import (
            notify_completed_asset_approvals,
        )

        await notify_completed_asset_approvals(completed_approvals, user)
    await read_cache.bump_epoch("u", payload.user_id)
    await read_cache.bump_epoch("d", domain_id)
    await read_cache.bump_epoch("overview", "global")
    return {"id": member.id, "user_id": payload.user_id, "role_code": after_code}


@router.patch("/domains/{domain_id}/members/{member_id}", summary="调整业务域成员角色")
async def update_domain_member_api(
    domain_id: int,
    member_id: int,
    payload: DomainMemberUpdate,
    db: AsyncSession = Depends(get_db),
    user: CurrentUser = Depends(get_current_user),
) -> dict:
    await _require_domain_permission(db, user, domain_id, "domain:members:manage")
    member = await db.get(DomainMember, member_id)
    if member is None or member.domain_id != domain_id:
        raise NotFoundError("业务域成员不存在")
    await _assert_not_platform_admin_account(db, await db.get(SysUser, member.user_id), action="调整业务域角色")
    member = await upsert_domain_member(
        db,
        domain_id=domain_id,
        user_id=member.user_id,
        role_id=payload.role_id,
        actor=user,
        action="domain.member_role_changed",
        allow_create=False,
    )
    completed_approvals = list(getattr(member, "_completed_approvals", []) or [])
    role_downgraded = bool(getattr(member, "_role_downgraded", False))
    # upsert_domain_member 已在锁内完成 PAT 收敛（sync_tokens_after_membership_change），不再重复调用。
    # R2-A07：仅权限集合缩减（降权）递增 token_version；纯升权保持旧会话有效。
    if role_downgraded:
        await db.execute(
            SysUser.__table__.update()
            .where(SysUser.id == member.user_id)
            .values(token_version=SysUser.token_version + 1)
        )
    await db.commit()
    if completed_approvals:
        from agent_eval.services.asset_collaboration import (
            notify_completed_asset_approvals,
        )

        await notify_completed_asset_approvals(completed_approvals, user)
    await read_cache.bump_epoch("u", member.user_id)
    await read_cache.bump_epoch("d", domain_id)
    await read_cache.bump_epoch("overview", "global")
    role = await db.get(SysRole, payload.role_id)
    return {"id": member.id, "role_code": role.code if role else None}


@router.delete("/domains/{domain_id}/members/{member_id}", summary="移出业务域成员")
async def remove_domain_member_api(
    domain_id: int,
    member_id: int,
    db: AsyncSession = Depends(get_db),
    user: CurrentUser = Depends(get_current_user),
) -> dict:
    await _require_domain_permission(db, user, domain_id, "domain:members:manage")
    member = await db.get(DomainMember, member_id)
    if member is None or member.domain_id != domain_id:
        raise NotFoundError("业务域成员不存在")
    await _assert_not_platform_admin_account(db, await db.get(SysUser, member.user_id), action="移出业务域")
    await remove_domain_member(db, domain_id=domain_id, user_id=member.user_id, actor=user)
    await read_cache.bump_epoch("u", member.user_id)
    await read_cache.bump_epoch("d", domain_id)
    await read_cache.bump_epoch("overview", "global")
    return {"deleted": True}


# ------------------------------ 邀请码 ------------------------------ #
@router.get("/projects/{project_id}/invites", summary="项目邀请码列表")
async def list_project_invites(
    project_id: int,
    db: AsyncSession = Depends(get_db),
    user: CurrentUser = Depends(get_current_user),
) -> list[dict]:
    await _load_manageable_project(db, project_id, user, "project:members:manage")
    return await list_invites(db, target_type="PROJECT", project_id=project_id)


@router.post("/projects/{project_id}/invites", status_code=201, summary="签发项目邀请码")
async def create_project_invite(
    project_id: int,
    payload: InviteCreate,
    db: AsyncSession = Depends(get_db),
    user: CurrentUser = Depends(get_current_user),
) -> dict:
    await _load_manageable_project(db, project_id, user, "project:members:manage")
    role = await _resolve_project_role(db, role_id=payload.role_id)
    perms, _ = await compute_project_permissions(db, user, await db.get(Project, project_id))
    await _assert_grantable_project_role(db, user, role, perms)
    expires_at = now() + timedelta(hours=payload.expires_in_hours) if payload.expires_in_hours else None
    invite, raw = await create_invite(
        db, target_type="PROJECT", role_id=role.id, actor=user, project_id=project_id,
        label=payload.label, max_uses=payload.max_uses, expires_at=expires_at,
    )
    return {**invite_out(invite, role.code), "code": raw, "note": "明文邀请码仅本次返回"}


@router.delete("/projects/{project_id}/invites/{invite_id}", summary="吊销项目邀请码")
async def revoke_project_invite(
    project_id: int,
    invite_id: int,
    db: AsyncSession = Depends(get_db),
    user: CurrentUser = Depends(get_current_user),
) -> dict:
    await _load_manageable_project(db, project_id, user, "project:members:manage")
    invite = await db.get(ProjectInvite, invite_id)
    if invite is None or invite.project_id != project_id:
        raise NotFoundError("邀请码不存在")
    await revoke_invite(db, invite_id=invite_id, actor=user, target_type="PROJECT")
    return {"revoked": True}


@router.get("/domains/{domain_id}/invites", summary="领域邀请码列表")
async def list_domain_invites(
    domain_id: int,
    db: AsyncSession = Depends(get_db),
    user: CurrentUser = Depends(get_current_user),
) -> list[dict]:
    await _require_domain_permission(db, user, domain_id, "domain:members:manage")
    return await list_invites(db, target_type="DOMAIN", domain_id=domain_id)


@router.post("/domains/{domain_id}/invites", status_code=201, summary="签发领域邀请码")
async def create_domain_invite(
    domain_id: int,
    payload: InviteCreate,
    db: AsyncSession = Depends(get_db),
    user: CurrentUser = Depends(get_current_user),
) -> dict:
    await _require_domain_permission(db, user, domain_id, "domain:members:manage")
    role = (await db.execute(select(SysRole).where(SysRole.id == payload.role_id, SysRole.scope == "DOMAIN", SysRole.status == "ACTIVE"))).scalar_one_or_none()
    if role is None:
        raise NotFoundError("业务域角色不存在或已禁用")
    expires_at = now() + timedelta(hours=payload.expires_in_hours) if payload.expires_in_hours else None
    invite, raw = await create_invite(
        db, target_type="DOMAIN", role_id=role.id, actor=user, domain_id=domain_id,
        label=payload.label, max_uses=payload.max_uses, expires_at=expires_at,
    )
    return {**invite_out(invite, role.code), "code": raw, "note": "明文邀请码仅本次返回"}


@router.delete("/domains/{domain_id}/invites/{invite_id}", summary="吊销领域邀请码")
async def revoke_domain_invite(
    domain_id: int,
    invite_id: int,
    db: AsyncSession = Depends(get_db),
    user: CurrentUser = Depends(get_current_user),
) -> dict:
    await _require_domain_permission(db, user, domain_id, "domain:members:manage")
    invite = await db.get(ProjectInvite, invite_id)
    if invite is None or invite.domain_id != domain_id:
        raise NotFoundError("邀请码不存在")
    await revoke_invite(db, invite_id=invite_id, actor=user, target_type="DOMAIN")
    return {"revoked": True}


@router.post("/invites/redeem", summary="兑换邀请码并加入目标项目 / 领域（IP 限流）", dependencies=[Depends(reject_non_global_token)])
async def redeem_invite_api(
    payload: InviteRedeem,
    request: Request,
    db: AsyncSession = Depends(get_db),
    user: CurrentUser = Depends(get_current_user),
) -> dict:
    ip = resolve_client_ip(request)
    if not await control_store.consume_rate_limit(
        "invite_redeem", ip, limit=settings.invite_redeem_ip_rate_limit,
        window_seconds=settings.invite_redeem_ip_window_seconds,
    ):
        raise AppError("邀请码兑换过于频繁，请稍后再试", code="INVITE_REDEEM_RATE_LIMITED", status_code=429)
    result = await redeem_invite_code(db, raw_code=payload.code, user_id=user.id, actor=user)
    completed_ids = list(result.get("completed_approvals") or [])
    write_audit(
        db, project_id=result.get("project_id"), domain_id=result.get("domain_id"), user=user,
        action="invite.redeem_api", resource="project_member", resource_id=user.id,
        detail={"target_type": result["target_type"]},
    )
    await db.commit()
    if completed_ids:
        # D3-01：兑换即成为成员，同步完结的在途审批单补发通知
        from agent_eval.services.asset_collaboration import (
            notify_completed_asset_approvals,
        )

        async with open_bypass_session() as notify_db:
            rows = (
                await notify_db.execute(
                    select(ApprovalRequest).where(ApprovalRequest.id.in_(completed_ids))
                )
            ).scalars().all()
        await notify_completed_asset_approvals(list(rows), user)
    await read_cache.bump_epoch("u", user.id)
    if result.get("domain_id") is not None:
        await read_cache.bump_epoch("d", result["domain_id"])
    if result.get("project_id") is not None:
        await read_cache.bump_epoch("p", result["project_id"])
    await read_cache.bump_epoch("overview", "global")
    return result
