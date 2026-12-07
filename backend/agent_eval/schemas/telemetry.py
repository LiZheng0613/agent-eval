"""TelemetryProvider（外部运行底座）Schema。"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, Field, field_validator

from agent_eval.core.net_guard import assert_url_syntax
from agent_eval.schemas.common import ORMModel

DEFAULT_RETRY_DELAYS: list[float] = [5.0, 15.0, 45.0, 120.0]


class TelemetryProviderBase(BaseModel):
    code: str = Field(min_length=1, max_length=64)
    name: str = Field(min_length=1, max_length=128)
    provider_type: str = Field(default="GENERIC_HTTP", min_length=1, max_length=48)
    base_url: str = Field(min_length=1, max_length=512)
    auth_config: dict[str, Any] | None = None
    sync_timeout_seconds: float = Field(default=3.0, gt=0, le=60)
    max_concurrency: int = Field(default=20, ge=1, le=1000)
    async_retry_delays: list[float] = Field(
        default_factory=lambda: list(DEFAULT_RETRY_DELAYS)
    )
    collector_config: dict[str, Any] | None = None
    is_active: bool = True

    @field_validator("base_url")
    @classmethod
    def _check_base_url(cls, value: str) -> str:
        if not value.startswith(("http://", "https://")):
            raise ValueError("base_url 必须以 http:// 或 https:// 开头")
        normalized = value.rstrip("/")
        assert_url_syntax(normalized, field="telemetry_provider.base_url")
        return normalized

    @field_validator("async_retry_delays")
    @classmethod
    def _check_delays(cls, value: list[float]) -> list[float]:
        cleaned = [float(item) for item in value if float(item) > 0]
        if not cleaned:
            raise ValueError("async_retry_delays 至少包含一个正数延迟")
        if len(cleaned) > 20:
            raise ValueError("async_retry_delays 最多 20 个")
        return cleaned


class TelemetryProviderCreate(TelemetryProviderBase):
    scope: Literal["STAGE", "DOMAIN", "PLATFORM"] = "STAGE"


class TelemetryProviderUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=128)
    provider_type: str | None = Field(default=None, min_length=1, max_length=48)
    base_url: str | None = None
    auth_config: dict[str, Any] | None = None
    sync_timeout_seconds: float | None = Field(default=None, gt=0, le=60)
    max_concurrency: int | None = Field(default=None, ge=1, le=1000)
    async_retry_delays: list[float] | None = None
    collector_config: dict[str, Any] | None = None
    is_active: bool | None = None

    @field_validator("base_url")
    @classmethod
    def _check_base_url(cls, value: str | None) -> str | None:
        if value is None:
            return None
        if not value.startswith(("http://", "https://")):
            raise ValueError("base_url 必须以 http:// 或 https:// 开头")
        normalized = value.rstrip("/")
        assert_url_syntax(normalized, field="telemetry_provider.base_url")
        return normalized


class TelemetryProviderOut(ORMModel):
    id: int
    project_id: int | None = None
    domain_id: int | None = None
    scope_type: str = "STAGE"
    code: str
    name: str
    provider_type: str
    base_url: str
    auth_config: dict[str, Any] | None = None
    sync_timeout_seconds: float = 3.0
    max_concurrency: int = 20
    async_retry_delays: list[float] | None = None
    collector_config: dict[str, Any] | None = None
    is_active: bool = True
    version: int = 1
    forked_from_id: int | None = None
    forked_from_version: int | None = None
    deprecated_at: datetime | None = None
    upstream_updated: bool = False
    upstream_version: int | None = None
    created_at: datetime
    updated_at: datetime


class TelemetryProviderTypeOut(BaseModel):
    provider_type: str
    display_name: str
    config_schema: dict[str, Any] = Field(default_factory=dict)


class TelemetryProbeRequest(BaseModel):
    """探活：可传已保存 provider_id，也可直接传临时配置。"""

    provider_id: int | None = Field(default=None, ge=1)
    provider_type: str | None = None
    base_url: str | None = None
    auth_config: dict[str, Any] | None = None
    collector_config: dict[str, Any] | None = None
    health_path: str | None = "/"

    @field_validator("base_url")
    @classmethod
    def _check_base_url(cls, value: str | None) -> str | None:
        if value is None:
            return None
        if not value.startswith(("http://", "https://")):
            raise ValueError("base_url 必须以 http:// 或 https:// 开头")
        normalized = value.rstrip("/")
        assert_url_syntax(normalized, field="telemetry_provider.base_url")
        return normalized


class TelemetryProbeResult(BaseModel):
    ok: bool
    message: str
    provider_type: str
    latency_ms: float | None = None


class TelemetryRefreshResult(BaseModel):
    execution_id: int
    telemetry_status: str
    telemetry_attempts: int = 0
    telemetry_next_retry_at: datetime | None = None
    message: str
