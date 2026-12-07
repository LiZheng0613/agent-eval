"""角色与权限 Schema。"""

from __future__ import annotations

from pydantic import BaseModel, Field


class PermissionOut(BaseModel):
    id: int
    code: str
    name: str
    module: str
    action: str
    description: str | None = None
    sort: int = 0
    scope: str = "PROJECT"


class RoleOut(BaseModel):
    id: int
    code: str
    name: str
    description: str | None = None
    data_scope: str = "ALL"
    scope: str = "PLATFORM"
    is_system: bool = False
    status: str = "ACTIVE"
    user_count: int = 0
    seat_count: int = 0
    permission_count: int = 0
    dev_role_id: int | None = None
    qa_role_id: int | None = None
    # 锁定角色：前端禁用编辑 / 禁用 / 删除入口
    locked: bool = False
    # 当前登录操作者是否有权编辑/删改该角色（严格低于自身），及是否有权将该角色授予他人（低于或等于自身）
    can_manage: bool = True
    grantable: bool = True


class RoleDetail(RoleOut):
    permission_codes: list[str] = Field(default_factory=list)


class RoleCreate(BaseModel):
    code: str = Field(min_length=2, max_length=64)
    name: str = Field(min_length=1, max_length=64)
    description: str | None = Field(default=None, max_length=255)
    data_scope: str = "ALL"
    permission_codes: list[str] = Field(default_factory=list)
    scope: str = Field(default="PLATFORM", pattern="^(PLATFORM|DOMAIN|PROJECT)$")
    dev_role_id: int | None = None
    qa_role_id: int | None = None


class RoleUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=64)
    description: str | None = Field(default=None, max_length=255)
    data_scope: str | None = None
    status: str | None = Field(default=None, pattern="^(ACTIVE|DISABLED)$")
    # 仅 DOMAIN 角色可改；传 null 表示清空「无访问权限」
    dev_role_id: int | None = None
    qa_role_id: int | None = None
    update_derived_roles: bool = False


class RolePermissionsPayload(BaseModel):
    permission_codes: list[str] = Field(default_factory=list)
