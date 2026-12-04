"""认证 Schema。"""

from __future__ import annotations

from pydantic import BaseModel, Field, field_validator

from billing_qa.core.security import validate_password_strength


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
