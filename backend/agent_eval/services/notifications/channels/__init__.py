"""通道 SPI 包入口：导入即完成内置通道与插件自动发现。"""

from __future__ import annotations

from agent_eval.services.notifications.channels.base import (
    BaseNotificationChannel,
    ChannelSendContext,
    ChannelSendResult,
    NotificationEventSnapshot,
)
from agent_eval.services.notifications.channels.registry import (
    channel_catalog,
    channel_types,
    get_notification_channel,
    load_channels,
    register_notification_channel,
    reset_channel_registry,
)

__all__ = [
    "BaseNotificationChannel",
    "ChannelSendContext",
    "ChannelSendResult",
    "NotificationEventSnapshot",
    "channel_catalog",
    "channel_types",
    "get_notification_channel",
    "load_channels",
    "register_notification_channel",
    "reset_channel_registry",
]
