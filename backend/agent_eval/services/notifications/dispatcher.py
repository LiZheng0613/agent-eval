"""ARCH-007 分发器：WebSocket 实时广播 + 外部 Outbox 指数退避投递。"""

from __future__ import annotations

from collections.abc import Iterable
from datetime import datetime, timedelta
from typing import Any

import httpx
from sqlalchemy import and_, false, or_, select, tuple_, update
from sqlalchemy.ext.asyncio import AsyncSession

from agent_eval.core.crypto import decrypt_value
from agent_eval.core.event_bus import event_bus
from agent_eval.core.logging import get_logger
from agent_eval.core.net_guard import safe_client_kwargs
from agent_eval.db.session import open_bypass_session
from agent_eval.models.notification import (
    NotificationChannel,
    NotificationDelivery,
    NotificationEvent,
    NotificationPreference,
)
from agent_eval.models.user import SysUser
from agent_eval.services.notifications.channels.base import (
    ChannelSendContext,
    NotificationEventSnapshot,
)
from agent_eval.services.notifications.channels.registry import (
    get_notification_channel,
)
from agent_eval.services.notifications.matcher import (
    DEFAULT_BACKOFF_SECONDS,
    MAX_ATTEMPTS,
    _as_dict,
    effective_event_def,
    quiet_hours_end,
    user_has_permission,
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


def delivery_frame(
    delivery: NotificationDelivery,
    event: NotificationEvent,
    *,
    inbox_delivery_id: int | None = None,
) -> dict[str, Any]:
    """WebSocket 下行帧（``notification.created``）。

    AUDIT-029：被发布的 ``delivery`` 是 WEBSOCKET 投递行，帧内 ``delivery_id`` 保持
    向后兼容；额外附带同一 ``(event_id, user_id)`` 下 INBOX 行的 ``inbox_delivery_id``，
    客户端 ack / REST mark_read 据此才能正确标记站内信已读。
    """
    return {
        "type": "notification.created",
        "data": {
            "delivery_id": int(delivery.id),
            "inbox_delivery_id": (
                int(inbox_delivery_id) if inbox_delivery_id is not None else None
            ),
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


def _decrypt_node(value: Any) -> Any:
    """递归解密 ``*_encrypted``（支持 headers 等嵌套对象）。"""
    if isinstance(value, dict):
        resolved: dict[str, Any] = {}
        for key, item in value.items():
            if str(key).endswith("_encrypted"):
                base = str(key)[: -len("_encrypted")]
                if item in (None, "", "***"):
                    resolved.setdefault(base, item)
                else:
                    resolved[base] = decrypt_value(str(item))
            else:
                resolved[str(key)] = _decrypt_node(item)
        return resolved
    if isinstance(value, list):
        return [_decrypt_node(item) for item in value]
    return value


async def inbox_delivery_ids(
    db: AsyncSession, deliveries: Iterable[NotificationDelivery]
) -> dict[int, int]:
    """AUDIT-029：批量解析 WEBSOCKET 投递行对应的 INBOX 行 id（同 event_id + user_id）。"""
    keys = {
        (int(item.event_id), int(item.user_id))
        for item in deliveries
        if item.delivery_kind == "WEBSOCKET"
    }
    if not keys:
        return {}
    rows = await db.execute(
        select(
            NotificationDelivery.event_id,
            NotificationDelivery.user_id,
            NotificationDelivery.id,
        ).where(
            NotificationDelivery.delivery_kind == "INBOX",
            tuple_(
                NotificationDelivery.event_id, NotificationDelivery.user_id
            ).in_(list(keys)),
        )
    )
    resolved = {
        (int(event_id), int(user_id)): int(delivery_id)
        for event_id, user_id, delivery_id in rows.all()
    }
    return {
        int(item.id): resolved[(int(item.event_id), int(item.user_id))]
        for item in deliveries
        if item.delivery_kind == "WEBSOCKET"
        and (int(item.event_id), int(item.user_id)) in resolved
    }


async def resolve_inbox_delivery(
    db: AsyncSession,
    user_id: int,
    delivery_id: int,
    *,
    project_id: int | None = None,
    allowed_project_ids: frozenset[int] | None = None,
) -> NotificationDelivery | None:
    """把 WS ack / REST mark_read 传入的投递 id 映射到本人的 INBOX 行。

    AUDIT-029：传入的可能是 WEBSOCKET 投递行（WS 帧里的 ``delivery_id``），
    已读语义只认 INBOX 行——按同一 ``(event_id, user_id)`` 解析后再标记，
    确保 ``unread_count`` 真实递减；传入 INBOX id 时原样返回。

    AUDIT-058 / R3-A01：PAT 传入 ``project_id``（单项目锁）或
    ``allowed_project_ids``（USER 白名单）时，投递行与 INBOX 映射行都必须属于
    允许项目的事件，防止跨项目 ack / 标记已读。
    """
    conditions = [
        NotificationDelivery.id == int(delivery_id),
        NotificationDelivery.user_id == int(user_id),
    ]

    def _apply_project_scope(stmt: Any) -> Any:
        if project_id is None and allowed_project_ids is None:
            return stmt
        # SR-07：同时传 project_id 与 allowed_project_ids 时只 JOIN 一次。
        stmt = stmt.join(
            NotificationEvent, NotificationEvent.id == NotificationDelivery.event_id
        )
        if project_id is not None:
            stmt = stmt.where(NotificationEvent.project_id == int(project_id))
        if allowed_project_ids is not None:
            if allowed_project_ids:
                stmt = stmt.where(
                    NotificationEvent.project_id.in_(sorted(allowed_project_ids))
                )
            else:
                stmt = stmt.where(false())
        return stmt

    stmt = _apply_project_scope(select(NotificationDelivery).where(*conditions))
    row = await db.scalar(stmt)
    if row is None:
        return None
    if row.delivery_kind == "INBOX":
        return row
    inbox_stmt = select(NotificationDelivery).where(
        NotificationDelivery.delivery_kind == "INBOX",
        NotificationDelivery.event_id == int(row.event_id),
        NotificationDelivery.user_id == int(user_id),
    )
    inbox_stmt = _apply_project_scope(inbox_stmt)
    return await db.scalar(inbox_stmt)


def recipient_config(config_json: dict[str, Any] | None) -> dict[str, Any]:
    """把 ``*_encrypted`` 密文解密为插件可用的明文配置；``***`` 保留原值语义。"""
    return dict(_decrypt_node(dict(config_json or {})))


def _next_retry_delay(attempts: int) -> float:
    """按已尝试次数取指数退避秒数（与外部 Outbox 共用一套节奏）。"""
    index = max(0, min(int(attempts) - 1, len(DEFAULT_BACKOFF_SECONDS) - 1))
    return float(DEFAULT_BACKOFF_SECONDS[index])


async def _claim_realtime_by_ids(
    delivery_ids: list[int], now: datetime
) -> list[int]:
    """原子抢占指定 ``WEBSOCKET`` 投递为 ``SENDING``，返回真正抢到的 id。

    P3-2：``emit_notification_event`` 直推与 cron ``sweep`` 可能同时命中同一条
    ``PENDING`` 记录。这里用 ``UPDATE ... WHERE status='PENDING' ... RETURNING``
    做条件抢占，只有抢到的发布者才会广播，从源头保证单发布者。
    """
    ids = [int(item) for item in delivery_ids]
    if not ids:
        return []
    async with open_bypass_session() as db:
        result = await db.execute(
            update(NotificationDelivery)
            .where(
                NotificationDelivery.id.in_(ids),
                NotificationDelivery.delivery_kind == "WEBSOCKET",
                or_(
                    NotificationDelivery.status == "PENDING",
                    and_(
                        NotificationDelivery.status == "FAILED",
                        NotificationDelivery.next_retry_at.is_not(None),
                        NotificationDelivery.next_retry_at <= now,
                    ),
                ),
            )
            .values(status="SENDING", next_retry_at=now)
            .returning(NotificationDelivery.id)
        )
        claimed = [int(item) for item in result.scalars().all()]
        await db.commit()
    return claimed


async def publish_realtime_deliveries(
    delivery_ids: list[int],
    *,
    deadline: datetime | None = None,
    already_claimed: bool = False,
) -> int:
    """把已展开的 ``WEBSOCKET`` 投递发布到 EventBus 并标记 SENT。

    P2-07：单条发布异常不再只记日志后把记录永久留在 ``PENDING``：
    记入 ``attempts`` 并按指数退避写入 ``next_retry_at``（超过上限转 ``DEAD``），
    由 :func:`sweep_realtime_deliveries` 周期重推；每次重推前都实时复核 RBAC
    与 ``websocket_enabled`` 开关，撤销权限 / 关闭实时推送后不再外发。

    P3-2：默认先原子抢占 ``PENDING/到期 FAILED -> SENDING`` 后再发布，只广播
    自己抢到的记录；``sweep_realtime_deliveries`` 已抢占后传 ``already_claimed=True``。
    """
    if not delivery_ids:
        return 0
    if already_claimed:
        claimed_ids = [int(item) for item in delivery_ids]
    else:
        try:
            claimed_ids = await _claim_realtime_by_ids(delivery_ids, datetime.now())
        except Exception:
            logger.exception("WebSocket 投递原子认领失败")
            return 0
    if not claimed_ids:
        return 0
    published = 0
    try:
        async with open_bypass_session() as db:
            rows = await db.execute(
                select(NotificationDelivery).where(
                    NotificationDelivery.id.in_(claimed_ids),
                    NotificationDelivery.delivery_kind == "WEBSOCKET",
                    NotificationDelivery.status == "SENDING",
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
            # AUDIT-029：帧内附带同事件 INBOX 行 id，ack / mark_read 才能映射到站内信
            inbox_ids = await inbox_delivery_ids(db, deliveries)
            for index, delivery in enumerate(deliveries):
                if deadline is not None and datetime.now() >= deadline:
                    logger.warning(
                        "WebSocket 广播达到锁安全窗口，剩余 %d 条下个周期继续",
                        len(deliveries) - index,
                    )
                    # 已抢占为 SENDING 的剩余记录回退为 FAILED，交给 sweep 重推。
                    for pending in deliveries[index:]:
                        if pending.status == "SENDING":
                            pending.status = "FAILED"
                            pending.next_retry_at = datetime.now()
                    break
                event = events.get(int(delivery.event_id))
                if event is None:
                    delivery.status = "DEAD"
                    delivery.error_message = "通知事件已不存在"
                    delivery.next_retry_at = None
                    continue
                # P1-04：WS 广播前用事件所属项目 / 域实时复核 RBAC 与账号状态。
                # D5-01：按生效定义（含 approval.withdrawn 的 kind 继承覆盖）复核。
                defn = effective_event_def(event)
                if defn is None or not await user_has_permission(
                    db,
                    int(delivery.user_id),
                    defn,
                    project_id=event.project_id,
                    domain_id=event.domain_id,
                    owner_user_id=event.owner_user_id,
                ):
                    delivery.status = "DEAD"
                    delivery.error_message = "接收人已停用或权限被撤销，WebSocket 推送已阻断"
                    delivery.next_retry_at = None
                    continue
                preference = await db.get(NotificationPreference, int(delivery.user_id))
                if preference is not None and not bool(preference.websocket_enabled):
                    delivery.status = "DEAD"
                    delivery.error_message = "接收人已关闭 WebSocket 实时推送"
                    delivery.next_retry_at = None
                    continue
                delivery.attempts = int(delivery.attempts or 0) + 1
                try:
                    await event_bus.publish_notification(
                        int(delivery.user_id),
                        delivery_frame(
                            delivery,
                            event,
                            inbox_delivery_id=inbox_ids.get(int(delivery.id)),
                        ),
                    )
                except Exception as exc:
                    logger.exception(
                        "WebSocket 通知发布失败 delivery=%s attempts=%s",
                        delivery.id,
                        delivery.attempts,
                    )
                    delivery.error_message = f"WebSocket 发布失败: {type(exc).__name__}"
                    if int(delivery.attempts) < MAX_ATTEMPTS:
                        delivery.status = "FAILED"
                        delivery.next_retry_at = datetime.now() + timedelta(
                            seconds=_next_retry_delay(int(delivery.attempts))
                        )
                    else:
                        delivery.status = "DEAD"
                        delivery.next_retry_at = None
                    continue
                delivery.status = "SENT"
                delivery.sent_at = datetime.now()
                delivery.next_retry_at = None
                delivery.error_message = None
                published += 1
            await db.commit()
    except Exception:
        logger.exception("WebSocket 通知广播失败")
    return published


#: SENDING 僵尸记录补偿窗口（秒）：进程在提交 SENDING 后崩溃时自动复原为 FAILED。
SENDING_TIMEOUT_SECONDS = 120


async def recover_stale_sending(*, now: datetime | None = None) -> int:
    """把超过补偿窗口仍停留在 ``SENDING`` 的投递复原为 ``FAILED`` 参与重试。

    同时覆盖 EXTERNAL Outbox 与 WEBSOCKET 实时广播（P2-07）：任一发布进程在
    抢占后崩溃，都不应让记录永久卡在 ``SENDING``。
    """
    reference = now or datetime.now()
    threshold = reference - timedelta(seconds=SENDING_TIMEOUT_SECONDS)
    async with open_bypass_session() as db:
        result = await db.execute(
            update(NotificationDelivery)
            .where(
                NotificationDelivery.delivery_kind.in_(("EXTERNAL", "WEBSOCKET")),
                NotificationDelivery.status == "SENDING",
                or_(
                    NotificationDelivery.next_retry_at.is_(None),
                    NotificationDelivery.next_retry_at <= threshold,
                ),
            )
            .values(
                status="FAILED",
                error_message="SENDING 超时自动恢复，等待重新投递",
                next_retry_at=reference,
            )
            .returning(NotificationDelivery.id)
        )
        recovered = len(result.scalars().all())
        await db.commit()
    if recovered:
        logger.warning("复原超时 SENDING 投递 %d 条", recovered)
    return recovered


async def _claim_due_deliveries(limit: int, now: datetime) -> list[int]:
    """原子抢占到期 EXTERNAL 投递为 ``SENDING``，多 cron 实例互不重复。"""
    async with open_bypass_session() as db:
        due = (
            select(NotificationDelivery.id)
            .where(
                NotificationDelivery.delivery_kind == "EXTERNAL",
                NotificationDelivery.status.in_(("PENDING", "FAILED")),
                or_(
                    NotificationDelivery.next_retry_at.is_(None),
                    NotificationDelivery.next_retry_at <= now,
                ),
            )
            .order_by(
                NotificationDelivery.next_retry_at.asc(),
                NotificationDelivery.id.asc(),
            )
            .limit(max(1, int(limit)))
            .with_for_update(skip_locked=True)
            .scalar_subquery()
        )
        result = await db.execute(
            update(NotificationDelivery)
            .where(NotificationDelivery.id.in_(due))
            .values(status="SENDING", next_retry_at=now)
            .returning(NotificationDelivery.id)
        )
        ids = [int(item) for item in result.scalars().all()]
        if ids:
            await db.commit()
        else:
            await db.rollback()
    return ids


async def _claim_realtime_deliveries(
    limit: int, now: datetime, delivery_ids: list[int] | None = None
) -> list[int]:
    """原子抢占到期 WEBSOCKET 投递为 ``SENDING``，避免多 cron 重复广播。

    ``delivery_ids`` 用于定向重推（如补偿单条失败记录），避免全局 ``limit``
    被历史存量挤占。
    """
    async with open_bypass_session() as db:
        conditions = [
            NotificationDelivery.delivery_kind == "WEBSOCKET",
            or_(
                and_(
                    NotificationDelivery.status == "PENDING",
                    or_(
                        NotificationDelivery.next_retry_at.is_(None),
                        NotificationDelivery.next_retry_at <= now,
                    ),
                ),
                and_(
                    NotificationDelivery.status == "FAILED",
                    NotificationDelivery.next_retry_at.is_not(None),
                    NotificationDelivery.next_retry_at <= now,
                ),
            ),
        ]
        if delivery_ids:
            conditions.append(
                NotificationDelivery.id.in_([int(item) for item in delivery_ids])
            )
        due = (
            select(NotificationDelivery.id)
            .where(*conditions)
            .order_by(
                NotificationDelivery.next_retry_at.asc(),
                NotificationDelivery.id.asc(),
            )
            .limit(max(1, int(limit)))
            .with_for_update(skip_locked=True)
            .scalar_subquery()
        )
        result = await db.execute(
            update(NotificationDelivery)
            .where(NotificationDelivery.id.in_(due))
            .values(status="SENDING", next_retry_at=now)
            .returning(NotificationDelivery.id)
        )
        ids = [int(item) for item in result.scalars().all()]
        if ids:
            await db.commit()
        else:
            await db.rollback()
    return ids


async def sweep_realtime_deliveries(
    *,
    limit: int = 50,
    now: datetime | None = None,
    deadline: datetime | None = None,
    delivery_ids: list[int] | None = None,
) -> int:
    """P2-07：周期扫描到期 / 失败补偿的 WEBSOCKET 投递并重推。

    * 只处理 ``PENDING``（首次展开未发出）与带 ``next_retry_at`` 的 ``FAILED``；
      RBAC 撤销 / 关闭实时开关产生的 ``DEAD`` 不再重试；
    * 先原子抢占为 ``SENDING``，超时记录由 :func:`recover_stale_sending` 复原；
    * 每次重推前由 :func:`publish_realtime_deliveries` 复验实时 RBAC 与开关。
    """
    reference = now or datetime.now()
    await recover_stale_sending(now=reference)
    ids = await _claim_realtime_deliveries(limit, reference, delivery_ids)
    if not ids:
        return 0
    return await publish_realtime_deliveries(
        ids, deadline=deadline, already_claimed=True
    )


async def _process_external(delivery_id: int, client: httpx.AsyncClient) -> bool:
    async with open_bypass_session() as db:
        delivery = await db.get(NotificationDelivery, delivery_id)
        if delivery is None or delivery.delivery_kind != "EXTERNAL":
            return False
        # 允许 SENDING：run_outbox_once 已原子抢占；单测/直调也允许 PENDING/FAILED。
        if delivery.status not in {"PENDING", "FAILED", "SENDING"}:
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
        # P1-04/P1-05：每次发送 / 重试前都用事件所属项目 / 域复验实时 RBAC 与账号状态。
        defn = effective_event_def(event)
        if defn is None or not await user_has_permission(
            db,
            int(delivery.user_id),
            defn,
            project_id=event.project_id,
            domain_id=event.domain_id,
            owner_user_id=event.owner_user_id,
        ):
            delivery.status = "DEAD"
            delivery.error_message = "接收人已停用或权限被撤销，外部推送已阻断"
            delivery.next_retry_at = None
            await db.commit()
            return False
        # AUDIT-028：发送 / 重试前复验「外部通道推送总开关」与免打扰——这两项只在事件
        # 展开那一刻判定过，之后进入 Outbox 的 FAILED 重试不再受约束。
        # P2 修复：用户偏好与渠道配置可能各自配置免打扰，必须取两者中较晚的结束时间，
        # 否则先用前者 `or` 短路会把仍处于渠道免打扰期的消息提前发出。
        preference = await db.get(NotificationPreference, int(delivery.user_id))
        if preference is not None and not bool(preference.external_push_enabled):
            delivery.status = "DEAD"
            delivery.error_message = "接收人已关闭外部通道推送总开关，外部推送已放弃"
            delivery.next_retry_at = None
            await db.commit()
            return False
        quiet_candidates = [
            quiet_hours_end(
                _as_dict(preference.quiet_hours) or None
                if preference is not None
                else None
            ),
            quiet_hours_end(_as_dict(channel.quiet_hours) or None),
        ]
        quiet_until = max(
            (item for item in quiet_candidates if item is not None), default=None
        )
        if quiet_until is not None:
            # 免打扰期间不外发：顺延到免打扰结束后重试，且不消耗重试次数
            delivery.status = "PENDING"
            delivery.error_message = "免打扰时段，已顺延至结束后重试"
            delivery.next_retry_at = quiet_until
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


async def dispatch_pending_events(
    *, limit: int = 50, deadline: datetime | None = None
) -> int:
    """兜底：把未展开的 ``NotificationEvent`` 重新按实时矩阵展开。

    P1-08：事件行在**同一事务内**用 ``FOR UPDATE SKIP LOCKED`` 原子认领后再展开，
    即使 Redis 锁 TTL 过期、第二个 cron 副本重入，也无法读到同一批 ``PENDING``
    事件（行锁未释放时被 SKIP），从根本上消除重复展开 / 重复投递。单轮遵守
    ``deadline``，超时提交已完成部分并安全让出，未处理事件保持 ``PENDING``。
    """
    from agent_eval.services.notifications.matcher import match_event

    expanded = 0
    ws_ids: list[int] = []
    try:
        async with open_bypass_session() as db:
            rows = await db.execute(
                select(NotificationEvent)
                .where(NotificationEvent.dispatch_status == "PENDING")
                .order_by(NotificationEvent.id.asc())
                .limit(max(1, int(limit)))
                .with_for_update(skip_locked=True)
            )
            events = list(rows.scalars().all())
            for index, event in enumerate(events):
                if deadline is not None and datetime.now() >= deadline:
                    logger.warning(
                        "通知事件展开达到锁安全窗口，剩余 %d 条下个周期继续",
                        len(events) - index,
                    )
                    break
                defn = effective_event_def(event)
                if defn is None:
                    event.dispatch_status = "DISPATCHED"
                    expanded += 1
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
        await publish_realtime_deliveries(ws_ids, deadline=deadline)
    return expanded


async def _release_claimed_to_failed(delivery_ids: list[int]) -> None:
    """把中断批次的已认领记录回退为 FAILED，交给下一轮重试。"""
    ids = [int(item) for item in delivery_ids]
    if not ids:
        return
    async with open_bypass_session() as db:
        await db.execute(
            update(NotificationDelivery)
            .where(
                NotificationDelivery.id.in_(ids),
                NotificationDelivery.status == "SENDING",
            )
            .values(status="FAILED", next_retry_at=datetime.now())
        )
        await db.commit()


async def run_outbox_once(
    *,
    limit: int = 50,
    now: datetime | None = None,
    deadline: datetime | None = None,
    renew: Any = None,
) -> int:
    """Cron 单轮：扫描到期 EXTERNAL Outbox 并投递；返回成功发送数。

    * 原子抢占 ``PENDING/FAILED -> SENDING``，多实例不会重复发送（P1-08）；
    * 单批遵守 ``deadline``，保证在 Redis 锁 TTL 内收敛；
    * 启动前复原超时 ``SENDING`` 僵尸记录，避免永久卡死（P2-07）。
    * P3-1：每条外部投递前可选调用 ``renew`` 续租分布式锁；续租失败立即回退
      本批未处理记录为 ``FAILED``，避免慢 Webhook 批次在锁过期后才被下一轮
      并发重入。
    """
    reference = now or datetime.now()
    await recover_stale_sending(now=reference)
    ids = await _claim_due_deliveries(limit, reference)
    if not ids:
        return 0
    sent = 0
    async with httpx.AsyncClient(
        **safe_client_kwargs(timeout=15.0, limits=httpx.Limits(max_connections=10))
    ) as client:
        for index, delivery_id in enumerate(ids):
            if renew is not None:
                try:
                    still_owner = bool(await renew())
                except Exception:
                    logger.exception("通知分发锁续租异常，停止本批外部投递")
                    still_owner = False
                if not still_owner:
                    logger.warning(
                        "通知分发锁已易主 / 续租失败，回退本批剩余投递 delivery=%s",
                        delivery_id,
                    )
                    await _release_claimed_to_failed(ids[index:])
                    return sent
            if deadline is not None and datetime.now() >= deadline:
                logger.warning(
                    "通知 Outbox 达到锁安全窗口，剩余条目下个周期继续 delivery=%s",
                    delivery_id,
                )
                # 未处理完的已抢占记录回退为 FAILED，下一轮继续。
                await _release_claimed_to_failed(ids[index:])
                break
            try:
                if await _process_external(delivery_id, client):
                    sent += 1
            except Exception:
                logger.exception("Outbox 投递失败 delivery=%s", delivery_id)
    return sent


def notification_lock_ttl_seconds(limit: int = 50, *, event_limit: int = 100) -> float:
    """按真实最长单批耗时推导 Redis 锁 TTL（P3-1）。

    外部投递每条最坏 ``15s``（HTTP 超时），事件展开每条预留 ``2s`` 的数据库
    / 匹配预算；再加 120s 安全余量。运行期仍会逐条续租，本值只作为锁失效
    前的基础上界。
    """
    batch = max(1, int(limit))
    events = max(1, int(event_limit))
    return max(120.0, batch * 15.0 + events * 2.0 + 120.0)


__all__ = [
    "SENDING_TIMEOUT_SECONDS",
    "delivery_frame",
    "dispatch_pending_events",
    "inbox_delivery_ids",
    "notification_lock_ttl_seconds",
    "publish_realtime_deliveries",
    "recipient_config",
    "recover_stale_sending",
    "resolve_inbox_delivery",
    "run_outbox_once",
    "snapshot_from_event",
    "sweep_realtime_deliveries",
]
