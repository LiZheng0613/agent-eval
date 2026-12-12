"""ARCH-007 通知 Schema：收件箱、偏好、通道、订阅矩阵与投递记录。"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, Field


class NotificationOut(BaseModel):
    """兼容旧审计投影的最小通知视图。"""

    id: int
    title: str
    message: str
    level: Literal["info", "success", "warning", "error"] = "info"
    actor: str | None = None
    resource: str
    resource_id: str | None = None
    created_at: datetime


class NotificationDeliveryOut(BaseModel):
    id: int
    event_id: int
    delivery_kind: Literal["INBOX", "WEBSOCKET", "EXTERNAL"]
    status: str
    channel_id: int | None = None
    title: str
    message: str
    level: Literal["info", "success", "warning", "error"] = "info"
    category: str
    event_type: str
    project_id: int | None = None
    project_code: str | None = None
    domain_id: int | None = None
    resource_type: str | None = None
    resource_id: str | None = None
    actor_username: str | None = None
    agent_hint: dict[str, Any] | None = None
    payload: dict[str, Any] | None = None
    read_at: datetime | None = None
    sent_at: datetime | None = None
    http_status: int | None = None
    error_message: str | None = None
    attempts: int = 0
    created_at: datetime


class NotificationInboxOut(BaseModel):
    items: list[NotificationDeliveryOut]
    unread_count: int
    since_id: int | None = None
    # 页码分页（since_id 增量补推模式下列表按 id 升序，page 固定为 1）。
    total: int = 0
    page: int = 1
    page_size: int = 20


class QuietHoursConfig(BaseModel):
    enabled: bool = True
    start: str | None = Field(default=None, description="HH:MM")
    end: str | None = Field(default=None, description="HH:MM")


class NotificationPreferenceOut(BaseModel):
    inbox_enabled: bool = True
    websocket_enabled: bool = True
    external_push_enabled: bool = False
    quiet_hours: dict[str, Any] | None = None


class NotificationPreferenceUpdate(BaseModel):
    inbox_enabled: bool | None = None
    websocket_enabled: bool | None = None
    external_push_enabled: bool | None = None
    quiet_hours: dict[str, Any] | None = None


class NotificationChannelOut(BaseModel):
    id: int
    name: str
    channel_type: str
    is_active: bool
    config: dict[str, Any]
    quiet_hours: dict[str, Any] | None = None
    last_test_at: datetime | None = None
    last_test_status: str | None = None
    last_error: str | None = None
    created_at: datetime
    updated_at: datetime


class NotificationChannelCreate(BaseModel):
    name: str = Field(min_length=1, max_length=128)
    channel_type: str = "GENERIC_WEBHOOK"
    is_active: bool = True
    config: dict[str, Any] = Field(default_factory=dict)
    quiet_hours: dict[str, Any] | None = None


class NotificationChannelUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=128)
    channel_type: str | None = None
    is_active: bool | None = None
    config: dict[str, Any] | None = None
    quiet_hours: dict[str, Any] | None = None


class NotificationSubscriptionOut(BaseModel):
    id: int
    target_kind: Literal["INBOX", "WEBSOCKET", "CHANNEL"]
    channel_id: int | None = None
    event_type: str
    enabled: bool = True
    scope_type: Literal["ALL_ACCESSIBLE", "DOMAIN", "PROJECT", "OWN_ONLY"] = (
        "ALL_ACCESSIBLE"
    )
    domain_id: int | None = None
    project_id: int | None = None
    condition_config: dict[str, Any] | None = None
    default_inbox: bool = True
    default_websocket: bool = True


class NotificationSubscriptionCell(BaseModel):
    target_kind: Literal["INBOX", "WEBSOCKET", "CHANNEL"]
    event_type: str
    channel_id: int | None = None
    enabled: bool = True
    scope_type: Literal["ALL_ACCESSIBLE", "DOMAIN", "PROJECT", "OWN_ONLY"] = (
        "ALL_ACCESSIBLE"
    )
    domain_id: int | None = None
    project_id: int | None = None
    condition_config: dict[str, Any] | None = None


class NotificationMatrixUpdate(BaseModel):
    rows: list[NotificationSubscriptionCell] = Field(default_factory=list)
    replace: bool = True


class NotificationChannelTypeOut(BaseModel):
    channel_type: str
    display_name: str
    config_schema: dict[str, Any]


class NotificationConditionOut(BaseModel):
    condition_key: str
    display_name: str
    value_schema: dict[str, Any]


class NotificationEventCatalogItem(BaseModel):
    event_type: str
    category: str
    category_label: str
    display_name: str
    description: str
    required_permission: str
    scope: str
    default_level: str
    default_inbox: bool = True
    default_websocket: bool = True
    suggested_tools: list[str] = Field(default_factory=list)
    suggested_prompt: str | None = None


class NotificationCatalogGroup(BaseModel):
    category: str
    label: str
    events: list[NotificationEventCatalogItem]


class NotificationCatalogOut(BaseModel):
    groups: list[NotificationCatalogGroup]
    channels: list[NotificationChannelTypeOut]
    conditions: list[NotificationConditionOut]
    defaults: NotificationPreferenceOut


class NotificationDeliveryLogOut(BaseModel):
    items: list[NotificationDeliveryOut]
    total: int
    page: int
    page_size: int


class NotificationTestResultOut(BaseModel):
    ok: bool
    http_status: int | None = None
    error_message: str | None = None
    last_test_at: datetime | None = None
    last_test_status: str | None = None
