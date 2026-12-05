"""ARCH-007 分发器：WebSocket 实时广播 + 外部 Outbox 指数退避投递。"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

import httpx
from sqlalchemy import or_, select

from billing_qa.core.crypto import decrypt_value
from billing_qa.core.event_bus import event_bus
from billing_qa.core.logging import get_logger
from billing_qa.core.net_guard import safe_client_kwargs
from billing_qa.db.session import open_bypass_session
from billing_qa.models.notification import (
    NotificationChannel,
    NotificationDelivery,
    NotificationEvent,
)
from billing_qa.models.user import SysUser
from billing_qa.services.notifications.channels.base import (
    ChannelSendContext,
    NotificationEventSnapshot,
)
from billing_qa.services.notifications.channels.registry import (
    get_notification_channel,
)
from billing_qa.services.notifications.matcher import (
    DEFAULT_BACKOFF_SECONDS,
    MAX_ATTEMPTS,
)

logger = get_logger(__name__)


def snapshot_from_event(event: NotificationEvent) -> NotificationEventSnapshot:
    return NotificationEventSnapshot(
        event_uid=event.event_uid,
        event_type=event.event_type,
        category=event.category,
        level=event.level,
        title=event.title,
        message=event.message,
        project_id=event.project_id,
        project_code=event.project_code,
        domain_id=event.domain_id,
        stage=event.stage,
        resource_type=event.resource_type,
        resource_id=event.resource_id,
        actor_username=event.actor_username,
        payload=dict(event.payload_json or {}),
        created_at=event.created_at,
    )


def delivery_frame(delivery: NotificationDelivery, event: NotificationEvent) -> dict[str, Any]:
    """WebSocket 下行帧（``notification.created``）。"""
    return {
        "type": "notification.created",
        "data": {
            "delivery_id": int(delivery.id),
            "event_id": int(event.id),
            "event_uid": event.event_uid,
            "event_type": event.event_type,
            "category": event.category,
            "level": event.level,
            "title": event.title,
            "message": event.message,
            "project_id": event.project_id,
            "project_code": event.project_code,
            "domain_id": event.domain_id,
            "stage": event.stage,
            "resource_type": event.resource_type,
            "resource_id": event.resource_id,
            "actor_username": event.actor_username,
            "payload": dict(event.payload_json or {}),
            "agent_hint": dict(event.agent_hint_json or {}),
            "created_at": event.created_at.isoformat() if event.created_at else None,
            "read_at": delivery.read_at.isoformat() if delivery.read_at else None,
        },
    }


def recipient_config(config_json: dict[str, Any] | None) -> dict[str, Any]:
    """把 ``*_encrypted`` 密文解密为插件可用的明文配置；``***`` 保留原值语义。"""
    resolved: dict[str, Any] = {}
    for key, value in dict(config_json or {}).items():
        if key.endswith("_encrypted"):
            base = key[: -len("_encrypted")]
            if value in (None, "", "***"):
                resolved.setdefault(base, value)
            else:
                resolved[base] = decrypt_value(str(value))
        else:
            resolved[key] = value
    return resolved


async def publish_realtime_deliveries(delivery_ids: list[int]) -> int:
    """把已展开的 ``WEBSOCKET`` 投递发布到 EventBus 并标记 SENT。"""
    if not delivery_ids:
        return 0
    published = 0
    try:
        async with open_bypass_session() as db:
            rows = await db.execute(
                select(NotificationDelivery).where(
                    NotificationDelivery.id.in_(delivery_ids),
                    NotificationDelivery.delivery_kind == "WEBSOCKET",
                    NotificationDelivery.status == "PENDING",
                )
            )
            deliveries = list(rows.scalars().all())
            if not deliveries:
                return 0
            events: dict[int, NotificationEvent] = {}
            for event_id in {int(item.event_id) for item in deliveries}:
                event = await db.get(NotificationEvent, event_id)
                if event is not None:
                    events[event_id] = event
            for delivery in deliveries:
                event = events.get(int(delivery.event_id))
                if event is None:
                    continue
                await event_bus.publish_notification(
                    int(delivery.user_id), delivery_frame(delivery, event)
                )
                delivery.status = "SENT"
                delivery.sent_at = datetime.now()
                published += 1
            await db.commit()
    except Exception:
        logger.exception("WebSocket 通知广播失败")
    return published


async def _load_due_deliveries(limit: int, now: datetime) -> list[int]:
    async with open_bypass_session() as db:
        rows = await db.execute(
            select(NotificationDelivery.id)
            .where(
                NotificationDelivery.delivery_kind == "EXTERNAL",
                NotificationDelivery.status.in_(("PENDING", "FAILED")),
                or_(
                    NotificationDelivery.next_retry_at.is_(None),
                    NotificationDelivery.next_retry_at <= now,
                ),
            )
            .order_by(NotificationDelivery.next_retry_at.asc(), NotificationDelivery.id.asc())
            .limit(max(1, int(limit)))
        )
        return [int(item) for item in rows.scalars().all()]


async def _process_external(delivery_id: int, client: httpx.AsyncClient) -> bool:
    async with open_bypass_session() as db:
        delivery = await db.get(NotificationDelivery, delivery_id)
        if delivery is None or delivery.delivery_kind != "EXTERNAL":
            return False
        if delivery.status not in {"PENDING", "FAILED"}:
            return False
        event = await db.get(NotificationEvent, delivery.event_id)
        channel = (
            await db.get(NotificationChannel, delivery.channel_id)
            if delivery.channel_id is not None
            else None
        )
        if event is None or channel is None or not channel.is_active:
            delivery.status = "DEAD"
            delivery.error_message = "事件或外部通道不存在 / 已停用"
            await db.commit()
            return False
        recipient = await db.get(SysUser, delivery.user_id)
        plugin = get_notification_channel(channel.channel_type)
        if plugin is None:
            delivery.status = "DEAD"
            delivery.error_message = f"未注册的通道类型: {channel.channel_type}"
            await db.commit()
            return False
        config = recipient_config(channel.config_json)
        try:
            config = plugin.validate_config(config)
        except Exception as exc:
            delivery.status = "DEAD"
            delivery.error_message = f"通道配置校验失败: {exc}"
            await db.commit()
            return False
        ctx = ChannelSendContext(
            event=snapshot_from_event(event),
            agent_hint=dict(event.agent_hint_json or {}),
            recipient_user_id=int(delivery.user_id),
            recipient_username=recipient.username if recipient is not None else str(delivery.user_id),
            channel_id=int(channel.id),
            channel_name=channel.name,
            config=config,
            http_client=client,
            timeout_seconds=float(config.get("timeout_seconds") or 5.0),
        )
        delivery.status = "SENDING"
        delivery.attempts = int(delivery.attempts or 0) + 1
        await db.commit()

        try:
            result = await plugin.send(ctx)
        except Exception as exc:
            logger.exception("通知外部投递异常 delivery=%s", delivery_id)
            result = None
            error_message = f"插件异常: {type(exc).__name__}"

        if result is not None and result.ok:
            delivery.status = "SENT"
            delivery.http_status = result.http_status
            delivery.error_message = None
            delivery.sent_at = datetime.now()
        else:
            attempts = int(delivery.attempts or 0)
            retryable = True if result is None else bool(result.retryable)
            delivery.http_status = None if result is None else result.http_status
            delivery.error_message = (
                error_message if result is None else (result.error_message or "投递失败")
            )
            if retryable and attempts < MAX_ATTEMPTS:
                delay = DEFAULT_BACKOFF_SECONDS[min(attempts - 1, len(DEFAULT_BACKOFF_SECONDS) - 1)]
                delivery.status = "FAILED"
                delivery.next_retry_at = datetime.now() + timedelta(seconds=delay)
            else:
                delivery.status = "DEAD"
                delivery.next_retry_at = None
        await db.commit()
        return delivery.status == "SENT"


async def dispatch_pending_events(*, limit: int = 50) -> int:
    """兜底：把未展开的 ``NotificationEvent`` 重新按实时矩阵展开。"""
    from billing_qa.services.notifications.catalog import get_event_def
    from billing_qa.services.notifications.matcher import match_event

    expanded = 0
    ws_ids: list[int] = []
    try:
        async with open_bypass_session() as db:
            rows = await db.execute(
                select(NotificationEvent)
                .where(NotificationEvent.dispatch_status == "PENDING")
                .order_by(NotificationEvent.id.asc())
                .limit(max(1, int(limit)))
            )
            for event in rows.scalars().all():
                defn = get_event_def(event.event_type)
                if defn is None:
                    event.dispatch_status = "DISPATCHED"
                    continue
                deliveries = await match_event(db, event, defn)
                ws_ids.extend(
                    int(item.id)
                    for item in deliveries
                    if item.delivery_kind == "WEBSOCKET"
                )
                expanded += 1
            await db.commit()
    except Exception:
        logger.exception("未展开通知事件兜底分发失败")
        return 0
    if ws_ids:
        await publish_realtime_deliveries(ws_ids)
    return expanded


async def run_outbox_once(*, limit: int = 50, now: datetime | None = None) -> int:
    """Cron 单轮：扫描到期 EXTERNAL Outbox 并投递；返回成功发送数。"""
    reference = now or datetime.now()
    ids = await _load_due_deliveries(limit, reference)
    if not ids:
        return 0
    sent = 0
    async with httpx.AsyncClient(
        **safe_client_kwargs(timeout=15.0, limits=httpx.Limits(max_connections=10))
    ) as client:
        for delivery_id in ids:
            try:
                if await _process_external(delivery_id, client):
                    sent += 1
            except Exception:
                logger.exception("Outbox 投递失败 delivery=%s", delivery_id)
    return sent


__all__ = [
    "delivery_frame",
    "dispatch_pending_events",
    "publish_realtime_deliveries",
    "recipient_config",
    "run_outbox_once",
    "snapshot_from_event",
]
