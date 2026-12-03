"""两级空间管理：Domain / Project / Member / Project-Scoped PAT。"""

from __future__ import annotations

import hashlib
import secrets
from datetime import datetime

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel, Field
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from billing_qa.core.authz import is_platform_admin
from billing_qa.core.context import CurrentUser
from billing_qa.core.exceptions import ConflictError, NotFoundError, ValidationError
from billing_qa.core.permissions import (
    ALL_PERMISSION_CODES,
    PAT_FORBIDDEN_PERMISSIONS,
    PROJECT_ROLE_CODES,
)
from billing_qa.core.project_scope import compute_project_permissions
from billing_qa.core.schedule_time import normalize_local
from billing_qa.core.security import get_current_user
from billing_qa.db.base import now
from billing_qa.db.session import get_db
from billing_qa.models.user import SysRole, SysUser
from billing_qa.models.workspace import AgentDomain, Project, ProjectMember, SysApiToken

router = APIRouter(prefix="/workspaces", tags=["工作空间"])

PAT_PREFIX = "bqb_pat_"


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
    max_concurrency: int = Field(default=5, ge=1, le=200)
    trace_retention_days: int = Field(default=14, ge=1, le=3650)
    execution_retention_days: int = Field(default=30, ge=1, le=3650)
    task_retention_days: int = Field(default=30, ge=1, le=3650)


class ProjectUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=128)
    description: str | None = None
    max_concurrency: int | None = Field(default=None, ge=1, le=200)
    trace_retention_days: int | None = Field(default=None, ge=1, le=3650)
    execution_retention_days: int | None = Field(default=None, ge=1, le=3650)
    task_retention_days: int | None = Field(default=None, ge=1, le=3650)
    is_active: bool | None = None


class MemberCreate(BaseModel):
    user_id: int
    role_code: str = Field(default="PROJECT_VIEWER")


class MemberUpdate(BaseModel):
    role_code: str


class TokenCreate(BaseModel):
    name: str = Field(min_length=1, max_length=128)
    scopes: list[str] = Field(min_length=1)
    expires_at: datetime | None = None


def _require_platform_admin(user: CurrentUser) -> None:
    if not is_platform_admin(user):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="需要平台管理员权限")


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


async def _load_manageable_project(
    db: AsyncSession, project_id: int, user: CurrentUser, permission: str
) -> Project:
    """按项目路径解析并校验权限（不以 X-Project-Id 为准）。"""
    project = await db.get(Project, project_id)
    if project is None:
        raise NotFoundError("项目不存在")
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


async def _count_owners(db: AsyncSession, project_id: int) -> int:
    return int(
        await db.scalar(
            select(func.count())
            .select_from(ProjectMember)
            .join(SysRole, SysRole.id == ProjectMember.role_id)
            .where(
                ProjectMember.project_id == project_id,
                SysRole.code == "PROJECT_OWNER",
            )
        )
        or 0
    )


@router.get("/my", summary="我的业务域与项目")
async def my_workspaces(
    include_inactive: bool = Query(default=False),
    db: AsyncSession = Depends(get_db),
    user: CurrentUser = Depends(get_current_user),
) -> dict:
    admin = is_platform_admin(user)
    if include_inactive and not admin:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="仅平台管理员可查看已停用业务域与项目",
        )
    if admin:
        stmt = select(Project, AgentDomain).join(
            AgentDomain, AgentDomain.id == Project.domain_id
        )
        if not include_inactive:
            stmt = stmt.where(
                AgentDomain.is_active.is_(True), Project.is_active.is_(True)
            )
        rows = (await db.execute(stmt.order_by(AgentDomain.id, Project.id))).all()
        role_map: dict[int, str] = {}
    else:
        stmt = (
            select(Project, AgentDomain, SysRole.code)
            .join(AgentDomain, AgentDomain.id == Project.domain_id)
            .join(ProjectMember, ProjectMember.project_id == Project.id)
            .join(SysRole, SysRole.id == ProjectMember.role_id)
            .where(
                ProjectMember.user_id == user.id,
                AgentDomain.is_active.is_(True),
                Project.is_active.is_(True),
            )
            .order_by(AgentDomain.id, Project.id)
        )
        if user.is_pat and user.project_id is not None:
            # PAT 锁定唯一项目，禁止枚举操作员名下其他项目元信息。
            stmt = stmt.where(Project.id == user.project_id)
        rows = (await db.execute(stmt)).all()
        role_map = {project.id: role_code for project, _domain, role_code in rows}

    domains: dict[int, dict] = {}
    for row in rows:
        project, domain = row[0], row[1]
        if admin:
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
        entry = domains.setdefault(
            domain.id, {"domain": _domain_out(domain), "projects": []}
        )
        entry["projects"].append(
            _project_out(
                project,
                role_map.get(project.id),
                permissions=permissions,
                can_manage_domain=can_manage_domain,
            )
        )
    return {
        "domains": list(domains.values()),
        "current_project_id": user.project_id,
    }


