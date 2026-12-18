"""ARCH-007 个人通知 REST API：收件箱、偏好、通道、订阅矩阵与投递记录。

本路由不依赖项目上下文（个人主权能力）；所有服务层强制 ``user_id == current_user.id``，
4 张用户私有表的 PostgreSQL FORCE RLS 提供第二道隔离防线。
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any
from urllib.parse import parse_qsl

import httpx
from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy import delete, func, select, text, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from agent_eval.core.context import CurrentUser
from agent_eval.core.crypto import DecryptionError, decrypt_value, encrypt_value
from agent_eval.core.event_bus import event_bus
from agent_eval.core.logging import get_logger
from agent_eval.core.net_guard import assert_url_allowed, safe_client_kwargs
from agent_eval.core.permissions import PermissionCode
from agent_eval.core.secret_masker import (
    has_url_credentials,
    is_sensitive_credential_key,
    is_sensitive_key,
    mask_url_credentials,
)
from agent_eval.core.security import get_current_user
from agent_eval.db.session import get_db
from agent_eval.models.notification import (
    NotificationChannel,
    NotificationDelivery,
    NotificationEvent,
    NotificationPreference,
    NotificationSubscription,
)
from agent_eval.models.workspace import AgentDomain, Project
from agent_eval.schemas.notification import (
    NotificationCatalogGroup,
    NotificationCatalogOut,
    NotificationChannelCreate,
    NotificationChannelOut,
    NotificationChannelTypeOut,
    NotificationChannelUpdate,
    NotificationConditionOut,
    NotificationDeliveryLogOut,
    NotificationDeliveryOut,
    NotificationEventCatalogItem,
    NotificationInboxOut,
    NotificationMatrixUpdate,
    NotificationPreferenceOut,
    NotificationPreferenceUpdate,
    NotificationSubscriptionOut,
    NotificationTestResultOut,
)
from agent_eval.services.notifications.agent_hint import build_agent_hint
from agent_eval.services.notifications.catalog import (
    all_event_defs,
    catalog_grouped,
    get_event_def,
)
from agent_eval.services.notifications.channels.base import (
    ChannelSendContext,
    NotificationEventSnapshot,
)
from agent_eval.services.notifications.channels.registry import (
    channel_catalog,
    get_notification_channel,
)
from agent_eval.services.notifications.conditions import condition_catalog
from agent_eval.services.notifications.dispatcher import (
    recipient_config,
    resolve_inbox_delivery,
)
from agent_eval.services.notifications.pat_scope import (
    notification_pat_condition,
    notification_pat_filter,
    pat_notification_project_ids,
)

router = APIRouter(prefix="/notifications", tags=["通知"])

logger = get_logger(__name__)

_MAX_LIMIT = 50


def _has_permission(user: CurrentUser, code: str) -> bool:
    if code in user.permissions or code in user.platform_permissions:
        return True
    scopes = user.token_scopes or frozenset()
    if code in scopes:
        return True
    return any(scope.endswith(":*") and code.startswith(scope[:-1]) for scope in scopes)


async def require_notification_read(
    user: CurrentUser = Depends(get_current_user),
) -> CurrentUser:
    # 全员个人主权能力：登录用户默认可查看本人收件箱；PAT 仍需显式 notification:read scope。
    if user.is_pat and not _has_permission(user, PermissionCode.NOTIFICATION_READ.value):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "令牌缺少 notification:read scope")
    return user


async def require_notification_subscribe(
    user: CurrentUser = Depends(get_current_user),
) -> CurrentUser:
    if not _has_permission(user, PermissionCode.NOTIFICATION_SUBSCRIBE_SELF.value):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "没有管理本人通知订阅的权限")
    return user


# --------------------------------------------------------------------------- #
# 配置加解密 / 掩码
# --------------------------------------------------------------------------- #
_URL_SECRET_QUERY_KEYS = frozenset(
    {
        "access_token",
        "token",
        "auth_token",
        "api_key",
        "apikey",
        "key",
        "secret",
        "client_secret",
        "password",
        "signature",
        "sig",
    }
)


def _param_is_sensitive(key: str) -> bool:
    normalized = (key or "").strip().lower()
    return normalized in _URL_SECRET_QUERY_KEYS or is_sensitive_key(normalized)


def _has_sensitive_param_text(text: str) -> bool:
    """兼容 ``&`` 与 ``;`` 分隔的参数串，命中即视为敏感。"""
    for chunk in (text or "").replace(";", "&").split("&"):
        if not chunk:
            continue
        for key, _value in parse_qsl(chunk, keep_blank_values=True):
            if _param_is_sensitive(key):
                return True
    return False


def _url_has_sensitive_query(url: str) -> bool:
    """URL 任意位置携带凭据即不得明文落库（N-07 / A1-01）。

    统一复对齐 ``secret_masker.has_url_credentials``：覆盖 path matrix（``;`` / 编码
    分隔符）、query / fragment 的编码分隔符与编码键名、路径 ``=`` / ``%3D`` 赋值以及
    userinfo 密码等全部形态。保留原函数名兼容既有测试与调用。
    """
    return has_url_credentials(str(url or ""))


# A1-01：更准确命名 + 兼容别名
_url_has_sensitive_credentials = _url_has_sensitive_query


def _mask_param_text(text: str) -> str:
    """按原分隔符（``&`` / ``;``）把敏感参数值替换为 ``***``（N-07）。"""
    if not text:
        return text

    def _mask_token(token: str) -> str:
        if "=" not in token:
            return token
        key, _, value = token.partition("=")
        return f"{key}={'***' if _param_is_sensitive(key) else value}"

    pieces: list[str] = []
    token = ""
    for char in text:
        if char in ";&":
            pieces.append(_mask_token(token))
            pieces.append(char)
            token = ""
        else:
            token += char
    pieces.append(_mask_token(token))
    return "".join(pieces)


def _mask_url_value(url: str) -> str:
    """按统一 URL 凭据脱敏器掩码所有凭据形态，回显保持字面量 ``***``。"""
    masked = mask_url_credentials(str(url or ""))
    # 通知通道回显 / PATCH 掩码等值比较契约沿用字面量 ``***``（而非 %2A%2A%2A）。
    return masked.replace("%2A%2A%2A", "***")


def _secret_keys(config_schema: dict[str, Any] | None) -> set[str]:
    """顶层敏感键（``x-secret`` 或键名命中敏感词）。嵌套 headers 由递归逻辑识别。"""
    keys: set[str] = set()
    properties = dict((config_schema or {}).get("properties") or {})
    for key, schema in properties.items():
        if bool((schema or {}).get("x-secret")) or is_sensitive_credential_key(key):
            keys.add(str(key))
    return keys


def _encrypt_node(value: Any) -> Any:
    """递归加密嵌套对象中的敏感键为 ``*_encrypted``（如 headers.Authorization）。

    N-08：标量值统一转字符串后加密，不再静默丢弃非字符串的敏感 Header；
    容器型敏感值无法安全降维，保留原结构交给 ``validate_config`` 拒绝。
    A1-05：嵌套结构化配置使用 ``is_sensitive_object_key``，保留业务字段 ``key`` / ``sig``。
    """
    if isinstance(value, dict):
        stored: dict[str, Any] = {}
        for key, item in value.items():
            key_text = str(key)
            if key_text.endswith("_encrypted"):
                stored[key_text] = item
                continue
            if is_sensitive_credential_key(key_text):
                if isinstance(item, str) and item and item != "***":
                    stored[f"{key_text}_encrypted"] = encrypt_value(item)
                elif isinstance(item, (int, float, bool)):
                    stored[f"{key_text}_encrypted"] = encrypt_value(str(item))
                elif isinstance(item, (dict, list)):
                    stored[key_text] = _encrypt_node(item)
                continue
            stored[key_text] = _encrypt_node(item)
        return stored
    if isinstance(value, list):
        return [_encrypt_node(item) for item in value]
    return value


def _mask_node(value: Any) -> Any:
    if isinstance(value, dict):
        masked: dict[str, Any] = {}
        for key, item in value.items():
            key_text = str(key)
            if key_text.endswith("_encrypted"):
                masked[key_text[: -len("_encrypted")]] = "***"
            elif is_sensitive_credential_key(key_text):
                masked[key_text] = "***"
            else:
                masked[key_text] = _mask_node(item)
        return masked
    if isinstance(value, list):
        return [_mask_node(item) for item in value]
    return value


def _mask_config(config_json: dict[str, Any] | None, secret_keys: set[str]) -> dict[str, Any]:
    """把通道配置回显为掩码形态，不因单条密文损坏阻断整个列表（N-03）。

    仅按需解密 ``url_encrypted``（用于展示可用主机 / 路径）；其他 ``*_encrypted``
    一律直接 ``***``，既不暴露密文也不依赖密钥环可用性。``url_encrypted`` 解密
    失败时降级为 ``***`` 并记录告警，避免历史密钥轮换导致通道列表 500。
    """
    stored = dict(config_json or {})
    masked: dict[str, Any] = {}
    for key, value in stored.items():
        if key.endswith("_encrypted"):
            base = key[: -len("_encrypted")]
            if base == "url":
                try:
                    plain_url = decrypt_value(str(value)) or ""
                except DecryptionError:
                    logger.warning("通道 url_encrypted 解密失败，降级为掩码回显")
                    masked["url"] = "***"
                else:
                    masked["url"] = _mask_url_value(plain_url)
            else:
                masked[base] = "***"
            continue
        if key == "url":
            masked["url"] = _mask_url_value(str(value or ""))
            continue
        if key in secret_keys:
            masked[key] = "***"
            continue
        if isinstance(value, (dict, list)):
            masked[key] = _mask_node(value)
            continue
        masked[key] = value
    return masked


def _encrypt_config(config: dict[str, Any], secret_keys: set[str]) -> dict[str, Any]:
    stored: dict[str, Any] = {}
    for key, value in config.items():
        if key.endswith("_encrypted"):
            stored[key] = value
            continue
        if key == "url" and isinstance(value, str) and _url_has_sensitive_query(value):
            # URL 任意位置含敏感凭据不得明文落库：整条 URL Fernet 加密，发送时还原。
            stored["url_encrypted"] = encrypt_value(value)
            continue
        if key in secret_keys:
            if isinstance(value, str) and value and value != "***":
                stored[f"{key}_encrypted"] = encrypt_value(value)
            continue
        if isinstance(value, (dict, list)):
            stored[key] = _encrypt_node(value)
            continue
        stored[key] = value
    return stored


def _deep_merge(base: dict[str, Any], incoming: dict[str, Any]) -> dict[str, Any]:
    merged = dict(base)
    for key, value in incoming.items():
        if value == "***":
            continue
        if key == "url" and isinstance(value, str) and (
            "***" in value or "%2A%2A%2A" in value.upper()
        ):
            continue
        if isinstance(value, dict) and isinstance(merged.get(key), dict):
            merged[key] = _deep_merge(dict(merged[key]), value)
        else:
            merged[key] = value
    return merged


def _merge_plain_config(
    existing: dict[str, Any] | None, incoming: dict[str, Any]
) -> dict[str, Any]:
    return _deep_merge(dict(recipient_config(existing)), incoming)


_MASKED_URL_PARTIAL_EDIT_MESSAGE = (
    "含脱敏占位符的 URL 不支持局部修改，请重新输入完整 URL 或保持原值不变"
)


def _merge_dict_replacing(existing: Any, incoming: dict[str, Any]) -> dict[str, Any]:
    """R1-D10：字典配置按提交集合重建——缺失 key 真实删除，``***`` 保留原值。"""
    base = existing if isinstance(existing, dict) else {}
    merged: dict[str, Any] = {}
    for key, value in incoming.items():
        key_text = str(key)
        if value == "***":
            if key_text in base:
                merged[key_text] = base[key_text]
            continue
        if isinstance(value, dict):
            current = base.get(key_text)
            merged[key_text] = _merge_dict_replacing(current, value)
        else:
            merged[key_text] = value
    return merged


def _merge_channel_config(
    existing: dict[str, Any] | None,
    incoming: dict[str, Any],
    secret_keys: set[str] | None = None,
) -> dict[str, Any]:
    """R1-D10：PATCH 通知通道配置的透明合并契约。

    - URL 与当前脱敏回显完全一致：保留原存储 URL；
    - URL 含 ``***`` 但不同于当前脱敏回显：拒绝并明确报错（绝不静默 200）；
    - 字典配置（如 ``headers``）：提交中缺失的 key 真实删除，值为 ``***`` 的 key
      保留原值，新增 / 修改的非 ``***`` 值正常覆盖。
    """
    plain_existing = dict(recipient_config(existing))
    masked_url = _mask_config(existing, secret_keys or set()).get("url")
    merged = dict(plain_existing)
    for key, value in incoming.items():
        key_text = str(key)
        if key_text == "url" and isinstance(value, str):
            if isinstance(masked_url, str) and value == masked_url:
                # 与当前脱敏回显完全一致：保留原存储 URL。
                continue
            if "***" in value or "%2A%2A%2A" in value.upper():
                raise ValueError(_MASKED_URL_PARTIAL_EDIT_MESSAGE)
            merged["url"] = value
            continue
        if value == "***":
            continue
        if isinstance(value, dict):
            merged[key_text] = _merge_dict_replacing(merged.get(key_text), value)
        else:
            merged[key_text] = value
    return merged


def _preserve_masked_ciphertexts(
    old: Any, new: Any, incoming: Any
) -> None:
    """把入参中仍为 ``***`` 的节点回填为既有密文，避免无意义重加密。"""
    if not isinstance(incoming, dict) or not isinstance(new, dict):
        return
    old_dict = old if isinstance(old, dict) else {}
    for key, value in incoming.items():
        key_text = str(key)
        if value == "***":
            encrypted_key = f"{key_text}_encrypted"
            if encrypted_key in old_dict:
                # 既有密文行：沿用旧密文，避免无意义重加密。
                new[encrypted_key] = old_dict[encrypted_key]
                new.pop(key_text, None)
            elif encrypted_key in new:
                # SR-06：旧明文行 + new 已含刚加密出的密文，严禁回填旧明文覆盖密文。
                new.pop(key_text, None)
            elif key_text in old_dict:
                new[key_text] = old_dict[key_text]
        elif isinstance(value, dict) and key_text in old_dict and key_text in new:
            _preserve_masked_ciphertexts(
                old_dict.get(key_text), new.get(key_text), value
            )


# --------------------------------------------------------------------------- #
# 收件箱
# --------------------------------------------------------------------------- #
def _delivery_out(
    delivery: NotificationDelivery, event: NotificationEvent
) -> NotificationDeliveryOut:
    return NotificationDeliveryOut(
        id=delivery.id,
        event_id=delivery.event_id,
        delivery_kind=delivery.delivery_kind,  # type: ignore[arg-type]
        status=delivery.status,
        channel_id=delivery.channel_id,
        title=event.title,
        message=event.message,
        level=event.level,  # type: ignore[arg-type]
        category=event.category,
        event_type=event.event_type,
        project_id=event.project_id,
        project_code=event.project_code,
        domain_id=event.domain_id,
        resource_type=event.resource_type,
        resource_id=event.resource_id,
        actor_username=event.actor_username,
        agent_hint=dict(event.agent_hint_json or {}),
        payload=dict(event.payload_json or {}),
        read_at=delivery.read_at,
        sent_at=delivery.sent_at,
        http_status=delivery.http_status,
        error_message=delivery.error_message,
        attempts=int(delivery.attempts or 0),
        created_at=event.created_at,
    )


def _pat_scope_type(user: CurrentUser) -> str:
    """规范化 PAT 作用域类型（与 notifications.pat_scope 严格口径一致）。"""
    scope_type = str(getattr(user, "token_scope_type", "") or "").strip().upper()
    if scope_type:
        return scope_type
    if getattr(user, "is_global_admin_token", False):
        return "GLOBAL"
    if getattr(user, "allowed_project_ids", None) is not None:
        return "USER"
    if user.project_id is not None:
        return "PROJECT"
    return ""


def _pat_locked_project_id(user: CurrentUser) -> int | None:
    """AUDIT-058：锁定单项目的 PROJECT PAT 的项目 id；USER/GLOBAL 返回 ``None``。"""
    if user.is_pat and _pat_scope_type(user) == "PROJECT" and user.project_id is not None:
        return int(user.project_id)
    return None


def _pat_project_filter(user: CurrentUser) -> list[Any]:
    """R3-A01：统一 PAT 通知项目范围谓词（PROJECT 锁单项目 / USER 白名单 fail-closed）。"""
    return notification_pat_filter(user)


async def _unread_count(
    db: AsyncSession,
    user_id: int,
    *,
    project_id: int | None = None,
    category: str | None = None,
    pat_project_id: int | None = None,
    pat_project_ids: frozenset[int] | None = None,
) -> int:
    conditions = [
        NotificationDelivery.user_id == user_id,
        NotificationDelivery.delivery_kind == "INBOX",
        NotificationDelivery.status != "DEAD",
        NotificationDelivery.read_at.is_(None),
    ]
    # R2-A43 / R3-A01：与收件箱列表共用 project/category 过滤；PAT 项目范围与显式
    # project_id 同时追加即自然取交集（跨项目查询返回 0，空集合 fail-closed）。
    if pat_project_ids is not None:
        conditions.append(notification_pat_condition(pat_project_ids))
    elif pat_project_id is not None:
        conditions.append(NotificationEvent.project_id == int(pat_project_id))
    if project_id is not None:
        conditions.append(NotificationEvent.project_id == int(project_id))
    if category:
        conditions.append(NotificationEvent.category == str(category).upper())
    return int(
        await db.scalar(
            select(func.count(NotificationDelivery.id))
            .join(NotificationEvent, NotificationEvent.id == NotificationDelivery.event_id)
            .where(*conditions)
        )
        or 0
    )


@router.get("", response_model=NotificationInboxOut, summary="本人通知收件箱")
async def list_notifications_api(
    project_id: int | None = Query(default=None),
    category: str | None = Query(default=None),
    unread_only: bool = Query(default=False),
    since_id: int | None = Query(default=None, ge=0),
    page: int = Query(default=1, ge=1),
    page_size: int | None = Query(default=None, ge=1, le=_MAX_LIMIT),
    limit: int | None = Query(default=None, ge=1, le=_MAX_LIMIT),
    db: AsyncSession = Depends(get_db),
    user: CurrentUser = Depends(require_notification_read),
) -> NotificationInboxOut:
    # 收件箱列表走页码分页；since_id 仍保留为增量补推语义（升序、仅未读）。
    size = page_size or limit or 20
    increment = since_id is not None
    conditions = [
        NotificationDelivery.user_id == user.id,
        NotificationDelivery.delivery_kind == "INBOX",
        NotificationDelivery.status != "DEAD",
        *_pat_project_filter(user),
    ]
    if project_id is not None:
        conditions.append(NotificationEvent.project_id == project_id)
    if category:
        conditions.append(NotificationEvent.category == str(category).upper())
    if unread_only or increment:
        conditions.append(NotificationDelivery.read_at.is_(None))
    if increment:
        assert since_id is not None
        conditions.append(NotificationDelivery.id > since_id)

    total = int(
        await db.scalar(
            select(func.count(NotificationDelivery.id))
            .join(NotificationEvent, NotificationEvent.id == NotificationDelivery.event_id)
            .where(*conditions)
        )
        or 0
    )
    order = NotificationDelivery.id.asc() if increment else NotificationDelivery.id.desc()
    rows = (
        await db.execute(
            select(NotificationDelivery, NotificationEvent)
            .join(NotificationEvent, NotificationEvent.id == NotificationDelivery.event_id)
            .where(*conditions)
            .order_by(order)
            .offset(0 if increment else (page - 1) * size)
            .limit(size)
        )
    ).all()
    items = [_delivery_out(delivery, event) for delivery, event in rows]
    return NotificationInboxOut(
        items=items,
        unread_count=await _unread_count(
            db,
            user.id,
            project_id=project_id,
            category=category,
            pat_project_ids=pat_notification_project_ids(user),
        ),
        since_id=since_id,
        total=total,
        page=1 if increment else page,
        page_size=size,
    )


@router.post("/{delivery_id}/read", summary="标记单条已读")
async def mark_read(
    delivery_id: int,
    db: AsyncSession = Depends(get_db),
    user: CurrentUser = Depends(require_notification_read),
) -> dict[str, Any]:
    # AUDIT-029：传入的可能是 WS 帧里的 WEBSOCKET 投递行 id，按同事件映射到 INBOX 行再标记。
    # AUDIT-058 / R3-A01：PROJECT PAT 锁单项目、USER PAT 受白名单约束，越界 id 一律 404。
    scope_ids = pat_notification_project_ids(user)
    row = await resolve_inbox_delivery(
        db,
        user.id,
        delivery_id,
        allowed_project_ids=scope_ids,
    )
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "通知不存在")
    if row.read_at is None:
        row.read_at = datetime.now()
        await db.commit()
    count = await _unread_count(
        db,
        user.id,
        pat_project_ids=scope_ids,
    )
    event_project_id = await db.scalar(
        select(NotificationEvent.project_id).where(
            NotificationEvent.id == row.event_id
        )
    )
    read_data: dict[str, Any] = {
        "delivery_id": row.id,
        "inbox_delivery_id": row.id,
        "unread_count": count,
    }
    if event_project_id is not None:
        read_data["project_id"] = int(event_project_id)
    await event_bus.publish_notification(
        user.id,
        {"type": "notification.read", "data": read_data},
    )
    return {"ok": True, "delivery_id": row.id, "unread_count": count}


@router.post("/read-all", summary="全部标记已读")
async def mark_all_read(
    db: AsyncSession = Depends(get_db),
    user: CurrentUser = Depends(require_notification_read),
) -> dict[str, Any]:
    conditions = [
        NotificationDelivery.user_id == user.id,
        NotificationDelivery.delivery_kind == "INBOX",
        NotificationDelivery.read_at.is_(None),
    ]
    # AUDIT-058 / R3-A01：PAT 的 read-all 只影响令牌允许范围内的项目事件，不得清空其他项目的未读。
    scope_ids = pat_notification_project_ids(user)
    if scope_ids is not None:
        conditions.append(
            NotificationDelivery.event_id.in_(
                select(NotificationEvent.id).where(
                    notification_pat_condition(scope_ids)
                )
            )
        )
    await db.execute(
        update(NotificationDelivery).where(*conditions).values(read_at=datetime.now())
    )
    await db.commit()
    read_all_data: dict[str, Any] = {"unread_count": 0}
    if scope_ids is not None:
        read_all_data["project_ids"] = sorted(scope_ids)
    await event_bus.publish_notification(
        user.id,
        {"type": "notification.read_all", "data": read_all_data},
    )
    return {"ok": True, "unread_count": 0}


# --------------------------------------------------------------------------- #
# 目录 / 偏好
# --------------------------------------------------------------------------- #
@router.get("/catalog", response_model=NotificationCatalogOut, summary="通知目录与动态表单 Schema")
async def notification_catalog(
    user: CurrentUser = Depends(require_notification_read),
) -> NotificationCatalogOut:
    groups = [
        NotificationCatalogGroup(
            category=group["category"],
            label=group["label"],
            events=[NotificationEventCatalogItem(**item) for item in group["events"]],
        )
        for group in catalog_grouped()
    ]
    return NotificationCatalogOut(
        groups=groups,
        channels=[NotificationChannelTypeOut(**item) for item in channel_catalog()],
        conditions=[NotificationConditionOut(**item) for item in condition_catalog()],
        defaults=NotificationPreferenceOut(),
    )


@router.get("/preferences", response_model=NotificationPreferenceOut, summary="本人通知总开关")
async def get_preferences(
    db: AsyncSession = Depends(get_db),
    user: CurrentUser = Depends(require_notification_read),
) -> NotificationPreferenceOut:
    row = await db.get(NotificationPreference, user.id)
    if row is None:
        return NotificationPreferenceOut()
    return NotificationPreferenceOut(
        inbox_enabled=bool(row.inbox_enabled),
        websocket_enabled=bool(row.websocket_enabled),
        external_push_enabled=bool(row.external_push_enabled),
        quiet_hours=dict(row.quiet_hours or {}) or None,
    )


@router.put("/preferences", response_model=NotificationPreferenceOut, summary="更新本人通知总开关")
async def update_preferences(
    payload: NotificationPreferenceUpdate,
    db: AsyncSession = Depends(get_db),
    user: CurrentUser = Depends(require_notification_subscribe),
) -> NotificationPreferenceOut:
    row = await db.get(NotificationPreference, user.id)
    if row is None:
        row = NotificationPreference(user_id=user.id)
        db.add(row)
    data = payload.model_dump(exclude_unset=True)
    for field in ("inbox_enabled", "websocket_enabled", "external_push_enabled"):
        if field in data and data[field] is not None:
            setattr(row, field, bool(data[field]))
    if "quiet_hours" in data:
        row.quiet_hours = data["quiet_hours"]
    if "external_push_enabled" in data and data["external_push_enabled"] is False:
        # AUDIT-028：关闭总开关时同事务放弃该用户所有待发 / 待重试的外部投递，
        # 否则已进入 Outbox 的 FAILED 行仍会按退避节奏继续外发。
        await db.execute(
            update(NotificationDelivery)
            .where(
                NotificationDelivery.user_id == user.id,
                NotificationDelivery.delivery_kind == "EXTERNAL",
                NotificationDelivery.status.in_(("PENDING", "FAILED")),
            )
            .values(
                status="DEAD",
                next_retry_at=None,
                error_message="接收人已关闭外部通道推送总开关，外部推送已放弃",
            )
        )
    await db.commit()
    await db.refresh(row)
    return NotificationPreferenceOut(
        inbox_enabled=bool(row.inbox_enabled),
        websocket_enabled=bool(row.websocket_enabled),
        external_push_enabled=bool(row.external_push_enabled),
        quiet_hours=dict(row.quiet_hours or {}) or None,
    )


# --------------------------------------------------------------------------- #
# 外部通道
# --------------------------------------------------------------------------- #
def _channel_out(channel: NotificationChannel) -> NotificationChannelOut:
    plugin = get_notification_channel(channel.channel_type)
    secret_keys = _secret_keys(plugin.config_schema if plugin is not None else None)
    return NotificationChannelOut(
        id=channel.id,
        name=channel.name,
        channel_type=channel.channel_type,
        is_active=bool(channel.is_active),
        config=_mask_config(channel.config_json, secret_keys),
        quiet_hours=dict(channel.quiet_hours or {}) or None,
        last_test_at=channel.last_test_at,
        last_test_status=channel.last_test_status,
        last_error=channel.last_error,
        created_at=channel.created_at,
        updated_at=channel.updated_at,
    )


@router.get("/channels", response_model=list[NotificationChannelOut], summary="本人外部接收通道")
async def list_channels(
    db: AsyncSession = Depends(get_db),
    user: CurrentUser = Depends(require_notification_read),
) -> list[NotificationChannelOut]:
    rows = (
        await db.execute(
            select(NotificationChannel)
            .where(NotificationChannel.user_id == user.id)
            .order_by(NotificationChannel.id.asc())
        )
    ).scalars().all()
    return [_channel_out(item) for item in rows]


async def _validate_channel_config(plugin: Any, plain: dict[str, Any]) -> dict[str, Any]:
    """保存 / 更新 / 测试前双阶段校验：语法 + 真实 DNS SSRF（P2-12）。"""
    config = plugin.validate_config(plain)
    url = config.get("url")
    if isinstance(url, str) and url:
        await assert_url_allowed(url, field="Webhook url")
    return config


@router.post(
    "/channels",
    response_model=NotificationChannelOut,
    status_code=status.HTTP_201_CREATED,
    summary="新建外部接收通道",
)
async def create_channel(
    payload: NotificationChannelCreate,
    db: AsyncSession = Depends(get_db),
    user: CurrentUser = Depends(require_notification_subscribe),
) -> NotificationChannelOut:
    plugin = get_notification_channel(payload.channel_type)
    if plugin is None:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "未注册的通道类型")
    plain = _merge_plain_config(None, payload.config)
    try:
        await _validate_channel_config(plugin, plain)
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, str(exc)) from exc
    secret_keys = _secret_keys(plugin.config_schema)
    channel = NotificationChannel(
        user_id=user.id,
        name=payload.name,
        channel_type=payload.channel_type,
        is_active=bool(payload.is_active),
        config_json=_encrypt_config(plain, secret_keys),
        quiet_hours=payload.quiet_hours,
    )
    db.add(channel)
    await db.commit()
    await db.refresh(channel)
    return _channel_out(channel)


async def _owned_channel(
    db: AsyncSession, user_id: int, channel_id: int
) -> NotificationChannel:
    channel = await db.get(NotificationChannel, channel_id)
    if channel is None or int(channel.user_id) != int(user_id):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "通道不存在")
    return channel


@router.patch(
    "/channels/{channel_id}", response_model=NotificationChannelOut, summary="更新外部接收通道"
)
async def update_channel(
    channel_id: int,
    payload: NotificationChannelUpdate,
    db: AsyncSession = Depends(get_db),
    user: CurrentUser = Depends(require_notification_subscribe),
) -> NotificationChannelOut:
    channel = await _owned_channel(db, user.id, channel_id)
    plugin = get_notification_channel(channel.channel_type)
    if plugin is None:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "通道插件已不可用")
    data = payload.model_dump(exclude_unset=True)
    requested_type = data.get("channel_type")
    if requested_type is not None and str(requested_type) != str(channel.channel_type):
        # P2-06：通道类型变更会复用旧类型配置，显式拒绝而不是静默忽略。
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            "通道创建后不支持变更类型",
        )
    if data.get("name") is not None:
        channel.name = str(data["name"])
    if data.get("is_active") is not None:
        channel.is_active = bool(data["is_active"])
    if data.get("quiet_hours") is not None:
        channel.quiet_hours = data["quiet_hours"]
    if data.get("config") is not None:
        secret_keys = _secret_keys(plugin.config_schema)
        try:
            plain = _merge_channel_config(
                channel.config_json, data["config"], secret_keys=secret_keys
            )
        except ValueError as exc:
            raise HTTPException(
                status.HTTP_422_UNPROCESSABLE_ENTITY, str(exc)
            ) from exc
        try:
            await _validate_channel_config(plugin, plain)
        except HTTPException:
            raise
        except Exception as exc:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, str(exc)) from exc
        old_config = dict(channel.config_json or {})
        incoming_config = dict(data["config"])
        encrypted = _encrypt_config(plain, secret_keys)
        _preserve_masked_ciphertexts(old_config, encrypted, incoming_config)
        if "url" in incoming_config and isinstance(incoming_config["url"], str):
            old_stored_url = (
                old_config.get("url_encrypted")
                if "url_encrypted" in old_config
                else old_config.get("url")
            )
            if old_stored_url is not None:
                current_masked_url = _mask_config(old_config, secret_keys).get("url")
                if incoming_config["url"] == current_masked_url:
                    if "url_encrypted" in old_config:
                        encrypted.pop("url", None)
                        encrypted["url_encrypted"] = old_config["url_encrypted"]
                    elif "url_encrypted" in encrypted:
                        # 历史明文敏感 URL 已由 _encrypt_config 升级加密，禁止回填旧明文覆盖密文。
                        encrypted.pop("url", None)
                    else:
                        encrypted.pop("url_encrypted", None)
                        encrypted["url"] = old_config["url"]
        channel.config_json = encrypted
    await db.commit()
    await db.refresh(channel)
    return _channel_out(channel)


@router.delete(
    "/channels/{channel_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="删除外部接收通道",
)
async def delete_channel(
    channel_id: int,
    db: AsyncSession = Depends(get_db),
    user: CurrentUser = Depends(require_notification_subscribe),
) -> None:
    channel = await _owned_channel(db, user.id, channel_id)
    await db.delete(channel)
    await db.commit()


@router.post(
    "/channels/{channel_id}/test",
    response_model=NotificationTestResultOut,
    summary="测试外部通道连通性",
)
async def test_channel(
    channel_id: int,
    db: AsyncSession = Depends(get_db),
    user: CurrentUser = Depends(require_notification_subscribe),
) -> NotificationTestResultOut:
    channel = await _owned_channel(db, user.id, channel_id)
    plugin = get_notification_channel(channel.channel_type)
    if plugin is None:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "通道插件已不可用")
    config = recipient_config(channel.config_json)
    event_uid = f"evt_test_{uuid.uuid4().hex[:12]}"
    snapshot = NotificationEventSnapshot(
        event_uid=event_uid,
        event_type="channel.test",
        category="PLATFORM",
        level="info",
        title="通道连通性测试",
        message="这是一条来自企业级 AI Agent 自动化评测平台的通知通道测试消息。",
        project_id=None,
        project_code=None,
        stage=None,
        resource_type="notification_channel",
        resource_id=str(channel.id),
        actor_username=user.username,
        payload={"test": True},
        created_at=datetime.now(),
    )
    hint = build_agent_hint(
        event_uid=event_uid,
        event_type="channel.test",
        resource_type="notification_channel",
        resource_id=channel.id,
        metrics={"test": True},
        suggested_tools=(),
        suggested_prompt=None,
    )
    ok = False
    http_status: int | None = None
    error_message: str | None = None
    try:
        config = plugin.validate_config(config)
        url = config.get("url")
        if isinstance(url, str) and url:
            await assert_url_allowed(url, field="Webhook url")
        async with httpx.AsyncClient(
            **safe_client_kwargs(timeout=15.0)
        ) as http_client:
            result = await plugin.send(
                ChannelSendContext(
                    event=snapshot,
                    agent_hint=hint,
                    recipient_user_id=user.id,
                    recipient_username=user.username,
                    channel_id=int(channel.id),
                    channel_name=channel.name,
                    config=config,
                    http_client=http_client,
                    timeout_seconds=float(config.get("timeout_seconds") or 5.0),
                )
            )
        ok = bool(result.ok)
        http_status = result.http_status
        error_message = result.error_message
    except Exception as exc:
        error_message = str(exc)
    channel.last_test_at = datetime.now()
    channel.last_test_status = "SUCCESS" if ok else "FAILED"
    channel.last_error = None if ok else error_message
    await db.commit()
    return NotificationTestResultOut(
        ok=ok,
        http_status=http_status,
        error_message=error_message,
        last_test_at=channel.last_test_at,
        last_test_status=channel.last_test_status,
    )


# --------------------------------------------------------------------------- #
# 订阅矩阵
# --------------------------------------------------------------------------- #
def _subscription_out(row: NotificationSubscription) -> NotificationSubscriptionOut:
    defn = get_event_def(str(row.event_type))
    return NotificationSubscriptionOut(
        id=row.id,
        target_kind=row.target_kind,  # type: ignore[arg-type]
        channel_id=row.channel_id,
        event_type=row.event_type,
        enabled=bool(row.enabled),
        scope_type=row.scope_type,  # type: ignore[arg-type]
        domain_id=row.domain_id,
        project_id=row.project_id,
        condition_config=dict(row.condition_config or {}) or None,
        default_inbox=bool(defn.default_inbox) if defn is not None else True,
        default_websocket=bool(defn.default_websocket) if defn is not None else True,
    )


def _valid_event_type(event_type: str) -> bool:
    """事件编码必须是目录内精确类型或已注册前缀通配（如 ``task.*``）。"""
    raw = (event_type or "").strip()
    if not raw:
        return False
    if get_event_def(raw) is not None:
        return True
    if raw.endswith("*"):
        prefix = raw[:-1]
        return any(
            item.event_type.startswith(prefix) for item in all_event_defs()
        )
    return False


#: 与迁移 ``uq_notif_sub_cell`` 完全一致的 ON CONFLICT 推断目标（NULL 归一为 0）。
_SUBSCRIPTION_CONFLICT_ELEMENTS: list[Any] = [
    "user_id",
    "target_kind",
    text("COALESCE(channel_id, 0)"),
    "event_type",
    "scope_type",
    text("COALESCE(domain_id, 0)"),
    text("COALESCE(project_id, 0)"),
]


def _integrity_sqlstate(exc: IntegrityError) -> str | None:
    orig = getattr(exc, "orig", None)
    return getattr(orig, "sqlstate", None) or getattr(orig, "pgcode", None)


def _is_foreign_key_violation(exc: IntegrityError) -> bool:
    if _integrity_sqlstate(exc) == "23503":
        return True
    return "foreign key" in str(getattr(exc, "orig", exc)).lower()


def _is_unique_violation(exc: IntegrityError) -> bool:
    if _integrity_sqlstate(exc) == "23505":
        return True
    message = str(getattr(exc, "orig", exc)).lower()
    return "unique" in message or "duplicate key" in message


async def _upsert_subscription_cell(
    db: AsyncSession,
    *,
    user_id: int,
    target_kind: str,
    channel_id: int | None,
    event_type: str,
    enabled: bool,
    scope_type: str,
    domain_id: int | None,
    project_id: int | None,
    condition_config: dict[str, Any] | None,
) -> None:
    """P3-4：用 PostgreSQL ``ON CONFLICT DO UPDATE`` 原子 upsert 单个订阅单元。

    ``replace=true`` 与普通 upsert 共用同一写法，并发保存同一用户矩阵时不会因
    ``uq_notif_sub_cell`` 抛 500。
    """
    stmt = (
        pg_insert(NotificationSubscription)
        .values(
            user_id=user_id,
            target_kind=target_kind,
            channel_id=channel_id,
            event_type=event_type,
            enabled=enabled,
            scope_type=scope_type,
            domain_id=domain_id,
            project_id=project_id,
            condition_config=condition_config,
        )
        .on_conflict_do_update(
            index_elements=_SUBSCRIPTION_CONFLICT_ELEMENTS,
            set_={
                "enabled": enabled,
                "condition_config": condition_config,
                "updated_at": datetime.now(),
            },
        )
    )
    await db.execute(stmt)


@router.get(
    "/subscriptions",
    response_model=list[NotificationSubscriptionOut],
    summary="本人订阅矩阵",
)
async def list_subscriptions(
    db: AsyncSession = Depends(get_db),
    user: CurrentUser = Depends(require_notification_read),
) -> list[NotificationSubscriptionOut]:
    rows = (
        await db.execute(
            select(NotificationSubscription)
            .where(NotificationSubscription.user_id == user.id)
            .order_by(NotificationSubscription.id.asc())
        )
    ).scalars().all()
    return [_subscription_out(item) for item in rows]


@router.put(
    "/subscriptions/matrix",
    response_model=list[NotificationSubscriptionOut],
    summary="保存本人订阅矩阵",
)
async def upsert_matrix(
    payload: NotificationMatrixUpdate,
    db: AsyncSession = Depends(get_db),
    user: CurrentUser = Depends(require_notification_subscribe),
) -> list[NotificationSubscriptionOut]:
    channels = {
        int(item.id): item
        for item in (
            await db.execute(
                select(NotificationChannel).where(NotificationChannel.user_id == user.id)
            )
        ).scalars().all()
    }
    # P3-4：按用户串行化整个矩阵保存事务，保证 replace=true 的 delete + upsert
    # 在并发保存同一用户时严格串行（事务提交后自动释放 advisory lock）。
    await db.execute(
        text("SELECT pg_advisory_xact_lock(:ns, :uid)"),
        {"ns": 7007, "uid": int(user.id)},
    )
    if payload.replace:
        await db.execute(
            delete(NotificationSubscription).where(
                NotificationSubscription.user_id == user.id
            )
        )
    seen: set[tuple[str, int, str, str, int, int]] = set()
    for cell in payload.rows:
        kind = cell.target_kind.upper()
        if kind not in {"INBOX", "WEBSOCKET", "CHANNEL"}:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "非法投递目标")
        event_type = (cell.event_type or "").strip()
        if not _valid_event_type(event_type):
            raise HTTPException(
                status.HTTP_422_UNPROCESSABLE_ENTITY,
                f"未注册的事件类型：{event_type or '(空)'}",
            )
        scope_type = (cell.scope_type or "ALL_ACCESSIBLE").upper()
        if scope_type == "PROJECT" and cell.project_id is None:
            raise HTTPException(
                status.HTTP_422_UNPROCESSABLE_ENTITY,
                "scope_type=PROJECT 必须指定 project_id",
            )
        if scope_type == "DOMAIN" and cell.domain_id is None:
            raise HTTPException(
                status.HTTP_422_UNPROCESSABLE_ENTITY,
                "scope_type=DOMAIN 必须指定 domain_id",
            )
        if kind == "CHANNEL" and (
            cell.channel_id is None or int(cell.channel_id) not in channels
        ):
            raise HTTPException(
                status.HTTP_422_UNPROCESSABLE_ENTITY, "外部通道不存在"
            )
        # P3-5：先精确校验作用域引用，FK 不存在时返回明确 422，而不是被
        # IntegrityError 吞成唯一键幂等跳过（接口 200 但行未创建）。
        if cell.domain_id is not None and (
            await db.get(AgentDomain, int(cell.domain_id)) is None
        ):
            raise HTTPException(
                status.HTTP_422_UNPROCESSABLE_ENTITY,
                f"业务域不存在：{cell.domain_id}",
            )
        if cell.project_id is not None and (
            await db.get(Project, int(cell.project_id)) is None
        ):
            raise HTTPException(
                status.HTTP_422_UNPROCESSABLE_ENTITY,
                f"项目不存在：{cell.project_id}",
            )
        key = (
            kind,
            int(cell.channel_id or 0),
            event_type,
            scope_type,
            int(cell.domain_id or 0),
            int(cell.project_id or 0),
        )
        if key in seen:
            continue
        seen.add(key)
        try:
            await _upsert_subscription_cell(
                db,
                user_id=user.id,
                target_kind=kind,
                channel_id=cell.channel_id,
                event_type=event_type,
                enabled=bool(cell.enabled),
                scope_type=scope_type,
                domain_id=cell.domain_id,
                project_id=cell.project_id,
                condition_config=cell.condition_config,
            )
        except IntegrityError as exc:
            if _is_foreign_key_violation(exc):
                raise HTTPException(
                    status.HTTP_422_UNPROCESSABLE_ENTITY,
                    "订阅作用域引用的业务域 / 项目 / 通道不存在",
                ) from exc
            if _is_unique_violation(exc):
                raise HTTPException(
                    status.HTTP_409_CONFLICT,
                    "订阅单元发生并发写入冲突，请重试",
                ) from exc
            raise
    await db.commit()
    rows = (
        await db.execute(
            select(NotificationSubscription)
            .where(NotificationSubscription.user_id == user.id)
            .order_by(NotificationSubscription.id.asc())
        )
    ).scalars().all()
    return [_subscription_out(item) for item in rows]


# --------------------------------------------------------------------------- #
# 投递记录
# --------------------------------------------------------------------------- #
@router.get(
    "/deliveries",
    response_model=NotificationDeliveryLogOut,
    summary="本人外部投递记录",
)
async def list_deliveries(
    delivery_kind: str = Query(
        default="EXTERNAL", pattern=r"^(?i:EXTERNAL|INBOX|WEBSOCKET)$"
    ),
    delivery_status: str | None = Query(default=None),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=_MAX_LIMIT),
    db: AsyncSession = Depends(get_db),
    user: CurrentUser = Depends(require_notification_read),
) -> NotificationDeliveryLogOut:
    # R2-A04：投递记录同样必须应用 PROJECT PAT 项目锁过滤与 delivery_kind 白名单收敛，
    # 防止通过 delivery_kind=INBOX/WEBSOCKET 读取锁定项目之外的通知标题 / payload。
    conditions = [
        NotificationDelivery.user_id == user.id,
        NotificationDelivery.delivery_kind == delivery_kind.upper(),
        *_pat_project_filter(user),
    ]
    if delivery_status:
        conditions.append(NotificationDelivery.status == delivery_status.upper())
    total = int(
        await db.scalar(
            select(func.count(NotificationDelivery.id))
            .join(NotificationEvent, NotificationEvent.id == NotificationDelivery.event_id)
            .where(*conditions)
        )
        or 0
    )
    rows = (
        await db.execute(
            select(NotificationDelivery, NotificationEvent)
            .join(NotificationEvent, NotificationEvent.id == NotificationDelivery.event_id)
            .where(*conditions)
            .order_by(NotificationDelivery.id.desc())
            .offset((page - 1) * page_size)
            .limit(page_size)
        )
    ).all()
    return NotificationDeliveryLogOut(
        items=[_delivery_out(delivery, event) for delivery, event in rows],
        total=total,
        page=page,
        page_size=page_size,
    )
