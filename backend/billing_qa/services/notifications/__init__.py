"""ARCH-007 通知服务包：可插拔事件目录 / 条件 / 通道 + 收件箱与 Outbox。

兼容说明：原单文件 ``services/notifications.py`` 已迁移为 ``legacy_audit.py``，
``list_notifications`` / ``_project`` 继续从这里导出，供历史只读审计投影与
存量测试复用；新业务统一使用 :func:`emit_notification_event` 写入统一事件表。
"""

from __future__ import annotations

from billing_qa.services.notifications.catalog import (
    NotificationEventDef,
    all_event_defs,
    catalog_grouped,
    event_catalog,
    get_event_def,
    register_notification_event,
)
from billing_qa.services.notifications.channels import (
    channel_catalog,
    get_notification_channel,
    register_notification_channel,
)
from billing_qa.services.notifications.conditions import (
    BaseSubscriptionCondition,
    condition_catalog,
    evaluate_conditions,
    register_condition,
)
from billing_qa.services.notifications.emitter import (
    emit_notification_event,
    emit_notification_event_task,
)
from billing_qa.services.notifications.legacy_audit import _project, list_notifications

__all__ = [
    "BaseSubscriptionCondition",
    "NotificationEventDef",
    "_project",
    "all_event_defs",
    "catalog_grouped",
    "channel_catalog",
    "condition_catalog",
    "emit_notification_event",
    "emit_notification_event_task",
    "evaluate_conditions",
    "event_catalog",
    "get_event_def",
    "get_notification_channel",
    "list_notifications",
    "register_condition",
    "register_notification_channel",
    "register_notification_event",
]
