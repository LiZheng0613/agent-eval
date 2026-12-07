"""ARCH-007 统一通知事件发射器（非阻塞业务埋点）。

业务模块只调用 :func:`emit_notification_event`；所有异常均被捕获并记录，
绝不阻断主事务终态。事件快照只允许写入脱敏摘要与结构化 ``agent_hint``。
"""

from __future__ import annotations

import uuid
from collections.abc import Iterable
from dataclasses import replace
from datetime import datetime
from typing import Any

from sqlalchemy import select

from agent_eval.core.context import CurrentUser
from agent_eval.core.logging import get_logger
from agent_eval.core.secret_masker import mask_nested
from agent_eval.db.session import open_bypass_session
from agent_eval.models.notification import NotificationEvent
from agent_eval.models.workspace import Project
from agent_eval.services.notifications.agent_hint import build_agent_hint
from agent_eval.services.notifications.catalog import get_event_def
from agent_eval.services.notifications.matcher import match_event

logger = get_logger(__name__)


async def emit_notification_event(
    event_type: str,
    *,
    project_id: int | None = None,
    domain_id: int | None = None,
    project_code: str | None = None,
    stage: str | None = None,
    actor: CurrentUser | None = None,
    actor_user_id: int | None = None,
    actor_username: str | None = None,
    owner_user_id: int | None = None,
    resource_type: str | None = None,
    resource_id: str | int | None = None,
    title: str | None = None,
    message: str | None = None,
    level: str | None = None,
    payload: dict[str, Any] | None = None,
    suggested_tools: Iterable[str] | None = None,
    suggested_prompt: str | None = None,
    event_uid: str | None = None,
    delivery_scope: str | None = None,
    delivery_permission: str | None = None,
) -> int | None:
    """写入统一事件并展开投递矩阵；返回事件 id（失败返回 None，永不抛出）。"""
    try:
        defn = get_event_def(event_type)
        if defn is None:
            logger.warning("未注册的通知事件类型，已忽略: %s", event_type)
            return None
        if delivery_scope is not None or delivery_permission is not None:
            # 允许调用方按具体审批 kind 继承对应提交通知的投递作用域 / 权限。
            defn = replace(
                defn,
                scope=delivery_scope or defn.scope,
                required_permission=(
                    defn.required_permission
                    if delivery_permission is None
                    else delivery_permission
                ),
            )
        resolved_actor_id = actor.id if actor is not None else actor_user_id
        resolved_actor_name = actor.username if actor is not None else actor_username
        resolved_level = (level or defn.default_level or "info").lower()
        resolved_tools = (
            list(suggested_tools)
            if suggested_tools is not None
            else list(defn.suggested_tools)
        )
        resolved_prompt = (
            suggested_prompt
            if suggested_prompt is not None
            else defn.suggested_prompt
        )
        metrics = mask_nested(dict(payload or {})) if payload else {}
        uid = event_uid or f"evt_{uuid.uuid4().hex}"

        async with open_bypass_session() as db:
            if event_uid:
                # AUDIT-027：调用方传入确定性 event_uid 时按唯一键幂等——已存在即视为
                # 已发射，绝不重复展开投递矩阵 / WS 推送 / 外部 Outbox。
                existing_id = await db.scalar(
                    select(NotificationEvent.id).where(NotificationEvent.event_uid == uid)
                )
                if existing_id is not None:
                    return int(existing_id)
            if project_id is not None and (project_code is None or stage is None):
                project = await db.get(Project, project_id)
                if project is not None:
                    project_code = project_code or project.code
                    stage = stage or project.stage
                    domain_id = domain_id or project.domain_id

            hint = build_agent_hint(
                event_uid=uid,
                event_type=event_type,
                project_id=project_id,
                project_code=project_code,
                domain_id=domain_id,
                stage=stage,
                resource_type=resource_type,
                resource_id=resource_id,
                metrics=metrics,
                suggested_tools=resolved_tools,
                suggested_prompt=resolved_prompt,
            )
            event = NotificationEvent(
                event_uid=uid,
                event_type=event_type,
                category=defn.category,
                level=resolved_level,
                domain_id=domain_id,
                project_id=project_id,
                project_code=project_code,
                stage=stage,
                actor_user_id=resolved_actor_id,
                actor_username=resolved_actor_name,
                owner_user_id=owner_user_id,
                resource_type=resource_type,
                resource_id=None if resource_id is None else str(resource_id),
                title=(title or defn.display_name)[:255],
                message=message or defn.description,
                payload_json=metrics or None,
                agent_hint_json=hint,
                dispatch_status="PENDING",
                created_at=datetime.now(),
            )
            db.add(event)
            await db.flush()
            deliveries = await match_event(db, event, defn)
            ws_ids = [
                int(item.id)
                for item in deliveries
                if item.delivery_kind == "WEBSOCKET"
            ]
            await db.commit()
            event_id = int(event.id)

        if ws_ids:
            from agent_eval.services.notifications.dispatcher import (
                publish_realtime_deliveries,
            )

            await publish_realtime_deliveries(ws_ids)
        return event_id
    except Exception:
        logger.exception("通知事件发射失败（已忽略，不阻断业务）: %s", event_type)
        return None


def emit_notification_event_task(**kwargs: Any) -> Any:
    """便捷别名：供后台任务 / 同步上下文用 ``asyncio.create_task`` 调度。"""
    import asyncio

    return asyncio.create_task(emit_notification_event(**kwargs))


__all__ = ["emit_notification_event", "emit_notification_event_task"]
