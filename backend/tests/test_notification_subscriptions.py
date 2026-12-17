"""ARCH-007 通知订阅、可插拔 SPI、PG 用户 RLS 与 Outbox 全量单测。"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta
from typing import Any, ClassVar

import httpx
import pytest
from sqlalchemy import delete, func, select, text, update

from agent_eval.core.context import user_context
from agent_eval.core.crypto import decrypt_value
from agent_eval.core.net_guard import SSRFBlockedError
from agent_eval.core.security import hash_password
from agent_eval.db.session import SessionLocal, open_bypass_session
from agent_eval.models.notification import (
    NotificationChannel,
    NotificationDelivery,
    NotificationEvent,
    NotificationPreference,
    NotificationSubscription,
)
from agent_eval.models.user import SysRole, SysUser, sys_user_role
from agent_eval.models.workspace import Project, ProjectMember
from agent_eval.services.auth.seed import sync_auth_seed
from agent_eval.services.notifications import (
    channel_catalog,
    condition_catalog,
    evaluate_conditions,
    get_notification_channel,
    register_condition,
    register_notification_channel,
)
from agent_eval.services.notifications.channels.base import (
    ChannelSendContext,
    ChannelSendResult,
)
from agent_eval.services.notifications.dispatcher import (
    _process_external,
    recipient_config,
)
from agent_eval.services.notifications.emitter import emit_notification_event
from agent_eval.services.notifications.matcher import in_quiet_hours

pytestmark = [pytest.mark.postgres_rls]

PASSWORD = "Str0ng-Passw0rd!"
PROJECT_CODE = "ask-bill-dev"


async def _project(db) -> Project:
    return (
        await db.execute(select(Project).where(Project.code == PROJECT_CODE))
    ).scalar_one()


async def _role(db, code: str) -> SysRole:
    return (await db.execute(select(SysRole).where(SysRole.code == code))).scalar_one()


async def _make_user(db, *, platform_role: str = "PLATFORM_MEMBER", project_role: str = "PROJECT_OWNER") -> SysUser:
    suffix = uuid.uuid4().hex[:8]
    user = SysUser(
        username=f"notif_{suffix}",
        username_lower=f"notif_{suffix}",
        display_name=f"通知用户 {suffix}",
        password_hash=hash_password(PASSWORD),
        status="ACTIVE",
        must_change_password=False,
        token_version=1,
    )
    db.add(user)
    await db.flush()
    await db.execute(
        sys_user_role.insert().values(
            user_id=user.id, role_id=(await _role(db, platform_role)).id
        )
    )
    project = await _project(db)
    db.add(
        ProjectMember(
            project_id=project.id,
            user_id=user.id,
            role_id=(await _role(db, project_role)).id,
        )
    )
    await db.flush()
    return user


async def _cleanup(user_ids: list[int], event_ids: list[int]) -> None:
    async with open_bypass_session() as db:
        if user_ids:
            await db.execute(
                delete(NotificationSubscription).where(
                    NotificationSubscription.user_id.in_(user_ids)
                )
            )
            await db.execute(
                delete(NotificationChannel).where(
                    NotificationChannel.user_id.in_(user_ids)
                )
            )
            await db.execute(
                delete(NotificationDelivery).where(
                    NotificationDelivery.user_id.in_(user_ids)
                )
            )
            await db.execute(
                delete(NotificationPreference).where(
                    NotificationPreference.user_id.in_(user_ids)
                )
            )
            await db.execute(
                delete(ProjectMember).where(ProjectMember.user_id.in_(user_ids))
            )
            await db.execute(
                delete(sys_user_role).where(sys_user_role.c.user_id.in_(user_ids))
            )
            await db.execute(delete(SysUser).where(SysUser.id.in_(user_ids)))
        if event_ids:
            await db.execute(
                delete(NotificationEvent).where(NotificationEvent.id.in_(event_ids))
            )
        await db.commit()


async def _delivery_kinds(user_id: int, event_id: int) -> set[str]:
    async with open_bypass_session() as db:
        rows = (
            await db.execute(
                select(NotificationDelivery.delivery_kind).where(
                    NotificationDelivery.user_id == user_id,
                    NotificationDelivery.event_id == event_id,
                )
            )
        ).scalars().all()
    return set(rows)


# --------------------------------------------------------------------------- #
# 1. 通道加密 / 掩码 / SSRF / HMAC
# --------------------------------------------------------------------------- #
def test_generic_webhook_encrypts_masks_and_blocks_ssrf() -> None:
    from agent_eval.api.v1.notifications import (
        _encrypt_config,
        _mask_config,
        _merge_plain_config,
        _secret_keys,
    )

    plugin = get_notification_channel("GENERIC_WEBHOOK")
    assert plugin is not None
    secret_keys = _secret_keys(plugin.config_schema)
    assert {"signing_secret", "bearer_token"} <= secret_keys

    stored = _encrypt_config(
        {
            "url": "https://example.com/hook",
            "signing_secret": "s3cr3t",
            "bearer_token": "ae_token",
        },
        secret_keys,
    )
    assert "signing_secret" not in stored
    assert "bearer_token" not in stored
    assert decrypt_value(stored["signing_secret_encrypted"]) == "s3cr3t"
    assert decrypt_value(stored["bearer_token_encrypted"]) == "ae_token"

    masked = _mask_config(stored, secret_keys)
    assert masked["signing_secret"] == "***"
    assert masked["bearer_token"] == "***"
    assert masked["url"] == "https://example.com/hook"

    # 回显 *** 时保留原密文语义
    merged = _merge_plain_config(stored, {"signing_secret": "***"})
    assert merged["signing_secret"] == "s3cr3t"

    with pytest.raises(SSRFBlockedError):
        plugin.validate_config({"url": "http://169.254.169.254/latest/meta-data"})
    with pytest.raises(SSRFBlockedError):
        plugin.validate_config({"url": "http://10.0.0.1/hook"})


def test_generic_webhook_encrypts_nested_headers_and_url_query() -> None:
    from agent_eval.api.v1.notifications import (
        _encrypt_config,
        _mask_config,
        _merge_plain_config,
        _secret_keys,
    )

    plugin = get_notification_channel("GENERIC_WEBHOOK")
    assert plugin is not None
    secret_keys = _secret_keys(plugin.config_schema)
    plain = {
        "url": "https://example.com/hook?access_token=URLSECRET&region=cn",
        "headers": {
            "X-Api-Key": "HDRSECRET",
            "Authorization": "Bearer TOPSECRET",
            "X-Trace": "public",
        },
        "signing_secret": "SIGN",
    }
    stored = _encrypt_config(plain, secret_keys)
    serialized = str(stored)
    # DB 零明文：顶层密钥、嵌套 Header、URL query token 全部不可见。
    for secret in ("URLSECRET", "HDRSECRET", "TOPSECRET", "SIGN"):
        assert secret not in serialized
    assert "url" not in stored and "url_encrypted" in stored
    assert stored["headers"]["X-Api-Key_encrypted"]
    assert stored["headers"]["Authorization_encrypted"]
    assert stored["headers"]["X-Trace"] == "public"

    masked = _mask_config(stored, secret_keys)
    assert masked["url"].startswith("https://example.com/hook")
    assert "URLSECRET" not in masked["url"]
    assert masked["headers"]["X-Api-Key"] == "***"
    assert masked["headers"]["Authorization"] == "***"
    assert masked["headers"]["X-Trace"] == "public"
    assert masked["signing_secret"] == "***"

    # 回显 *** / 掩码 URL 时更新：保留原密文语义，发送前可还原完整明文。
    merged = _merge_plain_config(stored, {"headers": {"X-Api-Key": "***"}, "url": masked["url"]})
    assert merged["url"] == plain["url"]
    assert merged["headers"]["X-Api-Key"] == "HDRSECRET"
    assert merged["headers"]["Authorization"] == "Bearer TOPSECRET"
    restored = recipient_config(stored)
    assert restored["url"] == plain["url"]
    assert restored["headers"]["X-Api-Key"] == "HDRSECRET"


def test_mask_config_tolerates_corrupt_ciphertext_and_url_fragment() -> None:
    """N-03 / N-07：损坏密文不 500；fragment 与分号参数同样被识别并掩码。"""
    from agent_eval.api.v1.notifications import (
        _encrypt_config,
        _mask_config,
        _secret_keys,
        _url_has_sensitive_query,
    )

    plugin = get_notification_channel("GENERIC_WEBHOOK")
    assert plugin is not None
    secret_keys = _secret_keys(plugin.config_schema)

    # 损坏 / 密钥轮换失配的 url_encrypted 与嵌套密文只降级为掩码，不抛异常。
    masked = _mask_config(
        {
            "url_encrypted": "enc:v1:garbage",
            "headers": {
                "X-Api-Key_encrypted": "enc:v1:garbage",
                "X-Trace": "public",
            },
        },
        secret_keys,
    )
    assert masked["url"] == "***"
    assert masked["headers"]["X-Api-Key"] == "***"
    assert masked["headers"]["X-Trace"] == "public"

    # fragment 与非标准分号分隔的敏感参数都必须触发整条 URL 加密。
    assert _url_has_sensitive_query("https://example.com/hook#access_token=SECRET")
    assert _url_has_sensitive_query("https://example.com/hook?a=1;access_token=SECRET")
    for url in (
        "https://example.com/hook#access_token=SECRET",
        "https://example.com/hook?a=1;access_token=SECRET",
    ):
        stored = _encrypt_config({"url": url}, secret_keys)
        assert "url" not in stored and "url_encrypted" in stored
        echoed = _mask_config(stored, secret_keys)
        assert "SECRET" not in echoed["url"]
        assert "***" in echoed["url"]


def test_webhook_rejects_non_string_header_values() -> None:
    """N-08：非字符串 / 容器型 header 值必须 422，不得静默丢弃敏感头。"""
    plugin = get_notification_channel("GENERIC_WEBHOOK")
    assert plugin is not None
    with pytest.raises(ValueError):
        plugin.validate_config(
            {"url": "https://example.com/hook", "headers": {"Authorization": {"nested": 1}}}
        )
    with pytest.raises(ValueError):
        plugin.validate_config(
            {"url": "https://example.com/hook", "headers": {"Authorization": None}}
        )
    # 标量值安全转字符串后保留，不丢头。
    normalized = plugin.validate_config(
        {"url": "https://example.com/hook", "headers": {"X-Retry": 3}}
    )
    assert normalized["headers"] == {"X-Retry": "3"}


def test_generic_webhook_hmac_signature_and_template(monkeypatch) -> None:
    captured: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["headers"] = dict(request.headers)
        captured["body"] = request.content.decode("utf-8")
        return httpx.Response(200, json={"ok": True})

    import asyncio

    from agent_eval.services.notifications.channels import webhook as webhook_module
    from agent_eval.services.notifications.channels.base import NotificationEventSnapshot

    async def _allow(*_args: Any, **_kwargs: Any) -> None:
        return None

    monkeypatch.setattr(webhook_module, "assert_url_allowed", _allow)

    plugin = get_notification_channel("GENERIC_WEBHOOK")
    assert plugin is not None
    ctx = ChannelSendContext(
        event=NotificationEventSnapshot(
            event_uid="evt_test",
            event_type="task.failed",
            category="TASK",
            level="error",
            title="回归失败",
            message="项目 ask-bill-qa 任务 #1 失败 6 条",
            project_id=12,
            project_code="ask-bill-qa",
            payload={"pass_rate": 88.0, "failed_count": 6},
        ),
        agent_hint={"project_id": 12, "suggested_tools": ["get_task_failures"]},
        recipient_user_id=7,
        recipient_username="alice",
        channel_id=1,
        channel_name="我的小助手",
        config={
            "url": "https://example.com/hook",
            "method": "POST",
            "signing_secret": "sec_123",
            "body_template": {
                "text": "{{ event.title }} / {{ agent_hint.project_id }}",
            },
        },
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )
    result = asyncio.run(plugin.send(ctx))
    assert result.ok is True
    assert "x-agenteval-signature" in captured["headers"]
    assert captured["headers"]["x-agenteval-signature"].startswith("sha256=")
    assert "x-agenteval-timestamp" in captured["headers"]
    assert '"text"' in captured["body"]
    assert "12" in captured["body"]


# --------------------------------------------------------------------------- #
# 2. SPI 扩展点：通道与条件
# --------------------------------------------------------------------------- #
def test_channel_and_condition_spi_registration() -> None:
    assert any(item["channel_type"] == "GENERIC_WEBHOOK" for item in channel_catalog())

    @register_notification_channel
    class FakeChannel:
        channel_type = "fake_internal"
        display_name = "内网测试通道"
        config_schema: ClassVar[dict[str, Any]] = {"type": "object", "properties": {}}

        def validate_config(self, config: dict[str, Any]) -> dict[str, Any]:
            return dict(config)

        async def send(self, ctx: ChannelSendContext) -> ChannelSendResult:
            return ChannelSendResult(ok=True)

    assert get_notification_channel("fake_internal") is not None
    assert any(item["channel_type"] == "fake_internal" for item in channel_catalog())

    @register_condition
    class MinP95Condition:
        condition_key = "min_p95_ms_test"
        display_name = "P95 时延高于"
        value_schema: ClassVar[dict[str, Any]] = {"type": "number"}

        def matches(self, event: Any, threshold: Any) -> bool:
            return float((event.payload or {}).get("p95_ms") or 0) >= float(threshold)

    assert any(item["condition_key"] == "min_p95_ms_test" for item in condition_catalog())
    event = type("E", (), {"payload": {"p95_ms": 900}, "level": "warning"})()
    assert evaluate_conditions({"min_p95_ms_test": 800}, event) is True
    assert evaluate_conditions({"min_p95_ms_test": 1000}, event) is False


# --------------------------------------------------------------------------- #
# 3. 订阅矩阵 / 总开关 / 条件 / 免打扰 / 实时 RBAC
# --------------------------------------------------------------------------- #
async def test_matrix_preferences_conditions_and_rbac() -> None:
    async with open_bypass_session() as db:
        await sync_auth_seed(db)
        project = await _project(db)
        user_a = await _make_user(db)
        user_b = await _make_user(db)
        db.add(NotificationPreference(user_id=user_a.id, inbox_enabled=True, websocket_enabled=True))
        # B 显式只订阅 WebSocket，并显式退订 INBOX（enabled=False 必须生效）
        db.add(
            NotificationSubscription(
                user_id=user_b.id,
                target_kind="WEBSOCKET",
                event_type="task.*",
                enabled=True,
                scope_type="ALL_ACCESSIBLE",
            )
        )
        db.add(
            NotificationSubscription(
                user_id=user_b.id,
                target_kind="INBOX",
                event_type="task.*",
                enabled=False,
                scope_type="ALL_ACCESSIBLE",
            )
        )
        await db.commit()
        pid = project.id
        ids = [user_a.id, user_b.id]

    event_ids: list[int] = []
    try:
        event_id = await emit_notification_event(
            "task.failed",
            project_id=pid,
            owner_user_id=ids[0],
            resource_type="batch_task",
            resource_id=1,
            payload={"pass_rate": 80.0, "failed_count": 5, "total_cases": 25},
        )
        assert event_id is not None
        event_ids.append(event_id)
        assert await _delivery_kinds(ids[0], event_id) == {"INBOX", "WEBSOCKET"}
        assert await _delivery_kinds(ids[1], event_id) == {"WEBSOCKET"}

        # A 关闭 WebSocket 总开关 -> 仅站内
        async with open_bypass_session() as db:
            prefs = await db.get(NotificationPreference, ids[0])
            assert prefs is not None
            prefs.websocket_enabled = False
            await db.commit()
        event_id2 = await emit_notification_event(
            "task.failed", project_id=pid, owner_user_id=ids[0], resource_id=2
        )
        assert event_id2 is not None
        event_ids.append(event_id2)
        assert await _delivery_kinds(ids[0], event_id2) == {"INBOX"}

        # 条件不满足：通过率 80 >= 50 -> 无投递
        async with open_bypass_session() as db:
            prefs = await db.get(NotificationPreference, ids[0])
            assert prefs is not None
            prefs.inbox_enabled = False
            prefs.websocket_enabled = False
            db.add(
                NotificationSubscription(
                    user_id=ids[0],
                    target_kind="INBOX",
                    event_type="quality.*",
                    enabled=True,
                    scope_type="ALL_ACCESSIBLE",
                    condition_config={"pass_rate_below": 50},
                )
            )
            await db.commit()
        event_id3 = await emit_notification_event(
            "quality.pass_rate_drop",
            project_id=pid,
            owner_user_id=ids[0],
            payload={"pass_rate": 80.0, "failed_count": 1, "total_cases": 10},
        )
        assert event_id3 is not None
        event_ids.append(event_id3)
        assert await _delivery_kinds(ids[0], event_id3) == set()
    finally:
        await _cleanup(ids, event_ids)


async def test_user_scope_approval_receipts_never_leak_to_other_subscribers() -> None:
    """ANTI-P1-01：USER 作用域审批回执只能投递给归属人，订阅 approval.* 的他人 0 投递。"""
    async with open_bypass_session() as db:
        await sync_auth_seed(db)
        project = await _project(db)
        owner = await _make_user(db)
        other = await _make_user(db)
        for user in (owner, other):
            for target_kind in ("INBOX", "WEBSOCKET"):
                db.add(
                    NotificationSubscription(
                        user_id=user.id,
                        target_kind=target_kind,
                        event_type="approval.*",
                        enabled=True,
                        scope_type="ALL_ACCESSIBLE",
                    )
                )
        await db.commit()
        owner_id, other_id, pid = int(owner.id), int(other.id), int(project.id)

    event_ids: list[int] = []
    try:
        for event_type in (
            "approval.approved",
            "approval.rejected",
            "approval.changes_requested",
            "approval.expired",
        ):
            event_id = await emit_notification_event(
                event_type,
                project_id=pid,
                owner_user_id=owner_id,
                resource_type="approval_request",
                resource_id=1,
            )
            assert event_id is not None
            event_ids.append(event_id)
            assert await _delivery_kinds(owner_id, event_id) == {"INBOX", "WEBSOCKET"}
            # 其他用户即使显式订阅 approval.* ALL_ACCESSIBLE，也不得收到任何回执。
            assert await _delivery_kinds(other_id, event_id) == set()
    finally:
        await _cleanup([owner_id, other_id], event_ids)


async def test_quiet_hours_suppresses_realtime_and_external_but_keeps_inbox() -> None:
    assert in_quiet_hours({"start": "00:00", "end": "23:59"}) is True
    assert in_quiet_hours({"start": "08:00", "end": "09:00"}, now=datetime(2026, 1, 1, 12, 0)) is False

    async with open_bypass_session() as db:
        await sync_auth_seed(db)
        project = await _project(db)
        user = await _make_user(db)
        db.add(
            NotificationPreference(
                user_id=user.id,
                inbox_enabled=True,
                websocket_enabled=True,
                quiet_hours={"start": "00:00", "end": "23:59"},
            )
        )
        await db.commit()
        uid, pid = user.id, project.id
    event_ids: list[int] = []
    try:
        event_id = await emit_notification_event(
            "task.completed", project_id=pid, owner_user_id=uid
        )
        assert event_id is not None
        event_ids.append(event_id)
        # P2-07：免打扰只抑制 WS / EXTERNAL，站内信必须保留。
        assert await _delivery_kinds(uid, event_id) == {"INBOX"}
    finally:
        await _cleanup([uid], event_ids)


# --------------------------------------------------------------------------- #
# 4. 用户级 PG RLS 隔离
# --------------------------------------------------------------------------- #
async def test_user_owned_tables_rls_isolation() -> None:
    async with open_bypass_session() as db:
        await sync_auth_seed(db)
        user_a = await _make_user(db)
        user_b = await _make_user(db)
        project = await _project(db)
        db.add(NotificationPreference(user_id=user_a.id, inbox_enabled=True))
        db.add(NotificationPreference(user_id=user_b.id, inbox_enabled=False))
        channel_a = NotificationChannel(
            user_id=user_a.id, name="A 通道", channel_type="GENERIC_WEBHOOK",
            config_json={"url": "https://example.com/a"},
        )
        channel_b = NotificationChannel(
            user_id=user_b.id, name="B 通道", channel_type="GENERIC_WEBHOOK",
            config_json={"url": "https://example.com/b"},
        )
        db.add_all([channel_a, channel_b])
        await db.flush()
        subscription_a = NotificationSubscription(
            user_id=user_a.id, target_kind="INBOX", event_type="task.*"
        )
        subscription_b = NotificationSubscription(
            user_id=user_b.id, target_kind="INBOX", event_type="task.*"
        )
        db.add_all([subscription_a, subscription_b])
        await db.flush()
        event = NotificationEvent(
            event_uid=f"evt_{uuid.uuid4().hex}",
            event_type="task.failed",
            category="TASK",
            level="error",
            project_id=project.id,
            title="RLS 事件",
            message="RLS",
            dispatch_status="DISPATCHED",
        )
        db.add(event)
        await db.flush()
        delivery_a = NotificationDelivery(
            event_id=event.id, user_id=user_a.id, delivery_kind="INBOX", status="SENT"
        )
        delivery_b = NotificationDelivery(
            event_id=event.id, user_id=user_b.id, delivery_kind="INBOX", status="SENT"
        )
        db.add_all([delivery_a, delivery_b])
        await db.commit()
        a_id, b_id = user_a.id, user_b.id
        channel_b_id = channel_b.id
        subscription_b_id = subscription_b.id
        delivery_b_id, event_id = delivery_b.id, event.id

    try:
        with user_context(a_id):
            async with SessionLocal() as db:
                # 低权限账号真实性断言：若用高权账号跑，本测试必须失败而非“假通过”。
                current_user = await db.scalar(text("SELECT current_user"))
                from sqlalchemy.engine import make_url

                from agent_eval.core.config import settings as app_settings

                assert current_user == make_url(app_settings.sync_database_url).username
                rows = (
                    await db.execute(
                        select(NotificationPreference.user_id).where(
                            NotificationPreference.user_id.in_([a_id, b_id])
                        )
                    )
                ).scalars().all()
                assert list(rows) == [a_id]
                # 四张私有表跨用户 SELECT 全部被 RLS 拦截。
                assert (
                    await db.scalar(
                        select(func.count(NotificationChannel.id)).where(
                            NotificationChannel.user_id == b_id
                        )
                    )
                ) == 0
                assert (
                    await db.scalar(
                        select(func.count(NotificationSubscription.id)).where(
                            NotificationSubscription.user_id == b_id
                        )
                    )
                ) == 0
                assert (
                    await db.scalar(
                        select(func.count(NotificationDelivery.id)).where(
                            NotificationDelivery.user_id == b_id
                        )
                    )
                ) == 0
                # UPDATE / DELETE 同样不可越权（0 行受影响）。
                updated = await db.execute(
                    update(NotificationPreference)
                    .where(NotificationPreference.user_id == b_id)
                    .values(inbox_enabled=True)
                )
                assert updated.rowcount == 0
                preference_deleted = await db.execute(
                    delete(NotificationPreference).where(
                        NotificationPreference.user_id == b_id
                    )
                )
                assert preference_deleted.rowcount == 0
                channel_updated = await db.execute(
                    update(NotificationChannel)
                    .where(NotificationChannel.id == channel_b_id)
                    .values(name="越权改名")
                )
                assert channel_updated.rowcount == 0
                deleted = await db.execute(
                    delete(NotificationChannel).where(NotificationChannel.id == channel_b_id)
                )
                assert deleted.rowcount == 0
                # P2-13：subscription / delivery 同样补齐跨用户 UPDATE / DELETE 拦截。
                sub_updated = await db.execute(
                    update(NotificationSubscription)
                    .where(NotificationSubscription.user_id == b_id)
                    .values(enabled=False)
                )
                assert sub_updated.rowcount == 0
                sub_deleted = await db.execute(
                    delete(NotificationSubscription).where(
                        NotificationSubscription.id == subscription_b_id
                    )
                )
                assert sub_deleted.rowcount == 0
                delivery_updated = await db.execute(
                    update(NotificationDelivery)
                    .where(NotificationDelivery.user_id == b_id)
                    .values(read_at=datetime.now())
                )
                assert delivery_updated.rowcount == 0
                delivery_deleted = await db.execute(
                    delete(NotificationDelivery).where(
                        NotificationDelivery.id == delivery_b_id
                    )
                )
                assert delivery_deleted.rowcount == 0
                await db.rollback()
        with user_context(b_id):
            async with SessionLocal() as db:
                rows = (
                    await db.execute(
                        select(NotificationPreference.user_id).where(
                            NotificationPreference.user_id.in_([a_id, b_id])
                        )
                    )
                ).scalars().all()
                assert list(rows) == [b_id]
        # FORCE RLS 策略存在
        async with open_bypass_session() as db:
            policies = (
                await db.execute(
                    text(
                        "SELECT tablename FROM pg_policies WHERE policyname = 'p_user_owned'"
                    )
                )
            ).scalars().all()
        assert {
            "notification_preference",
            "notification_channel",
            "notification_subscription",
            "notification_delivery",
        } <= set(policies)
        # WS ack 越权：A 不能把 B 的投递标记已读。
        from agent_eval.api.v1.ws import _notification_ack

        await _notification_ack(int(a_id), int(delivery_b_id))
        async with open_bypass_session() as db:
            row = await db.get(NotificationDelivery, delivery_b_id)
            assert row is not None and row.read_at is None
    finally:
        await _cleanup([a_id, b_id], [event_id])


# --------------------------------------------------------------------------- #
# 5. WebSocket 核心行为：since_id 补推 / ack / websocket_enabled 抑制
# --------------------------------------------------------------------------- #
async def test_ws_increment_ack_and_switch_suppression() -> None:
    from agent_eval.api.v1.ws import (
        _notification_ack,
        _notification_initial_frames,
        _notification_ws_enabled,
    )

    async with open_bypass_session() as db:
        await sync_auth_seed(db)
        project = await _project(db)
        user = await _make_user(db)
        db.add(
            NotificationPreference(
                user_id=user.id, inbox_enabled=True, websocket_enabled=True
            )
        )
        await db.commit()
        uid, pid = user.id, project.id
    event_ids: list[int] = []
    try:
        event_id = await emit_notification_event(
            "task.failed", project_id=pid, owner_user_id=uid
        )
        assert event_id is not None
        event_ids.append(event_id)
        async with open_bypass_session() as db:
            delivery = (
                await db.execute(
                    select(NotificationDelivery).where(
                        NotificationDelivery.user_id == uid,
                        NotificationDelivery.delivery_kind == "INBOX",
                    )
                )
            ).scalars().first()
        assert delivery is not None
        frames, unread = await _notification_initial_frames(uid, delivery.id - 1)
        assert unread >= 1
        assert any(frame["type"] == "notification.created" for frame in frames)

        remaining = await _notification_ack(uid, delivery.id)
        assert remaining == 0
        frames_after, unread_after = await _notification_initial_frames(uid, delivery.id - 1)
        assert frames_after == []
        assert unread_after == 0

        async with open_bypass_session() as db:
            prefs = await db.get(NotificationPreference, uid)
            assert prefs is not None
            prefs.websocket_enabled = False
            await db.commit()
        assert await _notification_ws_enabled(uid) is False
    finally:
        await _cleanup([uid], event_ids)


# --------------------------------------------------------------------------- #
# 6. Outbox 指数退避与死信
# --------------------------------------------------------------------------- #
async def test_outbox_backoff_and_dead_letter(monkeypatch) -> None:
    import agent_eval.services.notifications.dispatcher as dispatcher

    class FailingChannel:
        channel_type = "GENERIC_WEBHOOK"
        display_name = "失败通道"
        config_schema: ClassVar[dict[str, Any]] = {"type": "object", "properties": {}}

        def __init__(self, retryable: bool) -> None:
            self.retryable = retryable

        def validate_config(self, config: dict[str, Any]) -> dict[str, Any]:
            return dict(config)

        async def send(self, ctx: ChannelSendContext) -> ChannelSendResult:
            return ChannelSendResult(
                ok=False, http_status=500, error_message="boom", retryable=self.retryable
            )

    async with open_bypass_session() as db:
        await sync_auth_seed(db)
        project = await _project(db)
        user = await _make_user(db)
        channel = NotificationChannel(
            user_id=user.id,
            name="失败通道",
            channel_type="GENERIC_WEBHOOK",
            is_active=True,
            config_json={"url": "https://example.com/hook"},
        )
        db.add(channel)
        await db.flush()
        event = NotificationEvent(
            event_uid=f"evt_{uuid.uuid4().hex}",
            event_type="task.failed",
            category="TASK",
            level="error",
            project_id=project.id,
            title="失败",
            message="失败",
            agent_hint_json={},
            dispatch_status="DISPATCHED",
        )
        db.add(event)
        await db.flush()
        delivery = NotificationDelivery(
            event_id=event.id,
            user_id=user.id,
            delivery_kind="EXTERNAL",
            channel_id=channel.id,
            status="PENDING",
            next_retry_at=datetime.now(),
        )
        db.add(delivery)
        await db.commit()
        delivery_id, uid, eid = delivery.id, user.id, event.id

    try:
        monkeypatch.setattr(
            dispatcher, "get_notification_channel", lambda _t: FailingChannel(True)
        )
        async with httpx.AsyncClient() as client:
            assert await _process_external(delivery_id, client) is False
        async with open_bypass_session() as db:
            row = await db.get(NotificationDelivery, delivery_id)
            assert row is not None
            assert row.status == "FAILED"
            assert row.attempts == 1
            assert row.next_retry_at is not None
            assert row.next_retry_at > datetime.now()
            row.status = "PENDING"
            row.next_retry_at = datetime.now()
            await db.commit()

        monkeypatch.setattr(
            dispatcher, "get_notification_channel", lambda _t: FailingChannel(False)
        )
        async with httpx.AsyncClient() as client:
            assert await _process_external(delivery_id, client) is False
        async with open_bypass_session() as db:
            row = await db.get(NotificationDelivery, delivery_id)
            assert row is not None
            assert row.status == "DEAD"
            assert row.next_retry_at is None
    finally:
        await _cleanup([uid], [eid])


def test_channel_save_stage_ssrf_and_no_redirect(monkeypatch) -> None:
    import asyncio

    from agent_eval.api.v1.notifications import _validate_channel_config
    from agent_eval.core.net_guard import SSRFBlockedError
    from agent_eval.services.notifications.channels import webhook as webhook_module
    from agent_eval.services.notifications.channels.base import NotificationEventSnapshot

    plugin = get_notification_channel("GENERIC_WEBHOOK")
    assert plugin is not None
    # 保存阶段即执行 DNS 级 SSRF 校验（云元数据地址立即拒绝）。
    with pytest.raises(SSRFBlockedError):
        asyncio.run(
            _validate_channel_config(
                plugin, {"url": "http://169.254.169.254/latest/meta-data"}
            )
        )

    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(str(request.url))
        if str(request.url).endswith("/redirect"):
            return httpx.Response(302, headers={"Location": "http://169.254.169.254/secret"})
        return httpx.Response(200, json={"ok": True})

    async def _allow(*_args, **_kwargs) -> None:
        return None

    monkeypatch.setattr(webhook_module, "assert_url_allowed", _allow)
    ctx = ChannelSendContext(
        event=NotificationEventSnapshot(
            event_uid="evt_redirect",
            event_type="task.failed",
            category="TASK",
            level="error",
            title="302",
            message="302",
        ),
        agent_hint={},
        recipient_user_id=1,
        recipient_username="tester",
        channel_id=1,
        channel_name="302 通道",
        config={"url": "https://example.com/redirect"},
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )
    result = asyncio.run(plugin.send(ctx))
    assert result.ok is False
    assert result.http_status == 302
    # follow_redirects=False：只请求 1 次，不跟随 Location。
    assert calls == ["https://example.com/redirect"]


async def test_disabled_user_and_revoked_permission_never_sent(monkeypatch) -> None:
    import agent_eval.services.notifications.dispatcher as dispatcher
    from agent_eval.models.user import SysUser, sys_user_role
    from agent_eval.services.notifications.channels.base import ChannelSendResult

    sent: list[int] = []

    class RecordingChannel:
        channel_type = "GENERIC_WEBHOOK"
        display_name = "记录通道"
        config_schema: ClassVar[dict[str, Any]] = {"type": "object", "properties": {}}

        def validate_config(self, config: dict[str, Any]) -> dict[str, Any]:
            return dict(config)

        async def send(self, ctx: ChannelSendContext) -> ChannelSendResult:
            sent.append(ctx.recipient_user_id)
            return ChannelSendResult(ok=True)

    async with open_bypass_session() as db:
        await sync_auth_seed(db)
        project = await _project(db)
        user = await _make_user(db)
        channel = NotificationChannel(
            user_id=user.id,
            name="记录通道",
            channel_type="GENERIC_WEBHOOK",
            is_active=True,
            config_json={"url": "https://example.com/hook"},
        )
        db.add(channel)
        await db.flush()
        event = NotificationEvent(
            event_uid=f"evt_{uuid.uuid4().hex}",
            event_type="task.failed",
            category="TASK",
            level="error",
            project_id=project.id,
            title="失败",
            message="失败",
            agent_hint_json={},
            dispatch_status="DISPATCHED",
        )
        db.add(event)
        await db.flush()
        external = NotificationDelivery(
            event_id=event.id,
            user_id=user.id,
            delivery_kind="EXTERNAL",
            channel_id=channel.id,
            status="FAILED",
            next_retry_at=datetime.now(),
        )
        websocket = NotificationDelivery(
            event_id=event.id,
            user_id=user.id,
            delivery_kind="WEBSOCKET",
            status="PENDING",
        )
        db.add_all([external, websocket])
        await db.commit()
        uid, eid, ext_id, ws_id = user.id, event.id, external.id, websocket.id

    try:
        # 停用账号后：外部通道即使保留订阅与通道，也绝不发送。
        async with open_bypass_session() as db:
            row = await db.get(SysUser, uid)
            assert row is not None
            row.status = "DISABLED"
            await db.commit()
        monkeypatch.setattr(dispatcher, "get_notification_channel", lambda _t: RecordingChannel())
        async with httpx.AsyncClient() as client:
            assert await _process_external(ext_id, client) is False
        assert sent == []
        async with open_bypass_session() as db:
            row = await db.get(NotificationDelivery, ext_id)
            assert row is not None and row.status == "DEAD"

        # WS：停用账号后广播前复验必须阻断。
        published: list[int] = []

        async def _record(user_id: int, _payload: dict[str, Any]) -> None:
            published.append(user_id)

        monkeypatch.setattr(dispatcher.event_bus, "publish_notification", _record)
        await dispatcher.publish_realtime_deliveries([ws_id])
        assert published == []
        async with open_bypass_session() as db:
            row = await db.get(NotificationDelivery, ws_id)
            assert row is not None and row.status == "DEAD"
            # 恢复账号并撤销项目成员关系：外部重试仍必须阻断（实时 RBAC）。
            user_row = await db.get(SysUser, uid)
            assert user_row is not None
            user_row.status = "ACTIVE"
            await db.execute(
                delete(ProjectMember).where(ProjectMember.user_id == uid)
            )
            await db.execute(
                delete(sys_user_role).where(sys_user_role.c.user_id == uid)
            )
            delivery = await db.get(NotificationDelivery, ext_id)
            assert delivery is not None
            delivery.status = "FAILED"
            delivery.next_retry_at = datetime.now()
            await db.commit()
        monkeypatch.setattr(dispatcher, "get_notification_channel", lambda _t: RecordingChannel())
        async with httpx.AsyncClient() as client:
            assert await _process_external(ext_id, client) is False
        assert sent == []
    finally:
        await _cleanup([uid], [eid])


async def test_outbox_concurrent_claim_sends_once(monkeypatch) -> None:
    import asyncio

    import agent_eval.services.notifications.dispatcher as dispatcher
    from agent_eval.services.notifications.channels.base import ChannelSendResult

    sent: list[int] = []

    class SlowChannel:
        channel_type = "GENERIC_WEBHOOK"
        display_name = "慢通道"
        config_schema: ClassVar[dict[str, Any]] = {"type": "object", "properties": {}}

        def validate_config(self, config: dict[str, Any]) -> dict[str, Any]:
            return dict(config)

        async def send(self, ctx: ChannelSendContext) -> ChannelSendResult:
            sent.append(ctx.recipient_user_id)
            await asyncio.sleep(0.2)
            return ChannelSendResult(ok=True)

    async with open_bypass_session() as db:
        await sync_auth_seed(db)
        project = await _project(db)
        user = await _make_user(db)
        channel = NotificationChannel(
            user_id=user.id,
            name="慢通道",
            channel_type="GENERIC_WEBHOOK",
            is_active=True,
            config_json={"url": "https://example.com/hook"},
        )
        db.add(channel)
        await db.flush()
        event = NotificationEvent(
            event_uid=f"evt_{uuid.uuid4().hex}",
            event_type="task.failed",
            category="TASK",
            level="error",
            project_id=project.id,
            title="并发",
            message="并发",
            agent_hint_json={},
            dispatch_status="DISPATCHED",
        )
        db.add(event)
        await db.flush()
        delivery = NotificationDelivery(
            event_id=event.id,
            user_id=user.id,
            delivery_kind="EXTERNAL",
            channel_id=channel.id,
            status="PENDING",
            next_retry_at=datetime.now(),
        )
        db.add(delivery)
        await db.commit()
        uid, eid = user.id, event.id

    try:
        monkeypatch.setattr(dispatcher, "get_notification_channel", lambda _t: SlowChannel())
        results = await asyncio.gather(
            dispatcher.run_outbox_once(limit=10),
            dispatcher.run_outbox_once(limit=10),
        )
        assert sum(results) == 1
        assert len(sent) == 1
    finally:
        await _cleanup([uid], [eid])


async def test_dispatch_pending_events_claims_atomically(monkeypatch) -> None:
    """P1-08：两个并发 dispatch 只能展开同一 PENDING 事件一次。"""
    import asyncio

    import agent_eval.services.notifications.matcher as matcher
    from agent_eval.services.notifications.dispatcher import dispatch_pending_events

    async with open_bypass_session() as db:
        await sync_auth_seed(db)
        project = await _project(db)
        user = await _make_user(db)
        event = NotificationEvent(
            event_uid=f"evt_{uuid.uuid4().hex}",
            event_type="task.failed",
            category="TASK",
            level="error",
            project_id=project.id,
            title="并发展开",
            message="并发展开",
            agent_hint_json={},
            dispatch_status="PENDING",
        )
        db.add(event)
        await db.commit()
        uid, eid = user.id, event.id

    calls = 0

    async def fake_match(db, target, defn, **_kwargs):
        nonlocal calls
        if int(target.id) != int(eid):
            target.dispatch_status = "DISPATCHED"
            return []
        calls += 1
        await asyncio.sleep(0.3)
        delivery = NotificationDelivery(
            event_id=target.id, user_id=uid, delivery_kind="INBOX", status="SENT"
        )
        db.add(delivery)
        target.dispatch_status = "DISPATCHED"
        await db.flush()
        return [delivery]

    try:
        monkeypatch.setattr(matcher, "match_event", fake_match)
        await asyncio.gather(
            dispatch_pending_events(limit=10),
            dispatch_pending_events(limit=10),
        )
        assert calls == 1
        async with open_bypass_session() as db:
            count = await db.scalar(
                select(func.count(NotificationDelivery.id)).where(
                    NotificationDelivery.event_id == eid
                )
            )
        assert count == 1
    finally:
        await _cleanup([uid], [eid])


async def test_realtime_publish_failure_retried_by_sweep(monkeypatch) -> None:
    """P2-07：WEBSOCKET 首次发布抛错后进入退避，sweep 到期重推成功。"""
    import agent_eval.services.notifications.dispatcher as dispatcher

    async with open_bypass_session() as db:
        await sync_auth_seed(db)
        project = await _project(db)
        user = await _make_user(db)
        db.add(
            NotificationPreference(
                user_id=user.id, inbox_enabled=True, websocket_enabled=True
            )
        )
        event = NotificationEvent(
            event_uid=f"evt_{uuid.uuid4().hex}",
            event_type="task.failed",
            category="TASK",
            level="error",
            project_id=project.id,
            owner_user_id=user.id,
            title="实时补偿",
            message="实时补偿",
            agent_hint_json={},
            dispatch_status="DISPATCHED",
        )
        db.add(event)
        await db.flush()
        delivery = NotificationDelivery(
            event_id=event.id,
            user_id=user.id,
            delivery_kind="WEBSOCKET",
            status="PENDING",
        )
        db.add(delivery)
        await db.commit()
        uid, eid, ws_id = user.id, event.id, delivery.id

    attempts: list[int] = []

    async def flaky_publish(user_id: int, _payload: dict[str, Any]) -> None:
        attempts.append(int(user_id))
        if len(attempts) == 1:
            raise RuntimeError("event bus unavailable")

    try:
        monkeypatch.setattr(dispatcher.event_bus, "publish_notification", flaky_publish)
        assert await dispatcher.publish_realtime_deliveries([ws_id]) == 0
        async with open_bypass_session() as db:
            row = await db.get(NotificationDelivery, ws_id)
            assert row is not None
            assert row.status == "FAILED"
            assert int(row.attempts) == 1
            assert row.next_retry_at is not None
            # 仅把本用例目标提前到已到期，不依赖“比历史存量更早”的脆弱假设。
            row.next_retry_at = datetime.now() - timedelta(seconds=1)
            await db.commit()
        assert (
            await dispatcher.sweep_realtime_deliveries(
                limit=10, delivery_ids=[ws_id]
            )
            >= 1
        )
        assert len(attempts) >= 2
        async with open_bypass_session() as db:
            row = await db.get(NotificationDelivery, ws_id)
            assert row is not None and row.status == "SENT"
            assert int(row.attempts) == 2
    finally:
        await _cleanup([uid], [eid])


async def test_realtime_publish_atomic_claim_allows_single_publisher(monkeypatch) -> None:
    """P3-2：同一 PENDING 实时投递被并发发布时只广播一次。"""
    import asyncio

    import agent_eval.services.notifications.dispatcher as dispatcher

    async with open_bypass_session() as db:
        await sync_auth_seed(db)
        project = await _project(db)
        user = await _make_user(db)
        db.add(
            NotificationPreference(
                user_id=user.id, inbox_enabled=True, websocket_enabled=True
            )
        )
        event = NotificationEvent(
            event_uid=f"evt_{uuid.uuid4().hex}",
            event_type="task.failed",
            category="TASK",
            level="error",
            project_id=project.id,
            owner_user_id=user.id,
            title="原子认领",
            message="原子认领",
            agent_hint_json={},
            dispatch_status="DISPATCHED",
        )
        db.add(event)
        await db.flush()
        delivery = NotificationDelivery(
            event_id=event.id,
            user_id=user.id,
            delivery_kind="WEBSOCKET",
            status="PENDING",
        )
        db.add(delivery)
        await db.commit()
        uid, eid, ws_id = user.id, event.id, delivery.id

    published: list[int] = []

    async def slower_publish(_user_id: int, payload: dict[str, Any]) -> None:
        await asyncio.sleep(0.05)
        published.append(int(payload["data"]["delivery_id"]))

    try:
        monkeypatch.setattr(
            dispatcher.event_bus, "publish_notification", slower_publish
        )
        results = await asyncio.gather(
            dispatcher.publish_realtime_deliveries([ws_id]),
            dispatcher.publish_realtime_deliveries([ws_id]),
        )
        assert sum(results) == 1
        assert published == [ws_id]
        async with open_bypass_session() as db:
            row = await db.get(NotificationDelivery, ws_id)
            assert row is not None and row.status == "SENT"
    finally:
        await _cleanup([uid], [eid])


async def test_outbox_lock_renewal_loss_stops_and_requeues(monkeypatch) -> None:
    """P3-1：外部投递循环续租失败时立即停止并把已认领记录回退为 FAILED。"""
    import agent_eval.services.notifications.dispatcher as dispatcher

    async with open_bypass_session() as db:
        await sync_auth_seed(db)
        project = await _project(db)
        user = await _make_user(db)
        channel = NotificationChannel(
            user_id=user.id,
            name="续租通道",
            channel_type="GENERIC_WEBHOOK",
            is_active=True,
            config_json={"url": "https://example.com/hook"},
        )
        db.add(channel)
        await db.flush()
        event = NotificationEvent(
            event_uid=f"evt_{uuid.uuid4().hex}",
            event_type="task.failed",
            category="TASK",
            level="error",
            project_id=project.id,
            title="续租",
            message="续租",
            agent_hint_json={},
            dispatch_status="DISPATCHED",
        )
        db.add(event)
        await db.flush()
        delivery = NotificationDelivery(
            event_id=event.id,
            user_id=user.id,
            delivery_kind="EXTERNAL",
            channel_id=channel.id,
            status="FAILED",
            next_retry_at=datetime.now(),
        )
        db.add(delivery)
        await db.commit()
        uid, eid, ext_id = user.id, event.id, delivery.id

    renew_calls: list[int] = []

    async def deny_renew() -> bool:
        renew_calls.append(1)
        return False

    try:
        sent = await dispatcher.run_outbox_once(limit=10, renew=deny_renew)
        assert sent == 0
        assert renew_calls == [1]
        async with open_bypass_session() as db:
            row = await db.get(NotificationDelivery, ext_id)
            assert row is not None
            assert row.status == "FAILED"
            assert row.next_retry_at is not None
    finally:
        await _cleanup([uid], [eid])


async def test_explicit_disable_suppresses_default_per_user() -> None:
    async with open_bypass_session() as db:
        await sync_auth_seed(db)
        project = await _project(db)
        user = await _make_user(db)
        db.add(
            NotificationSubscription(
                user_id=user.id,
                target_kind="INBOX",
                event_type="task.*",
                enabled=False,
                scope_type="ALL_ACCESSIBLE",
            )
        )
        db.add(
            NotificationSubscription(
                user_id=user.id,
                target_kind="WEBSOCKET",
                event_type="task.*",
                enabled=False,
                scope_type="ALL_ACCESSIBLE",
            )
        )
        await db.commit()
        uid, pid = user.id, project.id
    event_ids: list[int] = []
    try:
        event_id = await emit_notification_event("task.completed", project_id=pid)
        assert event_id is not None
        event_ids.append(event_id)
        assert await _delivery_kinds(uid, event_id) == set()
    finally:
        await _cleanup([uid], event_ids)


async def test_security_event_payload_masks_raw_ip() -> None:
    """N-06：安全事件通知载荷只保留脱敏网段 / 短哈希，不落原始 IP。"""
    from agent_eval.services.auth.service import _sanitize_notification_payload

    payload = _sanitize_notification_payload(
        {"reason": "login_failed_lock", "ip": "10.20.30.40"}
    )
    assert payload is not None
    assert "ip" not in payload
    assert payload["ip_masked"] == "10.20.30.*"
    assert len(payload["ip_hash"]) == 12
    assert "10.20.30.40" not in str(payload)

    ipv6 = _sanitize_notification_payload({"ip": "2001:db8::1"})
    assert ipv6 is not None and ipv6["ip_masked"].endswith(":*")


def test_recipient_config_decrypts_encrypted_fields() -> None:
    from agent_eval.core.crypto import encrypt_value

    config = recipient_config(
        {
            "url": "https://example.com/hook",
            "signing_secret_encrypted": encrypt_value("secret"),
        }
    )
    assert config["signing_secret"] == "secret"
    assert config["url"] == "https://example.com/hook"


# --------------------------------------------------------------------------- #
# 7. REST API：偏好 / 通道加密回显 / 订阅矩阵 / 目录 / 投递记录
# --------------------------------------------------------------------------- #
async def test_matrix_upsert_replace_false_concurrent_is_idempotent() -> None:
    """N-09：并发 replace=false 提交同一订阅单元不得 500，最终只保留 1 行。"""
    import asyncio

    from agent_eval.main import app

    async with open_bypass_session() as db:
        await sync_auth_seed(db)
        user = await _make_user(db)
        await db.commit()
        uid, username = user.id, user.username

    row = {
        "target_kind": "INBOX",
        "event_type": "task.failed",
        "enabled": True,
        "scope_type": "ALL_ACCESSIBLE",
        "condition_config": {"pass_rate_below": 90},
    }
    try:
        async with app.router.lifespan_context(app):
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(
                transport=transport, base_url="http://test/api/v1"
            ) as client:
                login = await client.post(
                    "/auth/login", json={"username": username, "password": PASSWORD}
                )
                assert login.status_code == 200, login.text
                headers = {"Authorization": f"Bearer {login.json()['access_token']}"}
                responses = await asyncio.gather(
                    client.put(
                        "/notifications/subscriptions/matrix",
                        headers=headers,
                        json={"replace": False, "rows": [row]},
                    ),
                    client.put(
                        "/notifications/subscriptions/matrix",
                        headers=headers,
                        json={"replace": False, "rows": [row]},
                    ),
                )
                assert [item.status_code for item in responses] == [200, 200]
        async with open_bypass_session() as db:
            count = await db.scalar(
                select(func.count(NotificationSubscription.id)).where(
                    NotificationSubscription.user_id == uid,
                    NotificationSubscription.target_kind == "INBOX",
                    NotificationSubscription.event_type == "task.failed",
                )
            )
        assert count == 1
    finally:
        await _cleanup([uid], [])


async def test_matrix_upsert_replace_true_concurrent_is_safe() -> None:
    """P3-4：并发 replace=true 全量保存不因 uq_notif_sub_cell 触发 500。"""
    import asyncio

    from agent_eval.main import app

    async with open_bypass_session() as db:
        await sync_auth_seed(db)
        user = await _make_user(db)
        await db.commit()
        uid, username = user.id, user.username

    rows = [
        {
            "target_kind": "INBOX",
            "event_type": "task.failed",
            "enabled": True,
            "scope_type": "ALL_ACCESSIBLE",
        },
        {
            "target_kind": "WEBSOCKET",
            "event_type": "task.completed",
            "enabled": True,
            "scope_type": "ALL_ACCESSIBLE",
        },
    ]
    try:
        async with app.router.lifespan_context(app):
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(
                transport=transport, base_url="http://test/api/v1"
            ) as client:
                login = await client.post(
                    "/auth/login", json={"username": username, "password": PASSWORD}
                )
                assert login.status_code == 200, login.text
                headers = {"Authorization": f"Bearer {login.json()['access_token']}"}
                responses = await asyncio.gather(
                    client.put(
                        "/notifications/subscriptions/matrix",
                        headers=headers,
                        json={"replace": True, "rows": rows},
                    ),
                    client.put(
                        "/notifications/subscriptions/matrix",
                        headers=headers,
                        json={"replace": True, "rows": rows},
                    ),
                )
                assert [item.status_code for item in responses] == [200, 200]
        async with open_bypass_session() as db:
            count = await db.scalar(
                select(func.count(NotificationSubscription.id)).where(
                    NotificationSubscription.user_id == uid
                )
            )
        assert count == len(rows)
    finally:
        await _cleanup([uid], [])


async def test_matrix_upsert_invalid_scope_reference_returns_422() -> None:
    """P3-5：不存在的 domain_id 返回明确 422，而不是被唯一键幂等逻辑吞掉。"""
    from agent_eval.main import app

    async with open_bypass_session() as db:
        await sync_auth_seed(db)
        user = await _make_user(db)
        await db.commit()
        uid, username = user.id, user.username
    try:
        async with app.router.lifespan_context(app):
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(
                transport=transport, base_url="http://test/api/v1"
            ) as client:
                login = await client.post(
                    "/auth/login", json={"username": username, "password": PASSWORD}
                )
                assert login.status_code == 200, login.text
                headers = {"Authorization": f"Bearer {login.json()['access_token']}"}
                response = await client.put(
                    "/notifications/subscriptions/matrix",
                    headers=headers,
                    json={
                        "replace": False,
                        "rows": [
                            {
                                "target_kind": "INBOX",
                                "event_type": "task.failed",
                                "scope_type": "DOMAIN",
                                "domain_id": 2_000_000_000,
                            }
                        ],
                    },
                )
                assert response.status_code == 422, response.text
                assert "业务域不存在" in response.text
    finally:
        await _cleanup([uid], [])


async def test_environment_publish_notification_failure_is_non_blocking(
    monkeypatch,
) -> None:
    """P2：统一审批提交通知埋点异常绝不影响 ENV_SHARE 主流程。"""
    from agent_eval.core.context import CurrentUser, ProjectInfo
    from agent_eval.models.approval import ApprovalRequest
    from agent_eval.models.environment import Environment
    from agent_eval.services.approvals import ApprovalService

    async def boom_emit(*_args: Any, **_kwargs: Any) -> None:
        raise RuntimeError("notification subsystem down")

    monkeypatch.setattr(
        "agent_eval.services.notifications.emitter.emit_notification_event",
        boom_emit,
    )
    suffix = uuid.uuid4().hex[:8]
    async with open_bypass_session() as db:
        project = await _project(db)
        owner = await _make_user(db, project_role="PROJECT_RUNNER")
        env = Environment(
            code=f"NOTIF-ENV-{suffix}",
            name="通知失败环境",
            base_url="https://example.com",
            project_id=project.id,
            visibility="PERSONAL",
            owner_user_id=owner.id,
        )
        db.add(env)
        await db.commit()
        env_id = int(env.id)
        owner_id = int(owner.id)
        owner_username = owner.username
        project_info = ProjectInfo(
            id=int(project.id),
            code=project.code,
            stage=project.stage,
            domain_id=int(project.domain_id),
        )
    user = CurrentUser(
        id=owner_id,
        username=owner_username,
        display_name=owner_username,
        roles=frozenset({"PROJECT_RUNNER"}),
        permissions=frozenset(),
        is_admin=False,
    )
    try:
        # 通知子系统异常时，审批单仍应成功落库并保持 PENDING。
        rows = await ApprovalService().submit(
            kind="ENV_SHARE_IN_PROJECT",
            payload={"env_id": env_id},
            user=user,
            project=project_info,
        )
        assert rows and rows[0].status == "PENDING"
        assert rows[0].resource_id == env_id
    finally:
        async with open_bypass_session() as db:
            await db.execute(
                delete(ApprovalRequest).where(
                    ApprovalRequest.resource_id == env_id,
                    ApprovalRequest.kind == "ENV_SHARE_IN_PROJECT",
                )
            )
            await db.execute(delete(Environment).where(Environment.id == env_id))
            await db.execute(
                delete(ProjectMember).where(ProjectMember.user_id == owner_id)
            )
            await db.execute(
                sys_user_role.delete().where(sys_user_role.c.user_id == owner_id)
            )
            await db.execute(delete(SysUser).where(SysUser.id == owner_id))
            await db.commit()


async def test_notification_rest_api_personal_center_flow(monkeypatch) -> None:
    import httpx

    import agent_eval.api.v1.notifications as notifications_api
    from agent_eval.main import app

    async def _allow_url(*_args, **_kwargs) -> None:
        return None

    monkeypatch.setattr(notifications_api, "assert_url_allowed", _allow_url)

    async with open_bypass_session() as db:
        await sync_auth_seed(db)
        user = await _make_user(db)
        await db.commit()
        uid, username = user.id, user.username
    channel_id: int | None = None
    try:
        async with app.router.lifespan_context(app):
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(
                transport=transport, base_url="http://test/api/v1"
            ) as client:
                login = await client.post(
                    "/auth/login", json={"username": username, "password": PASSWORD}
                )
                assert login.status_code == 200, login.text
                headers = {"Authorization": f"Bearer {login.json()['access_token']}"}

                inbox = await client.get("/notifications", headers=headers)
                assert inbox.status_code == 200, inbox.text
                assert inbox.json()["items"] == []
                assert inbox.json()["unread_count"] == 0

                prefs = await client.put(
                    "/notifications/preferences",
                    headers=headers,
                    json={
                        "inbox_enabled": True,
                        "websocket_enabled": False,
                        "external_push_enabled": True,
                        "quiet_hours": {"start": "22:00", "end": "08:00"},
                    },
                )
                assert prefs.status_code == 200, prefs.text
                assert prefs.json()["websocket_enabled"] is False

                created = await client.post(
                    "/notifications/channels",
                    headers=headers,
                    json={
                        "name": "测试小助手",
                        "channel_type": "GENERIC_WEBHOOK",
                        "is_active": True,
                        "config": {
                            "url": "https://example.com/hook",
                            "signing_secret": "s3cr3t",
                        },
                    },
                )
                assert created.status_code == 201, created.text
                body = created.json()
                channel_id = body["id"]
                assert body["config"]["signing_secret"] == "***"
                assert body["config"]["url"] == "https://example.com/hook"

                updated = await client.patch(
                    f"/notifications/channels/{channel_id}",
                    headers=headers,
                    json={"config": {"signing_secret": "***", "method": "PUT"}},
                )
                assert updated.status_code == 200, updated.text
                assert updated.json()["config"]["signing_secret"] == "***"
                assert updated.json()["config"]["method"] == "PUT"

                matrix = await client.put(
                    "/notifications/subscriptions/matrix",
                    headers=headers,
                    json={
                        "replace": True,
                        "rows": [
                            {
                                "target_kind": "INBOX",
                                "event_type": "task.*",
                                "enabled": True,
                                "scope_type": "ALL_ACCESSIBLE",
                            },
                            {
                                "target_kind": "CHANNEL",
                                "channel_id": channel_id,
                                "event_type": "task.failed",
                                "enabled": True,
                                "scope_type": "ALL_ACCESSIBLE",
                                "condition_config": {"pass_rate_below": 95},
                            },
                        ],
                    },
                )
                assert matrix.status_code == 200, matrix.text
                assert len(matrix.json()) == 2

                subs = await client.get("/notifications/subscriptions", headers=headers)
                assert subs.status_code == 200
                assert len(subs.json()) == 2

                catalog = await client.get("/notifications/catalog", headers=headers)
                assert catalog.status_code == 200
                assert catalog.json()["groups"]
                assert any(
                    item["channel_type"] == "GENERIC_WEBHOOK"
                    for item in catalog.json()["channels"]
                )

                deliveries = await client.get(
                    "/notifications/deliveries", headers=headers
                )
                assert deliveries.status_code == 200
                assert deliveries.json()["total"] == 0
    finally:
        if channel_id is not None:
            async with open_bypass_session() as db:
                await db.execute(
                    delete(NotificationChannel).where(NotificationChannel.id == channel_id)
                )
                await db.commit()
        await _cleanup([uid], [])


async def test_notification_inbox_page_pagination() -> None:
    """收件箱按页码分页：total 稳定、页间不重叠、since_id 增量语义保持升序。"""
    from agent_eval.main import app

    async with open_bypass_session() as db:
        await sync_auth_seed(db)
        user = await _make_user(db)
        project = await _project(db)
        event_ids: list[int] = []
        for index in range(5):
            event = NotificationEvent(
                event_uid=f"evt_{uuid.uuid4().hex}",
                event_type="task.completed",
                category="TASK",
                level="info",
                project_id=project.id,
                title=f"分页通知 {index}",
                message="分页测试",
                resource_type="batch_task",
                resource_id=str(index),
                dispatch_status="DISPATCHED",
            )
            db.add(event)
            await db.flush()
            db.add(
                NotificationDelivery(
                    event_id=event.id,
                    user_id=user.id,
                    delivery_kind="INBOX",
                    status="SENT",
                )
            )
            event_ids.append(event.id)
        await db.commit()
        uid, username = user.id, user.username
    try:
        async with app.router.lifespan_context(app):
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(
                transport=transport, base_url="http://test/api/v1"
            ) as client:
                login = await client.post(
                    "/auth/login", json={"username": username, "password": PASSWORD}
                )
                assert login.status_code == 200, login.text
                headers = {"Authorization": f"Bearer {login.json()['access_token']}"}

                first = await client.get(
                    "/notifications", headers=headers, params={"page": 1, "page_size": 2}
                )
                assert first.status_code == 200, first.text
                body = first.json()
                assert body["total"] == 5
                assert body["page"] == 1
                assert body["page_size"] == 2
                first_ids = [item["id"] for item in body["items"]]
                assert len(first_ids) == 2

                second = await client.get(
                    "/notifications", headers=headers, params={"page": 2, "page_size": 2}
                )
                assert second.status_code == 200, second.text
                second_ids = [item["id"] for item in second.json()["items"]]
                assert len(second_ids) == 2
                assert set(first_ids).isdisjoint(second_ids)

                third = await client.get(
                    "/notifications", headers=headers, params={"page": 3, "page_size": 2}
                )
                assert third.status_code == 200, third.text
                assert len(third.json()["items"]) == 1

                # since_id 仍为增量补推：忽略 page，按 id 升序返回未读。
                incremental = await client.get(
                    "/notifications",
                    headers=headers,
                    params={"since_id": 0, "page": 2, "limit": 3},
                )
                assert incremental.status_code == 200, incremental.text
                incremental_body = incremental.json()
                assert incremental_body["page"] == 1
                assert incremental_body["page_size"] == 3
                incremental_ids = [item["id"] for item in incremental_body["items"]]
                assert incremental_ids == sorted(incremental_ids)
    finally:
        await _cleanup([uid], event_ids)


# --------------------------------------------------------------------------- #
# R2-WP04：通知未读过滤口径（A43）与 WS 补推游标/截断协议（A44/D13）
# --------------------------------------------------------------------------- #
async def test_r2_a43_inbox_unread_count_reuses_project_and_category_filters() -> None:
    from agent_eval.main import app

    async with open_bypass_session() as db:
        await sync_auth_seed(db)
        user = await _make_user(db)
        project = await _project(db)
        other_project = (
            await db.execute(
                select(Project).where(Project.id != project.id).limit(1)
            )
        ).scalar_one()
        event_ids: list[int] = []
        specs = [
            (project.id, "TASK", 2),
            (other_project.id, "ALERT", 1),
        ]
        for proj_id, category, count in specs:
            for index in range(count):
                event = NotificationEvent(
                    event_uid=f"evt_{uuid.uuid4().hex}",
                    event_type="task.completed" if category == "TASK" else "quality.alert",
                    category=category,
                    level="info",
                    project_id=proj_id,
                    title=f"未读过滤 {category} {index}",
                    message="过滤测试",
                    dispatch_status="DISPATCHED",
                )
                db.add(event)
                await db.flush()
                db.add(
                    NotificationDelivery(
                        event_id=event.id,
                        user_id=user.id,
                        delivery_kind="INBOX",
                        status="SENT",
                    )
                )
                event_ids.append(event.id)
        await db.commit()
        uid, username = int(user.id), user.username
        dev_id, other_id = int(project.id), int(other_project.id)
    try:
        async with app.router.lifespan_context(app):
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(
                transport=transport, base_url="http://test/api/v1"
            ) as client:
                login = await client.post(
                    "/auth/login", json={"username": username, "password": PASSWORD}
                )
                assert login.status_code == 200, login.text
                headers = {"Authorization": f"Bearer {login.json()['access_token']}"}

                async def inbox(params: dict[str, Any]) -> dict[str, Any]:
                    response = await client.get(
                        "/notifications", headers=headers, params=params
                    )
                    assert response.status_code == 200, response.text
                    return response.json()

                all_rows = await inbox({})
                assert all_rows["total"] == 3
                assert all_rows["unread_count"] == 3
                dev_rows = await inbox({"project_id": dev_id})
                assert dev_rows["total"] == 2
                assert dev_rows["unread_count"] == 2
                other_rows = await inbox({"project_id": other_id})
                assert other_rows["total"] == 1
                assert other_rows["unread_count"] == 1
                alert_rows = await inbox({"category": "ALERT"})
                assert alert_rows["total"] == 1
                assert alert_rows["unread_count"] == 1
                empty_rows = await inbox({"project_id": dev_id, "category": "ALERT"})
                assert empty_rows["total"] == 0
                assert empty_rows["unread_count"] == 0
    finally:
        await _cleanup([uid], event_ids)


async def test_r2_a44_d13_ws_replay_latest_200_and_truncated_metadata() -> None:
    from agent_eval.api.v1.ws import (
        _notification_initial_frames,
        _notification_initial_replay,
    )

    async with open_bypass_session() as db:
        await sync_auth_seed(db)
        user = await _make_user(db)
        project = await _project(db)
        event_ids: list[int] = []
        delivery_ids: list[int] = []
        for index in range(205):
            event = NotificationEvent(
                event_uid=f"evt_{uuid.uuid4().hex}",
                event_type="task.failed",
                category="TASK",
                level="error",
                project_id=project.id,
                title=f"补推 {index}",
                message="补推测试",
                agent_hint_json={},
                dispatch_status="DISPATCHED",
            )
            db.add(event)
            await db.flush()
            delivery = NotificationDelivery(
                event_id=event.id,
                user_id=user.id,
                delivery_kind="INBOX",
                status="SENT",
            )
            db.add(delivery)
            await db.flush()
            event_ids.append(event.id)
            delivery_ids.append(int(delivery.id))
        await db.commit()
        uid = int(user.id)
    try:
        since_id = min(delivery_ids) - 1
        replay = await _notification_initial_replay(uid, since_id)
        frames = replay["frames"]
        assert replay["unread"] == 205
        assert replay["replay_truncated"] is True
        assert replay["missed_count"] == 5
        assert len(frames) == 200
        assert all(frame["type"] == "notification.created" for frame in frames)
        cursor_ids = [frame["data"]["inbox_delivery_id"] for frame in frames]
        assert cursor_ids == sorted(cursor_ids)
        # 应取 id > since_id 的最新 200 条（即跳过最旧 5 条）
        assert cursor_ids == sorted(delivery_ids)[5:]
        assert all(
            frame["data"]["delivery_id"] == frame["data"]["inbox_delivery_id"]
            for frame in frames
        )
        legacy_frames, unread = await _notification_initial_frames(uid, since_id)
        assert len(legacy_frames) == 200
        assert unread == 205
    finally:
        await _cleanup([uid], event_ids)
