"""两级空间管理：Domain / Project / Member / Project-Scoped PAT。"""

from __future__ import annotations

import hashlib
import secrets
from datetime import datetime

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from billing_qa.core.context import CurrentUser
from billing_qa.core.exceptions import ConflictError, NotFoundError, ValidationError
from billing_qa.core.permissions import PROJECT_ROLE_CODES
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
    scopes: list[str] = Field(default_factory=list)
    expires_at: datetime | None = None


def _require_platform_admin(user: CurrentUser) -> None:
    if not user.is_admin:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="需要平台管理员权限")


def _domain_out(domain: AgentDomain) -> dict:
    return {
        "id": domain.id,
        "code": domain.code,
        "name": domain.name,
        "description": domain.description,
        "is_active": domain.is_active,
    }


def _project_out(project: Project, role_code: str | None = None) -> dict:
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


async def _assert_project_admin(db: AsyncSession, project_id: int, user: CurrentUser) -> None:
    if user.is_admin:
        return
    role = await _project_role(db, project_id, user.id)
    if role not in {"PROJECT_OWNER", "PROJECT_MAINTAINER"}:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="需要项目负责人权限")


@router.get("/my", summary="我的业务域与项目")
async def my_workspaces(
    db: AsyncSession = Depends(get_db),
    user: CurrentUser = Depends(get_current_user),
) -> dict:
    if user.is_admin:
        rows = (
            await db.execute(
                select(Project, AgentDomain)
                .join(AgentDomain, AgentDomain.id == Project.domain_id)
                .order_by(AgentDomain.id, Project.id)
            )
        ).all()
        role_map: dict[int, str] = {}
    else:
        rows = (
            await db.execute(
                select(Project, AgentDomain, SysRole.code)
                .join(AgentDomain, AgentDomain.id == Project.domain_id)
                .join(ProjectMember, ProjectMember.project_id == Project.id)
                .join(SysRole, SysRole.id == ProjectMember.role_id)
                .where(ProjectMember.user_id == user.id)
                .order_by(AgentDomain.id, Project.id)
            )
        ).all()
        role_map = {project.id: role_code for project, _domain, role_code in rows}

    domains: dict[int, dict] = {}
    for row in rows:
        project, domain = row[0], row[1]
        entry = domains.setdefault(
            domain.id, {"domain": _domain_out(domain), "projects": []}
        )
        entry["projects"].append(_project_out(project, role_map.get(project.id)))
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


@router.get("/projects", summary="项目列表")
async def list_projects(
    db: AsyncSession = Depends(get_db),
    user: CurrentUser = Depends(get_current_user),
) -> list[dict]:
    if user.is_admin:
        projects = (await db.execute(select(Project).order_by(Project.id))).scalars().all()
        return [_project_out(item) for item in projects]
    rows = (
        await db.execute(
            select(Project, SysRole.code)
            .join(ProjectMember, ProjectMember.project_id == Project.id)
            .join(SysRole, SysRole.id == ProjectMember.role_id)
            .where(ProjectMember.user_id == user.id)
            .order_by(Project.id)
        )
    ).all()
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
    project = await db.get(Project, project_id)
    if project is None:
        raise NotFoundError("项目不存在")
    await _assert_project_admin(db, project_id, user)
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
    await _assert_project_admin(db, project_id, user)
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
    await _assert_project_admin(db, project_id, user)
    account = await db.get(SysUser, payload.user_id)
    if account is None:
        raise NotFoundError("用户不存在")
    if payload.role_code not in PROJECT_ROLE_CODES:
        raise ValidationError("仅支持 PROJECT_* 项目角色")
    role = (
        await db.execute(select(SysRole).where(SysRole.code == payload.role_code))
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
    return {"id": member.id, "project_id": project_id, "user_id": payload.user_id, "role_code": role.code}


@router.patch("/projects/{project_id}/members/{member_id}", summary="调整成员角色")
async def update_member(
    project_id: int,
    member_id: int,
    payload: MemberUpdate,
    db: AsyncSession = Depends(get_db),
    user: CurrentUser = Depends(get_current_user),
) -> dict:
    await _assert_project_admin(db, project_id, user)
    member = await db.get(ProjectMember, member_id)
    if member is None or member.project_id != project_id:
        raise NotFoundError("项目成员不存在")
    if payload.role_code not in PROJECT_ROLE_CODES:
        raise ValidationError("仅支持 PROJECT_* 项目角色")
    role = (
        await db.execute(select(SysRole).where(SysRole.code == payload.role_code))
    ).scalar_one_or_none()
    if role is None:
        raise NotFoundError("项目角色不存在")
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
    await _assert_project_admin(db, project_id, user)
    member = await db.get(ProjectMember, member_id)
    if member is None or member.project_id != project_id:
        raise NotFoundError("项目成员不存在")
    await db.delete(member)
    await db.commit()
    return {"deleted": True}


@router.get("/projects/{project_id}/tokens", summary="项目令牌列表")
async def list_tokens(
    project_id: int,
    db: AsyncSession = Depends(get_db),
    user: CurrentUser = Depends(get_current_user),
) -> list[dict]:
    await _assert_project_admin(db, project_id, user)
    rows = (await db.execute(
        select(SysApiToken).where(SysApiToken.project_id == project_id).order_by(SysApiToken.id.desc())
    )).scalars().all()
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
    await _assert_project_admin(db, project_id, user)
    if await db.get(Project, project_id) is None:
        raise NotFoundError("项目不存在")
    raw = f"{PAT_PREFIX}{secrets.token_urlsafe(32)}"
    token = SysApiToken(
        user_id=user.id,
        project_id=project_id,
        name=payload.name,
        token_prefix=raw[:16],
        token_hash=hashlib.sha256(raw.encode("utf-8")).hexdigest(),
        scopes=payload.scopes,
        expires_at=payload.expires_at,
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
    await _assert_project_admin(db, project_id, user)
    token = await db.get(SysApiToken, token_id)
    if token is None or token.project_id != project_id:
        raise NotFoundError("项目令牌不存在")
    token.revoked_at = now()
    await db.commit()
    return {"revoked": True}
