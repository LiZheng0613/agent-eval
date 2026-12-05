"""通用 Schema。"""

from __future__ import annotations

from typing import Generic, TypeVar

from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field, field_validator

T = TypeVar("T")


class ORMModel(BaseModel):
    model_config = ConfigDict(from_attributes=True)


class Page(BaseModel, Generic[T]):
    items: list[T]
    total: int
    page: int = 1
    page_size: int = 20


class MessageResponse(BaseModel):
    message: str
    detail: str | None = None


class IdResponse(BaseModel):
    id: int


class KeyValue(BaseModel):
    key: str
    value: str


class ErrorBody(BaseModel):
    code: str = Field(examples=["BUSINESS_ERROR"])
    message: str


class PaginationQuery(BaseModel):
    page: int = Field(default=1, ge=1)
    page_size: int = Field(default=20, ge=1, le=200)


class CollaborationOutMixin(BaseModel):
    """ARCH-001 §4.2：L2 资产统一协作 / 遮蔽状态字段。"""

    version: int = 1
    forked_from_id: int | None = None
    forked_from_version: int | None = None
    deprecated_at: datetime | None = None
    upstream_updated: bool = False
    upstream_version: int | None = None

    @field_validator("version", mode="before")
    @classmethod
    def _coerce_version(cls, value: object) -> object:
        # 存量行 / 测试桩未带版本列时按 v1 处理
        return 1 if value is None else value
