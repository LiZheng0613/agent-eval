"""认证 Schema。"""

from __future__ import annotations

from pydantic import BaseModel, Field, field_validator

from agent_eval.core.security import validate_password_strength


class LoginRequest(BaseModel):
    username: str = Field(min_length=1, max_length=64)
    password: str = Field(min_length=1, max_length=128)


class UserProfile(BaseModel):
    id: int
    username: str
    display_name: str
    roles: list[str] = Field(default_factory=list)
    permissions: list[str] = Field(default_factory=list)
    must_change_password: bool = False


class TokenResponse(BaseModel):
    access_token: str
    token_type: str = "bearer"
    expires_in: int
    username: str
    user: UserProfile


class UserInfo(UserProfile):
    # 兼容旧前端字段
    role: str = ""


class ChangePasswordRequest(BaseModel):
    old_password: str = Field(min_length=1, max_length=128)
    # P2-13：新密码最小长度 ≥ 8 且 UTF-8 ≤ 72 字节
    new_password: str = Field(min_length=1, max_length=128)

    @field_validator("new_password")
    @classmethod
    def _new_password_strong(cls, value: str) -> str:
        return validate_password_strength(value)


class RegistrationConfigOut(BaseModel):
    """公开注册配置：仅返回模式与密码规则，绝不暴露敏感配置。"""

    mode: str
    password_min_length: int = 8
    password_max_bytes: int = 72
    invite_required: bool = False


class RegisterRequest(BaseModel):
    """自助注册请求：服务端忽略任何伪造的角色 / 状态字段（模型中根本不定义这些字段）。"""

    username: str = Field(min_length=3, max_length=32)
    display_name: str = Field(min_length=1, max_length=64)
    email: str | None = Field(default=None, max_length=128)
    phone: str | None = Field(default=None, max_length=32)
    password: str = Field(min_length=1, max_length=128)
    invite_code: str | None = Field(default=None, max_length=32)

    @field_validator("password")
    @classmethod
    def _password_strong(cls, value: str) -> str:
        return validate_password_strength(value)


class TokenCreateRequest(BaseModel):
    """签发 MCP / API 令牌请求（ARCH-001 §7）。"""

    name: str = Field(min_length=1, max_length=128)
    scopes: list[str] = Field(min_length=1)
    scope_type: str = Field(default="PROJECT", pattern="^(PROJECT|USER|GLOBAL)$")
    project_id: int | None = Field(default=None, description="PROJECT 令牌绑定的项目")
    allowed_project_ids: list[int] | None = Field(
        default=None,
        description="USER 令牌的项目白名单；新签发时必填且至少包含 1 个项目",
    )
    expires_in_days: float | None = Field(default=None, gt=0, le=365, description="有效期（天）；PROJECT / USER 令牌必填")


class RegisterResponse(BaseModel):
    """注册结果：``ACTIVE`` 直接签发 JWT；``PENDING`` 仅返回待审批状态。"""

    status: str
    access_token: str | None = None
    token_type: str = "bearer"
    expires_in: int | None = None
    username: str | None = None
    user: UserProfile | None = None
    message: str | None = None