@router.post("/domains", status_code=201, summary="新建业务域")
async def create_domain(
    payload: DomainCreate,
    db: AsyncSession = Depends(get_db),
    user: CurrentUser = Depends(get_current_user),
) -> dict:
    _require_platform_admin(user)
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
    await db.commit()
    return {
        "domain": _domain_out(domain),
        "projects": [_project_out(item) for item in projects],
    }


@router.patch("/domains/{domain_id}", summary="更新业务域")
async def update_domain(
    domain_id: int,
    payload: DomainUpdate,
    db: AsyncSession = Depends(get_db),
    user: CurrentUser = Depends(get_current_user),
) -> dict:
    _require_platform_admin(user)
    domain = await db.get(AgentDomain, domain_id)
    if domain is None:
        raise NotFoundError("业务域不存在")
    for key, value in payload.model_dump(exclude_unset=True).items():
        if key == "code":
            raise ValidationError("业务域编码创建后不可修改")
        setattr(domain, key, value)
    await db.commit()
    return _domain_out(domain)


@router.get("/projects", summary="项目列表")
async def list_projects(
    db: AsyncSession = Depends(get_db),
    user: CurrentUser = Depends(get_current_user),
) -> list[dict]:
    if is_platform_admin(user):
        projects = (
            await db.execute(select(Project).order_by(Project.id))
        ).scalars().all()
        return [_project_out(item) for item in projects]
    stmt = (
        select(Project, SysRole.code)
        .join(ProjectMember, ProjectMember.project_id == Project.id)
        .join(SysRole, SysRole.id == ProjectMember.role_id)
        .join(AgentDomain, AgentDomain.id == Project.domain_id)
        .where(
            ProjectMember.user_id == user.id,
            AgentDomain.is_active.is_(True),
            Project.is_active.is_(True),
        )
        .order_by(Project.id)
    )
    if user.is_pat and user.project_id is not None:
        # PAT 锁定唯一项目，禁止枚举操作员名下其他项目元信息。
        stmt = stmt.where(Project.id == user.project_id)
    rows = (await db.execute(stmt)).all()
    return [_project_out(project, role) for project, role in rows]


@router.post("/projects", status_code=201, summary="新建项目")
async def create_project(
    payload: ProjectCreate,
    db: AsyncSession = Depends(get_db),
    user: CurrentUser = Depends(get_current_user),
) -> dict:
    _require_platform_admin(user)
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
    await db.commit()
    return _project_out(project)


@router.patch("/projects/{project_id}", summary="调整项目配置")
async def update_project(
    project_id: int,
    payload: ProjectUpdate,
    db: AsyncSession = Depends(get_db),
    user: CurrentUser = Depends(get_current_user),
) -> dict:
    project = await _load_manageable_project(db, project_id, user, "project:manage")
    for key, value in payload.model_dump(exclude_none=True).items():
        setattr(project, key, value)
    await db.commit()
    return _project_out(project)


