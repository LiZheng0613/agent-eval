"""ARCH-007 扩展点 1：通知通道 SPI 协议与上下文 DTO。

插件只接收已完成实时 RBAC 验权、敏感字段解密与 SSRF 预校验的
:class:`ChannelSendContext`，不得在插件内直连数据库或跨用户查询。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, ClassVar, Protocol, runtime_checkable


@dataclass(frozen=True, slots=True)
class NotificationEventSnapshot:
    """脱敏事件快照（外部推送体唯一允许的数据来源）。"""

    event_uid: str
    event_type: str
    category: str
    level: str
    title: str
    message: str
    project_id: int | None = None
    project_code: str | None = None
    domain_id: int | None = None
    stage: str | None = None
    resource_type: str | None = None
    resource_id: str | None = None
    actor_username: str | None = None
    payload: dict[str, Any] = field(default_factory=dict)
    created_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class ChannelSendContext:
    """一次外部投递的完整上下文。"""

    event: NotificationEventSnapshot
    agent_hint: dict[str, Any]
    recipient_user_id: int
    recipient_username: str
    channel_id: int
    channel_name: str
    config: dict[str, Any]
    http_client: Any
    timeout_seconds: float = 5.0


@dataclass(slots=True)
class ChannelSendResult:
    ok: bool
    http_status: int | None = None
    error_message: str | None = None
    retryable: bool = True


@runtime_checkable
class BaseNotificationChannel(Protocol):
    """通道插件协议。"""

    channel_type: ClassVar[str]
    display_name: ClassVar[str]
    config_schema: ClassVar[dict[str, Any]]

    def validate_config(self, config: dict[str, Any]) -> dict[str, Any]: ...

    async def send(self, ctx: ChannelSendContext) -> ChannelSendResult: ...


__all__ = [
    "BaseNotificationChannel",
    "ChannelSendContext",
    "ChannelSendResult",
    "NotificationEventSnapshot",
]
