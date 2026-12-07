"""用户管理 Schema。"""

from __future__ import annotations

import re
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field, field_validator

from agent_eval.core.security import validate_password_strength

_USERNAME_RE = re.compile(r"^[A-Za-z0-9_.-]{3,32}$")


class RoleBrief(BaseModel):
    id: int
    code: str
    name: str
    scope: str = "PLATFORM"


class UserOut(BaseModel):
    id: int
    username: str
    display_name: str
    email: str | None = None
    phone: str | None = None
    status: str
    roles: list[RoleBrief] = Field(default_factory=list)
    last_login_at: datetime | None = None
    created_at: datetime | None = None
    must_change_password: bool = False
    # ARCH-001 §9.2：领域 / 项目数（直属项目数）
    domain_count: int = 0
    project_count: int = 0
    # 当前登录操作者是否有权管理该用户（严格上下级判定：目标平台权限严格低于自身）
    can_manage: bool = True


class UserOptionOut(BaseModel):
    """责任人 / 负责人模糊搜索候选（仅暴露身份展示字段，不含邮箱与手机号）。"""

    id: int
    username: str
    display_name: str


class DomainMembership(BaseModel):
    domain_id: int
    domain_code: str
    domain_name: str
    role_id: int
    role_code: str
    role_name: str


class ProjectMembership(BaseModel):
    project_id: int
    project_code: str
    project_name: str
    stage: str
    role_id: int
    role_code: str
    role_name: str


class UserDetail(UserOut):
    last_login_ip: str | None = None
    created_by: int | None = None
    updated_at: datetime | None = None
    domains: list[DomainMembership] = Field(default_factory=list)
    projects: list[ProjectMembership] = Field(default_factory=list)


class UserCreate(BaseModel):
    username: str = Field(min_length=3, max_length=32)
    display_name: str = Field(min_length=1, max_length=64)
    email: str | None = Field(default=None, max_length=128)
    phone: str | None = Field(default=None, max_length=32)
    # P2-13：最小长度 ≥ 8 且 UTF-8 ≤ 72 字节（超限显式 422，不再被 bcrypt 静默截断）
    password: str = Field(min_length=1, max_length=128)
    role_ids: list[int] = Field(default_factory=list)

    @field_validator("username")
    @classmethod
    def _username_valid(cls, value: str) -> str:
        value = value.strip()
        if not _USERNAME_RE.match(value):
            raise ValueError("用户名只能包含字母、数字、下划线、点和短横线，长度 3–32")
        return value

    @field_validator("password")
    @classmethod
    def _password_strong(cls, value: str) -> str:
        return validate_password_strength(value)


class UserUpdate(BaseModel):
    display_name: str | None = Field(default=None, min_length=1, max_length=64)
    email: str | None = Field(default=None, max_length=128)
    phone: str | None = Field(default=None, max_length=32)
    status: Literal["ACTIVE", "DISABLED", "LOCKED"] | None = None


class RoleAssignment(BaseModel):
    role_ids: list[int] = Field(default_factory=list)


class DomainRoleAssignment(BaseModel):
    domain_id: int
    role_id: int


class UserDomainRolesPayload(BaseModel):
    """全量设置用户的多业务域角色；空列表表示移除全部领域角色。"""

    assignments: list[DomainRoleAssignment] = Field(default_factory=list)


class ResetPasswordOut(BaseModel):
    temp_password: str
    message: str = "临时密码仅展示一次，请要求用户首次登录后修改"