@router.get("/projects/{project_id}/members", summary="项目成员")
async def list_members(
    project_id: int,
    db: AsyncSession = Depends(get_db),
    user: CurrentUser = Depends(get_current_user),
) -> list[dict]:
    await _load_manageable_project(db, project_id, user, "project:members:manage")
    rows = (
        await db.execute(
            select(ProjectMember, SysUser, SysRole)
            .join(SysUser, SysUser.id == ProjectMember.user_id)
            .join(SysRole, SysRole.id == ProjectMember.role_id)
            .where(ProjectMember.project_id == project_id)
            .order_by(ProjectMember.id)
        )
    ).all()
    return [
        {
            "id": member.id,
            "user_id": account.id,
            "username": account.username,
            "display_name": account.display_name,
            "role_code": role.code,
            "role_name": role.name,
            "created_at": member.created_at,
        }
        for member, account, role in rows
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
    if account is None:
        raise NotFoundError("用户不存在")
    if payload.role_code not in PROJECT_ROLE_CODES:
        raise ValidationError("仅支持 PROJECT_* 项目角色")
    role = (
        await db.execute(
            select(SysRole).where(
                SysRole.code == payload.role_code, SysRole.scope == "PROJECT"
            )
        )
    ).scalar_one_or_none()
    if role is None:
        raise NotFoundError("项目角色不存在")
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
    await db.commit()
    return {
        "id": member.id,
        "project_id": project_id,
        "user_id": payload.user_id,
        "role_code": role.code,
    }


@router.patch("/projects/{project_id}/members/{member_id}", summary="调整成员角色")
async def update_member(
    project_id: int,
    member_id: int,
    payload: MemberUpdate,
    db: AsyncSession = Depends(get_db),
    user: CurrentUser = Depends(get_current_user),
) -> dict:
    await _load_manageable_project(db, project_id, user, "project:members:manage")
    member = await db.get(ProjectMember, member_id)
    if member is None or member.project_id != project_id:
        raise NotFoundError("项目成员不存在")
    if payload.role_code not in PROJECT_ROLE_CODES:
        raise ValidationError("仅支持 PROJECT_* 项目角色")
    role = (
        await db.execute(
            select(SysRole).where(
                SysRole.code == payload.role_code, SysRole.scope == "PROJECT"
            )
        )
    ).scalar_one_or_none()
    if role is None:
        raise NotFoundError("项目角色不存在")
    current_role = await db.scalar(
        select(SysRole.code).where(SysRole.id == member.role_id)
    )
    if (
        current_role == "PROJECT_OWNER"
        and payload.role_code != "PROJECT_OWNER"
        and not is_platform_admin(user)
        and await _count_owners(db, project_id) <= 1
    ):
        raise ConflictError("项目至少保留一位负责人，不能降级最后一位负责人")
    member.role_id = role.id
    await db.commit()
    return {"id": member.id, "role_code": role.code}


@router.delete("/projects/{project_id}/members/{member_id}", summary="移除项目成员")
async def delete_member(
    project_id: int,
    member_id: int,
    db: AsyncSession = Depends(get_db),
    user: CurrentUser = Depends(get_current_user),
) -> dict:
    await _load_manageable_project(db, project_id, user, "project:members:manage")
    member = await db.get(ProjectMember, member_id)
    if member is None or member.project_id != project_id:
        raise NotFoundError("项目成员不存在")
    current_role = await db.scalar(
        select(SysRole.code).where(SysRole.id == member.role_id)
    )
    if (
        current_role == "PROJECT_OWNER"
        and not is_platform_admin(user)
        and await _count_owners(db, project_id) <= 1
    ):
        raise ConflictError("项目至少保留一位负责人，不能移除最后一位负责人")
    # 人走失效：同事务吊销该成员在本项目的全部未吊销 PAT。
    await db.execute(
        update(SysApiToken)
        .where(
            SysApiToken.project_id == project_id,
            SysApiToken.user_id == member.user_id,
            SysApiToken.revoked_at.is_(None),
        )
        .values(revoked_at=now())
    )
    await db.delete(member)
    await db.commit()
    return {"deleted": True}


@router.get("/projects/{project_id}/tokens", summary="项目令牌列表")
async def list_tokens(
    project_id: int,
    db: AsyncSession = Depends(get_db),
    user: CurrentUser = Depends(get_current_user),
) -> list[dict]:
    await _load_manageable_project(db, project_id, user, "project:tokens:manage")
    stmt = select(SysApiToken).where(SysApiToken.project_id == project_id)
    if not is_platform_admin(user):
        owner = await _project_role(db, project_id, user.id)
        if owner != "PROJECT_OWNER":
            stmt = stmt.where(SysApiToken.user_id == user.id)
    rows = (
        await db.execute(stmt.order_by(SysApiToken.id.desc()))
    ).scalars().all()
    return [
        {
            "id": row.id,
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


@router.post("/projects/{project_id}/tokens", status_code=201, summary="签发项目令牌")
async def create_token(
    project_id: int,
    payload: TokenCreate,
    db: AsyncSession = Depends(get_db),
    user: CurrentUser = Depends(get_current_user),
) -> dict:
    project = await _load_manageable_project(
        db, project_id, user, "project:tokens:manage"
    )
    membership = (
        await db.execute(
            select(SysRole.code)
            .join(ProjectMember, ProjectMember.role_id == SysRole.id)
            .where(
                ProjectMember.project_id == project_id,
                ProjectMember.user_id == user.id,
                SysRole.status == "ACTIVE",
            )
        )
    ).scalar_one_or_none()
    if membership is None:
        raise ValidationError(
            "签发项目令牌前请先加入该项目成员（建议 PROJECT_OWNER）"
        )

    requested = [str(item).strip() for item in payload.scopes if str(item).strip()]
    if not requested:
        raise ValidationError("项目令牌必须显式声明至少一个 scopes 权限")
    forbidden = [item for item in requested if item == "*" or item in PAT_FORBIDDEN_PERMISSIONS]
    if forbidden:
        raise ValidationError(
            "项目令牌不能申请平台管理或项目管理权限: " + ", ".join(sorted(forbidden))
        )
    unknown = [item for item in requested if item not in ALL_PERMISSION_CODES]
    if unknown:
        raise ValidationError("包含未知权限码: " + ", ".join(sorted(unknown)))

    if not is_platform_admin(user):
        perms, _ = await compute_project_permissions(db, user, project)
        overreach = [item for item in requested if item not in perms]
        if overreach:
            raise ValidationError(
                "不能签发超出自身项目权限的令牌: " + ", ".join(sorted(overreach))
            )

    expires_at = (
        normalize_local(payload.expires_at)
        if payload.expires_at is not None
        else None
    )
    raw = f"{PAT_PREFIX}{secrets.token_urlsafe(32)}"
    token = SysApiToken(
        user_id=user.id,
        project_id=project_id,
        name=payload.name,
        token_prefix=raw[:16],
        token_hash=hashlib.sha256(raw.encode("utf-8")).hexdigest(),
        scopes=requested,
        expires_at=expires_at,
    )
    db.add(token)
    await db.commit()
    return {
        "id": token.id,
        "name": token.name,
        "token": raw,
        "token_prefix": token.token_prefix,
        "scopes": token.scopes,
        "expires_at": token.expires_at,
        "note": "明文令牌仅本次响应返回，请立即保存",
    }


@router.delete("/projects/{project_id}/tokens/{token_id}", summary="吊销项目令牌")
async def revoke_token(
    project_id: int,
    token_id: int,
    db: AsyncSession = Depends(get_db),
    user: CurrentUser = Depends(get_current_user),
) -> dict:
    await _load_manageable_project(db, project_id, user, "project:tokens:manage")
    token = await db.get(SysApiToken, token_id)
    if token is None or token.project_id != project_id:
        raise NotFoundError("项目令牌不存在")
    if not is_platform_admin(user):
        owner = await _project_role(db, project_id, user.id)
        if owner != "PROJECT_OWNER" and token.user_id != user.id:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="仅项目负责人或令牌本人可以吊销该令牌",
            )
    token.revoked_at = now()
    await db.commit()
    return {"revoked": True}
