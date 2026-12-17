"""深度审计 Batch B · WP-04 回归（AUDIT-028~036 / 039 / 040 / 041 / 046 / 049 / 050 / 051 / 058）。

- AUDIT-028：外部 Outbox 发送 / 重试前复验 external_push_enabled（关闭 → DEAD）与免打扰
  （顺延至结束后重试且不外发）；update_preferences 关闭总开关时同事务把 PENDING/FAILED 外部投递置 DEAD。
- AUDIT-029：WS ack / REST mark_read 传入 WEBSOCKET 投递行 id 时按同事件映射到 INBOX 行，
  unread_count 真实递减；WS 帧附带 inbox_delivery_id。
- AUDIT-030：MCP Origin 守卫放行合法 Origin 的 OPTIONS /mcp 预检（200 + CORS 头），
  非法 Origin 仍 403，POST /mcp 无鉴权仍 401。
- AUDIT-031：reset_password / delete_role / 所有 delete 动作 / reject / request_changes / stop_plan
  均为两阶段 confirm_token：无 token 绝不落库并返回 confirm_token，携带 token 后才执行。
- AUDIT-036：注册响应返回 PLATFORM_MEMBER 的真实权限集。
- AUDIT-039：is_secret_key 精确放行 max_tokens / cookies_template 等业务键；cookies_template
  字面量值仍脱敏。
- AUDIT-040：成员角色变更审批通过后 bump_epoch 并同步令牌资格。
- AUDIT-041：角色写接口响应真实计算 can_manage / grantable。
- AUDIT-046 / 049 / 050 / 051：导入 case_tier 按阶段推导、敏感头掩码复用统一脱敏器、
  cookies_template 缺失变量严格报错、阶段 B 解密失败不无限循环。
- AUDIT-058：锁定单项目的 PROJECT PAT 读取通知时强制追加 project_id 过滤。
"""

from __future__ import annotations

import uuid
from datetime import datetime
from io import BytesIO
from types import SimpleNamespace
from typing import Any, ClassVar

import httpx
import pytest
from sqlalchemy import delete, select, text
from test_arch007_mcp import FakeClient
from test_notification_subscriptions import (
    PASSWORD,
    _make_user,
    _project,
)
from test_notification_subscriptions import (
    _cleanup as _cleanup_notification_user,
)

from agent_eval.core.config import settings
from agent_eval.core.context import CurrentUser, mcp_actor_id_var, user_context
from agent_eval.db.base import now
from agent_eval.db.session import SessionLocal, open_bypass_session
from agent_eval.mcp.tools import admin as admin_tools
from agent_eval.mcp.tools import approvals as approval_tools
from agent_eval.mcp.tools import infra as infra_tools
from agent_eval.mcp.tools import ops as ops_tools
from agent_eval.mcp.tools import tasks as task_tools
from agent_eval.models.enums import ExecutionStatus
from agent_eval.models.execution import ExecutionRecord
from agent_eval.models.notification import (
    NotificationChannel,
    NotificationDelivery,
    NotificationEvent,
    NotificationPreference,
)
from agent_eval.models.test_case import TestCase
from agent_eval.models.user import SysRole, SysUser
from agent_eval.services.approvals.handlers.base import is_secret_key, redact_payload
from agent_eval.services.notifications import dispatcher
from agent_eval.services.notifications.channels.base import (
    ChannelSendContext,
    ChannelSendResult,
)
from agent_eval.services.notifications.matcher import quiet_hours_end
from agent_eval.services.telemetry import scheduler as telemetry_scheduler

pytestmark = pytest.mark.asyncio


async def _db_ready() -> bool:
    try:
        async with SessionLocal() as db:
            await db.execute(text("SELECT 1"))
        return True
    except Exception:
        return False


async def _make_case(prefix: str = "AUDIT-B") -> int:
    marker = uuid.uuid4().hex[:8]
    async with SessionLocal() as db:
        case = TestCase(
            code=f"{prefix}-{marker}",
            name="Batch B 审计回归用例",
            case_type="SINGLE",
            status="ACTIVE",
            priority="P1",
            query="本月账单是多少",
            tags=[],
            request_variables={},
            judge_model_ids=[],
            current_version=1,
            dedupe_hash=f"{prefix.lower()}-{marker}",
        )
        db.add(case)
        await db.commit()
        return int(case.id)


async def _drop_cases(case_ids: list[int]) -> None:
    async with open_bypass_session() as db:
        if case_ids:
            await db.execute(delete(TestCase).where(TestCase.id.in_(case_ids)))
        await db.commit()


async def _drop_executions(ids: list[int]) -> None:
    async with open_bypass_session() as db:
        if ids:
            await db.execute(delete(ExecutionRecord).where(ExecutionRecord.id.in_(ids)))
        await db.commit()


def _admin(*permissions: str) -> CurrentUser:
    perms = frozenset(permissions or {"case:import", "case:create"})
    return CurrentUser(
        id=1,
        username="admin",
        display_name="admin",
        roles=frozenset({"SYSTEM_ADMIN"}),
        permissions=perms,
        platform_permissions=perms,
        is_admin=True,
    )


class RecordingChannel:
    """记录外部发送调用的假通道插件。"""

    channel_type = "GENERIC_WEBHOOK"
    display_name = "记录通道"
    config_schema: ClassVar[dict[str, Any]] = {"type": "object", "properties": {}}

    sent: ClassVar[list[int]] = []

    def validate_config(self, config: dict[str, Any]) -> dict[str, Any]:
        return dict(config)

    async def send(self, ctx: ChannelSendContext) -> ChannelSendResult:
        RecordingChannel.sent.append(ctx.recipient_user_id)
        return ChannelSendResult(ok=True)


async def _make_outbox_delivery(
    *, external_push_enabled: bool = True, quiet_hours: dict[str, Any] | None = None
) -> dict[str, int]:
    """创建 user + channel + event + 一条 FAILED 待重试的 EXTERNAL 投递。"""
    from agent_eval.services.auth.seed import sync_auth_seed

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
        db.add(
            NotificationPreference(
                user_id=user.id,
                inbox_enabled=True,
                websocket_enabled=True,
                external_push_enabled=external_push_enabled,
                quiet_hours=quiet_hours,
            )
        )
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
        db.add(external)
        await db.commit()
        return {"user_id": int(user.id), "event_id": int(event.id), "delivery_id": int(external.id)}


# --------------------------------------------------------------------------- #
# AUDIT-028
# --------------------------------------------------------------------------- #
async def test_audit028_outbox_recheck_disabled_external_push_marks_dead(monkeypatch) -> None:
    """关闭总开关后，既有 FAILED 重试被置 DEAD 且不再发起外部请求。"""
    if not await _db_ready():
        pytest.skip("PostgreSQL 不可用")
    RecordingChannel.sent = []
    ids = await _make_outbox_delivery(external_push_enabled=False)
    try:
        monkeypatch.setattr(dispatcher, "get_notification_channel", lambda _t: RecordingChannel())
        async with httpx.AsyncClient() as client:
            assert await dispatcher._process_external(ids["delivery_id"], client) is False
        assert RecordingChannel.sent == []
        async with open_bypass_session() as db:
            row = await db.get(NotificationDelivery, ids["delivery_id"])
            assert row is not None and row.status == "DEAD"
            assert "总开关" in str(row.error_message)
    finally:
        await _cleanup_notification_user([ids["user_id"]], [ids["event_id"]])


async def test_audit028_outbox_recheck_quiet_hours_defers_without_sending(monkeypatch) -> None:
    """免打扰期间重试被顺延到免打扰结束后，不外发且不消耗重试次数。"""
    if not await _db_ready():
        pytest.skip("PostgreSQL 不可用")
    RecordingChannel.sent = []
    # 构造一个必然覆盖当前时刻的免打扰窗口：start=现在-1h，end=现在+1h（按小时取整）
    current = datetime.now()
    start_hour = (current.hour - 1) % 24
    end_hour = (current.hour + 2) % 24
    ids = await _make_outbox_delivery(
        quiet_hours={"enabled": True, "start": f"{start_hour:02d}:00", "end": f"{end_hour:02d}:00"}
    )
    try:
        monkeypatch.setattr(dispatcher, "get_notification_channel", lambda _t: RecordingChannel())
        async with httpx.AsyncClient() as client:
            assert await dispatcher._process_external(ids["delivery_id"], client) is False
        assert RecordingChannel.sent == [], "免打扰期间不得外发"
        async with open_bypass_session() as db:
            row = await db.get(NotificationDelivery, ids["delivery_id"])
            assert row is not None
            assert row.status == "PENDING"
            assert row.next_retry_at is not None and row.next_retry_at > datetime.now()
            assert int(row.attempts or 0) == 0, "免打扰顺延不得消耗重试次数"
    finally:
        await _cleanup_notification_user([ids["user_id"]], [ids["event_id"]])


def test_audit028_quiet_hours_end_returns_boundary() -> None:
    from datetime import datetime as dt

    config = {"start": "22:00", "end": "08:00"}
    inside_late = quiet_hours_end(config, now=dt(2026, 12, 8, 23, 0))
    assert inside_late == dt(2026, 12, 9, 8, 0)
    inside_early = quiet_hours_end(config, now=dt(2026, 12, 8, 6, 30))
    assert inside_early == dt(2026, 12, 8, 8, 0)
    assert quiet_hours_end(config, now=dt(2026, 12, 8, 12, 0)) is None


def test_quiet_hours_end_supports_24h_and_rejects_invalid_end() -> None:
    """P2 修复：end=24:00 归一化为次日 00:00，非法小时数不得抛 ValueError。"""
    from datetime import datetime as dt

    assert quiet_hours_end(
        {"start": "22:00", "end": "24:00"}, now=dt(2026, 12, 8, 23, 0)
    ) == dt(2026, 12, 9, 0, 0)
    assert quiet_hours_end(
        {"start": "00:00", "end": "24:00"}, now=dt(2026, 12, 8, 12, 0)
    ) == dt(2026, 12, 9, 0, 0)
    assert quiet_hours_end(
        {"start": "22:00", "end": "24:30"}, now=dt(2026, 12, 8, 23, 0)
    ) is None


async def test_audit028_update_preferences_kills_pending_external_deliveries(client) -> None:
    """关闭 external_push_enabled 时同事务把 PENDING/FAILED 的 EXTERNAL 投递置 DEAD。"""
    if not await _db_ready():
        pytest.skip("PostgreSQL 不可用")
    from agent_eval.api.v1.notifications import update_preferences
    from agent_eval.schemas.notification import NotificationPreferenceUpdate

    ids = await _make_outbox_delivery(external_push_enabled=True)
    try:
        async with open_bypass_session() as db:
            pending = NotificationDelivery(
                event_id=ids["event_id"],
                user_id=ids["user_id"],
                delivery_kind="EXTERNAL",
                channel_id=(await db.get(NotificationDelivery, ids["delivery_id"])).channel_id,
                status="PENDING",
            )
            inbox = NotificationDelivery(
                event_id=ids["event_id"],
                user_id=ids["user_id"],
                delivery_kind="INBOX",
                status="SENT",
            )
            db.add_all([pending, inbox])
            await db.commit()
            pending_id = int(pending.id)

        user = await _current_user(ids["user_id"])
        # 真实请求由 get_current_user 注入 app.current_user_id；这里显式带用户上下文以满足 RLS
        with user_context(ids["user_id"]):
            async with SessionLocal() as db:
                await update_preferences(
                    NotificationPreferenceUpdate(external_push_enabled=False), db=db, user=user
                )
        async with open_bypass_session() as db:
            statuses = {
                int(row.id): str(row.status)
                for row in (
                    await db.execute(
                        select(NotificationDelivery).where(
                            NotificationDelivery.user_id == ids["user_id"]
                        )
                    )
                ).scalars()
            }
            assert statuses[ids["delivery_id"]] == "DEAD"
            assert statuses[pending_id] == "DEAD"
            # INBOX 行不受影响
            assert "SENT" in statuses.values()
    finally:
        await _cleanup_notification_user([ids["user_id"]], [ids["event_id"]])


async def _current_user(user_id: int) -> CurrentUser:
    from agent_eval.core.security import load_user_auth

    async with open_bypass_session() as db:
        user = await db.get(SysUser, user_id)
        assert user is not None
        roles, permissions = await load_user_auth(db, user_id)
        return CurrentUser(
            id=user.id,
            username=user.username,
            display_name=user.display_name,
            roles=roles,
            permissions=permissions,
            is_admin=False,
        )


@pytest.fixture(scope="module")
async def client() -> Any:
    if not await _db_ready():
        pytest.skip("PostgreSQL 不可用")
    from agent_eval.main import app

    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test/api/v1", timeout=60) as http:
            yield http


# --------------------------------------------------------------------------- #
# AUDIT-029
# --------------------------------------------------------------------------- #
async def test_audit029_ws_delivery_id_maps_to_inbox_row_on_ack_and_mark_read() -> None:
    """用 WS 帧里的 WEBSOCKET delivery_id 调 ack / REST mark_read：INBOX 行变已读、unread_count 减 1。"""
    if not await _db_ready():
        pytest.skip("PostgreSQL 不可用")
    from agent_eval.api.v1.notifications import _unread_count, mark_read
    from agent_eval.api.v1.ws import _notification_ack
    from agent_eval.services.notifications.dispatcher import (
        delivery_frame,
        resolve_inbox_delivery,
    )

    async with open_bypass_session() as db:
        await _noop_seed(db)
        user = await _make_user(db)
        event = NotificationEvent(
            event_uid=f"evt_{uuid.uuid4().hex}",
            event_type="task.completed",
            category="TASK",
            level="success",
            project_id=(await _project(db)).id,
            title="完成",
            message="完成",
            agent_hint_json={},
            dispatch_status="DISPATCHED",
        )
        db.add(event)
        await db.flush()
        inbox = NotificationDelivery(
            event_id=event.id, user_id=user.id, delivery_kind="INBOX", status="SENT"
        )
        ws = NotificationDelivery(
            event_id=event.id, user_id=user.id, delivery_kind="WEBSOCKET", status="PENDING"
        )
        db.add_all([inbox, ws])
        await db.commit()
        uid, eid, inbox_id, ws_id = int(user.id), int(event.id), int(inbox.id), int(ws.id)

        assert (await resolve_inbox_delivery(db, uid, ws_id)).id == inbox_id
        assert (await resolve_inbox_delivery(db, uid, inbox_id)).id == inbox_id
        frame = delivery_frame(ws, event, inbox_delivery_id=inbox_id)
        assert frame["data"]["delivery_id"] == ws_id
        assert frame["data"]["inbox_delivery_id"] == inbox_id
        assert delivery_frame(ws, event)["data"]["inbox_delivery_id"] is None
    eid2: int | None = None
    try:
        async with open_bypass_session() as db:
            assert await _unread_count(db, uid) == 1
        # WS ack 传入 WEBSOCKET 投递行 id
        unread = await _notification_ack(uid, ws_id)
        assert unread == 0, "ack WEBSOCKET delivery_id 后 unread_count 必须递减"
        async with open_bypass_session() as db:
            row = await db.get(NotificationDelivery, inbox_id)
            assert row is not None and row.read_at is not None

        # 再发一条新事件，用 REST mark_read 传入 WEBSOCKET id 同样映射
        async with open_bypass_session() as db:
            event2 = NotificationEvent(
                event_uid=f"evt_{uuid.uuid4().hex}",
                event_type="task.completed",
                category="TASK",
                level="success",
                project_id=(await _project(db)).id,
                title="完成2",
                message="完成2",
                agent_hint_json={},
                dispatch_status="DISPATCHED",
            )
            db.add(event2)
            await db.flush()
            inbox2 = NotificationDelivery(
                event_id=event2.id, user_id=uid, delivery_kind="INBOX", status="SENT"
            )
            ws2 = NotificationDelivery(
                event_id=event2.id, user_id=uid, delivery_kind="WEBSOCKET", status="PENDING"
            )
            db.add_all([inbox2, ws2])
            await db.commit()
            inbox2_id, ws2_id, eid2 = int(inbox2.id), int(ws2.id), int(event2.id)
        user = await _current_user(uid)
        with user_context(uid):
            async with SessionLocal() as db:
                result = await mark_read(ws2_id, db=db, user=user)
        assert result["delivery_id"] == inbox2_id
        assert result["unread_count"] == 0
        async with open_bypass_session() as db:
            row = await db.get(NotificationDelivery, inbox2_id)
            assert row is not None and row.read_at is not None
    finally:
        await _cleanup_notification_user([uid], [eid] + ([eid2] if eid2 else []))


async def _noop_seed(db: Any) -> None:
    from agent_eval.services.auth.seed import sync_auth_seed

    await sync_auth_seed(db)


async def test_audit029_realtime_frame_carries_inbox_delivery_id(monkeypatch) -> None:
    """publish_realtime_deliveries 下发帧附带 inbox_delivery_id（同事件 INBOX 行）。"""
    if not await _db_ready():
        pytest.skip("PostgreSQL 不可用")
    async with open_bypass_session() as db:
        await _noop_seed(db)
        user = await _make_user(db)
        event = NotificationEvent(
            event_uid=f"evt_{uuid.uuid4().hex}",
            event_type="task.completed",
            category="TASK",
            level="success",
            project_id=(await _project(db)).id,
            title="完成",
            message="完成",
            agent_hint_json={},
            dispatch_status="DISPATCHED",
        )
        db.add(event)
        await db.flush()
        inbox = NotificationDelivery(
            event_id=event.id, user_id=user.id, delivery_kind="INBOX", status="SENT"
        )
        ws = NotificationDelivery(
            event_id=event.id, user_id=user.id, delivery_kind="WEBSOCKET", status="PENDING"
        )
        db.add_all([inbox, ws])
        await db.commit()
        uid, eid, inbox_id, ws_id = int(user.id), int(event.id), int(inbox.id), int(ws.id)

    published: list[dict[str, Any]] = []

    async def _record(user_id: int, payload: dict[str, Any]) -> None:
        published.append(payload)

    monkeypatch.setattr(dispatcher.event_bus, "publish_notification", _record)
    try:
        await dispatcher.publish_realtime_deliveries([ws_id])
        assert published and published[0]["data"]["inbox_delivery_id"] == inbox_id
        assert published[0]["data"]["delivery_id"] == ws_id
    finally:
        await _cleanup_notification_user([uid], [eid])


# --------------------------------------------------------------------------- #
# AUDIT-030
# --------------------------------------------------------------------------- #
async def test_audit030_origin_guard_allows_options_preflight_for_allowed_origin(
    monkeypatch, client
) -> None:
    """OPTIONS /mcp：白名单 Origin → 200 + CORS 头；非法 Origin → 403；POST 无鉴权 → 401。"""
    monkeypatch.setattr(settings, "mcp_allow_dev_bypass", False)
    # client 的 base_url 带 /api/v1 前缀，/mcp 必须用绝对 URL 访问
    mcp_url = "http://test/mcp"
    preflight_headers = {
        "Origin": "http://localhost:5173",
        "Access-Control-Request-Method": "POST",
        "Access-Control-Request-Headers": "authorization,content-type",
    }
    allowed = await client.options(mcp_url, headers=preflight_headers)
    assert allowed.status_code == 200, allowed.text
    assert allowed.headers.get("access-control-allow-origin") == "http://localhost:5173"
    assert "POST" in allowed.headers.get("access-control-allow-methods", "")

    evil = await client.options(
        mcp_url, headers={**preflight_headers, "Origin": "https://evil.example"}
    )
    assert evil.status_code == 403

    unauthorized = await client.post(
        mcp_url,
        json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
        headers={
            "Origin": "http://localhost:5173",
            "Accept": "application/json, text/event-stream",
        },
    )
    assert unauthorized.status_code == 401

    # 无 Origin 的 OPTIONS 同样不再被守卫的鉴权分支拦成 401（后续由 CORS / 路由决定）
    no_origin = await client.options(
        mcp_url, headers={"Access-Control-Request-Method": "POST"}
    )
    assert no_origin.status_code != 401


# --------------------------------------------------------------------------- #
# AUDIT-031
# --------------------------------------------------------------------------- #
class _RecordingClient(FakeClient):
    """记录请求；对 GET（预览）返回快照，对 DELETE / 写操作返回 ok。"""

    def __init__(self) -> None:
        super().__init__()
        self.responses[("GET", "/users/5")] = {"id": 5, "username": "u5"}
        self.responses[("GET", "/roles/3")] = {"id": 3, "code": "R"}
        self.responses[("GET", "/environments/9")] = {"id": 9}
        self.responses[("GET", "/environments/9/usage")] = {"ref_count": 0}
        self.responses[("GET", "/models/4")] = {"id": 4}
        self.responses[("GET", "/prompts/2")] = {"id": 2}
        self.responses[("GET", "/prompts/2/usage")] = {"ref_count": 0}
        self.responses[("GET", "/telemetry-providers/6")] = {"id": 6}
        self.responses[("GET", "/calibers/7")] = {"id": 7}
        self.responses[("GET", "/data-sources/8")] = {"id": 8}
        self.responses[("GET", "/capabilities/11")] = {"id": 11}
        self.responses[("GET", "/approvals/38")] = {"id": 38}
        self.responses[("GET", "/tasks/21")] = {"id": 21}

    def writes(self) -> list[tuple[str, str]]:
        return [(m, p) for m, p, _b in self.calls if m in {"DELETE", "POST"}]


def _destructive_actions() -> list[tuple[str, str, dict[str, Any], str, str]]:
    """(tool_name, action, kwargs, 预览路径, 破坏性请求路径)"""
    return [
        ("manage_access_and_audit", "reset_password", {"user_id": 5}, "GET /users/5", "POST /users/5/reset-password"),
        ("manage_access_and_audit", "delete_role", {"role_id": 3}, "GET /roles/3", "DELETE /roles/3"),
        ("manage_environment", "delete", {"env_id": 9}, "GET /environments/9/usage", "DELETE /environments/9"),
        ("manage_model", "delete", {"model_id": 4}, "GET /models/4", "DELETE /models/4"),
        ("manage_prompt", "delete", {"template_id": 2}, "GET /prompts/2/usage", "DELETE /prompts/2"),
        (
            "manage_telemetry_provider",
            "delete",
            {"provider_id": 6},
            "GET /telemetry-providers/6",
            "DELETE /telemetry-providers/6",
        ),
        ("manage_caliber", "delete", {"caliber_id": 7}, "GET /calibers/7", "DELETE /calibers/7"),
        (
            "manage_capability_and_datasource",
            "delete_source",
            {"source_id": 8},
            "GET /data-sources/8",
            "DELETE /data-sources/8",
        ),
        (
            "manage_capability_and_datasource",
            "delete_capability",
            {"capability_id": 11},
            "GET /capabilities/11",
            "DELETE /capabilities/11",
        ),
    ]


async def _run_tool(tool_name: str, action: str, kwargs: dict[str, Any], confirm_token: str | None) -> Any:
    client = _RecordingClient()
    kwargs = dict(kwargs)
    if confirm_token is not None:
        kwargs["confirm_token"] = confirm_token
    if tool_name == "manage_access_and_audit":
        return await admin_tools.manage_access_and_audit(client, action=action, **kwargs), client
    if tool_name == "manage_environment":
        return await infra_tools.manage_environment(client, action=action, **kwargs), client
    if tool_name == "manage_model":
        return await infra_tools.manage_model(client, action=action, **kwargs), client
    if tool_name == "manage_prompt":
        return await infra_tools.manage_prompt(client, action=action, **kwargs), client
    if tool_name == "manage_telemetry_provider":
        return await infra_tools.manage_telemetry_provider(client, action=action, **kwargs), client
    if tool_name == "manage_caliber":
        return await ops_tools.manage_caliber(client, action=action, **kwargs), client
    if tool_name == "manage_capability_and_datasource":
        return await ops_tools.capability_and_datasource(client, action=action, **kwargs), client
    raise AssertionError(tool_name)


@pytest.mark.parametrize("tool_name,action,kwargs,preview,write", _destructive_actions())
async def test_audit031_destructive_actions_require_confirm_token(
    tool_name: str, action: str, kwargs: dict[str, Any], preview: str, write: str
) -> None:
    actor_token = mcp_actor_id_var.set(7)
    try:
        first, client = await _run_tool(tool_name, action, kwargs, None)
        assert first.ok is True and first.data["confirm_required"] is True
        assert first.data["confirm_token"]
        # 只做了预览读取，没有任何破坏性写请求
        assert client.writes() == [], client.writes()
        assert any(f"{method} {path}" == preview for method, path, _b in client.calls)

        # 携带 token 且参数一致 → 真正执行
        second, client2 = await _run_tool(tool_name, action, kwargs, first.data["confirm_token"])
        assert second.ok is True
        assert write in [f"{m} {p}" for m, p in client2.writes()], client2.writes()
    finally:
        mcp_actor_id_var.reset(actor_token)


async def test_audit031_invalid_token_never_executes(monkeypatch: pytest.MonkeyPatch) -> None:
    actor_token = mcp_actor_id_var.set(7)
    try:
        client = _RecordingClient()
        result = await admin_tools.manage_access_and_audit(
            client, action="reset_password", user_id=5, confirm_token="bogus"
        )
        assert result.data["confirm_required"] is True
        assert client.writes() == []
    finally:
        mcp_actor_id_var.reset(actor_token)


async def test_audit031_approvals_reject_and_request_changes_require_confirm() -> None:
    actor_token = mcp_actor_id_var.set(7)
    try:
        for action, path in (("reject", "/approvals/38/reject"), ("request_changes", "/approvals/38/request-changes")):
            client = _RecordingClient()
            first = await approval_tools.manage_approvals_impl(
                client, action=action, approval_id=38, comment="不同意"
            )
            assert first.data["confirm_required"] is True
            assert client.writes() == []
            second = await approval_tools.manage_approvals_impl(
                client,
                action=action,
                approval_id=38,
                comment="不同意",
                confirm_token=first.data["confirm_token"],
            )
            assert second.ok is True
            assert f"POST {path}" in [f"{m} {p}" for m, p, _b in client.calls]
    finally:
        mcp_actor_id_var.reset(actor_token)


async def test_audit031_stop_plan_requires_confirm_token() -> None:
    actor_token = mcp_actor_id_var.set(7)
    try:
        client = _RecordingClient()
        first = await task_tools.control_task(client, task_id=21, action="stop_plan")
        assert first.data["confirm_required"] is True
        assert ("POST", "/tasks/21/stop-plan") not in [(m, p) for m, p, _b in client.calls]
        second = await task_tools.control_task(
            client, task_id=21, action="stop_plan", confirm_token=first.data["confirm_token"]
        )
        assert second.ok is True
        assert ("POST", "/tasks/21/stop-plan") in [(m, p) for m, p, _b in client.calls]
    finally:
        mcp_actor_id_var.reset(actor_token)


# --------------------------------------------------------------------------- #
# AUDIT-036
# --------------------------------------------------------------------------- #
async def test_audit036_register_response_carries_real_platform_member_permissions(client) -> None:
    if not await _db_ready():
        pytest.skip("PostgreSQL 不可用")
    sfx = uuid.uuid4().hex[:8]
    resp = await client.post(
        "/auth/register",
        json={
            "username": f"audit_b_{sfx}",
            "display_name": "审计注册用户",
            "password": PASSWORD,
            "email": f"audit_b_{sfx}@example.com",
        },
        headers={"X-Forwarded-For": f"10.77.{int(sfx[:2], 16) % 250 + 1}.{int(sfx[2:4], 16) % 250 + 1}"},
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    if body["status"] != "ACTIVE":
        pytest.skip("注册模式为审批制，账号待审批")
    assert body["user"]["roles"] == ["PLATFORM_MEMBER"]
    assert "notification:read" in body["user"]["permissions"]
    assert "notification:subscribe_self" in body["user"]["permissions"]
    try:
        async with open_bypass_session() as db:
            user_id = (
                await db.execute(select(SysUser.id).where(SysUser.username == f"audit_b_{sfx}"))
            ).scalar_one()
            await db.execute(text("DELETE FROM sys_user_role WHERE user_id = :u"), {"u": int(user_id)})
            await db.execute(delete(SysUser).where(SysUser.id == int(user_id)))
            await db.commit()
    except Exception:
        pass


# --------------------------------------------------------------------------- #
# AUDIT-039
# --------------------------------------------------------------------------- #
def test_audit039_is_secret_key_exact_allowlist_for_business_keys() -> None:
    for key in ("max_tokens", "min_tokens", "prompt_tokens", "completion_tokens", "cookies_template", "token_version", "timeout_seconds"):
        assert is_secret_key(key) is False, key
    # 真正的敏感键仍然命中
    for key in ("api_key", "password", "auth_config", "x-auth-token", "serve_password", "basic_password"):
        assert is_secret_key(key) is True, key


def test_audit039_redact_payload_keeps_cookie_template_references_but_masks_literals() -> None:
    payload = {
        "max_tokens": 1024,
        "cookies_template": {"SID": "{{session_id}}", "LITERAL": "plain-secret-cookie"},
    }
    cleaned = redact_payload(payload)
    assert cleaned["max_tokens"] == 1024
    assert cleaned["cookies_template"]["SID"] == "{{session_id}}"
    assert cleaned["cookies_template"]["LITERAL"] == "***"


# --------------------------------------------------------------------------- #
# AUDIT-040
# --------------------------------------------------------------------------- #
async def test_audit040_membership_approval_bumps_epoch_and_syncs_tokens(monkeypatch) -> None:
    """JOIN_PROJECT 审批通过后：bump_epoch 立即生效 + 同步令牌资格（与直办路径同口径）。"""
    if not await _db_ready():
        pytest.skip("PostgreSQL 不可用")
    from agent_eval.services.approvals.service import ApprovalService

    bumped: list[tuple[str, Any]] = []
    synced: list[int] = []

    async def fake_bump(scope: str, key: Any, *_a: Any, **_k: Any) -> None:
        bumped.append((scope, key))

    async def fake_sync(db: Any, user_id: int, *, reason: str) -> list[int]:
        synced.append(user_id)
        return [1]

    monkeypatch.setattr("agent_eval.services.approvals.service.read_cache.bump_epoch", fake_bump)
    monkeypatch.setattr(
        "agent_eval.services.workspaces.onboarding.sync_tokens_after_membership_change", fake_sync
    )
    service = ApprovalService()

    row = SimpleNamespace(
        kind="JOIN_PROJECT",
        requested_by_id=42,
        target_project_id=7,
        target_domain_id=3,
    )
    async with open_bypass_session() as db:
        await service._after_membership_change(db, row)  # type: ignore[arg-type]
    assert synced == [42]
    assert ("u", 42) in bumped and ("p", 7) in bumped and ("d", 3) in bumped
    assert ("overview", "global") in bumped

    # 非成员角色变更类审批不触发
    bumped.clear()
    synced.clear()
    async with open_bypass_session() as db:
        await service._after_membership_change(
            db, SimpleNamespace(kind="ASSET_PUBLISH", requested_by_id=42, target_project_id=7, target_domain_id=None)
        )
    assert synced == [] and bumped == []


async def test_audit040_approve_join_project_invokes_membership_hook(monkeypatch) -> None:
    """approve() 对成员角色类审批在提交后调用 _after_membership_change（刷新缓存 / 同步令牌）。"""
    if not await _db_ready():
        pytest.skip("PostgreSQL 不可用")
    from agent_eval.core.context import ProjectInfo
    from agent_eval.models.approval import ApprovalRequest
    from agent_eval.models.workspace import AgentDomain, Project, ProjectMember
    from agent_eval.services.approvals.service import ApprovalService

    admin = await _admin_reviewer()
    suffix = uuid.uuid4().hex[:8]
    async with open_bypass_session() as db:
        domain = AgentDomain(code=f"audit-b-{suffix}", name="审计临时域", is_active=True)
        db.add(domain)
        await db.flush()
        project = Project(
            domain_id=int(domain.id),
            code=f"audit-b-{suffix}",
            name="审计临时项目",
            stage="DEV",
            is_active=True,
        )
        db.add(project)
        await db.commit()
        project_id, domain_id = int(project.id), int(domain.id)
        runner_role_id = await db.scalar(
            select(SysRole.id).where(
                SysRole.code == "PROJECT_RUNNER", SysRole.scope == "PROJECT", SysRole.status == "ACTIVE"
            )
        )
        assert runner_role_id is not None

    hook_calls: list[tuple[str, int]] = []

    async def recording_hook(self: Any, session: Any, row: Any) -> None:
        hook_calls.append((str(row.kind), int(row.requested_by_id or 0)))

    monkeypatch.setattr(ApprovalService, "_after_membership_change", recording_hook)
    svc = ApprovalService()
    # D3-02：系统管理员通过入组审批不再写入成员行，申请人改为普通活跃账号，
    # 使「审批通过后成员行存在 + 钩子被调用」的断言仍然成立。
    async with open_bypass_session() as db:
        requester_row = SysUser(
            username=f"audit040_{suffix}",
            username_lower=f"audit040_{suffix}",
            display_name="audit040 申请人",
            password_hash="x",
            status="ACTIVE",
            must_change_password=False,
            token_version=1,
        )
        db.add(requester_row)
        await db.commit()
        requester_id = int(requester_row.id)
    requester = CurrentUser(
        id=requester_id,
        username=f"audit040_{suffix}",
        display_name="audit040",
        roles=frozenset({"PLATFORM_MEMBER"}),
        permissions=frozenset(),
        is_admin=False,
    )
    try:
        info = ProjectInfo(id=project_id, code=f"audit-b-{suffix}", stage="DEV", domain_id=domain_id)
        rows = await svc.submit(
            kind="JOIN_PROJECT",
            payload={"project_id": project_id, "requested_role_id": int(runner_role_id), "reason": "pytest"},
            user=requester,
            project=info,
        )
        approval_id = int(rows[0].id)
        # 审批通过后必须触发成员角色变更钩子
        result = await svc.approve(approval_id, user=admin)
        assert result["status"] == "APPROVED"
        assert hook_calls == [("JOIN_PROJECT", requester_id)]
        async with open_bypass_session() as db:
            member = await db.scalar(
                select(ProjectMember.id).where(
                    ProjectMember.project_id == project_id, ProjectMember.user_id == requester_id
                )
            )
            assert member is not None
    finally:
        async with open_bypass_session() as db:
            await db.execute(delete(ProjectMember).where(ProjectMember.project_id == project_id))
            await db.execute(delete(ApprovalRequest).where(ApprovalRequest.target_project_id == project_id))
            await db.execute(delete(Project).where(Project.id == project_id))
            await db.execute(delete(AgentDomain).where(AgentDomain.id == domain_id))
            await db.execute(delete(SysUser).where(SysUser.id == requester_id))
            await db.commit()


async def _admin_reviewer() -> CurrentUser:
    async with open_bypass_session() as db:
        admin_id = (
            await db.execute(select(SysUser.id).where(SysUser.username == "admin"))
        ).scalar_one()
    from agent_eval.core.security import load_user_auth

    async with open_bypass_session() as db:
        roles, permissions = await load_user_auth(db, int(admin_id))
    return CurrentUser(
        id=int(admin_id),
        username="admin",
        display_name="admin",
        roles=roles,
        permissions=permissions,
        is_admin=True,
    )


# --------------------------------------------------------------------------- #
# AUDIT-041
# --------------------------------------------------------------------------- #
async def test_audit041_role_write_endpoints_compute_can_manage_and_grantable(monkeypatch) -> None:
    from agent_eval.api.v1 import roles as roles_api
    from agent_eval.models.user import SysRole

    async def never_manage(db: Any, actor: Any, role: Any) -> bool:
        return False

    async def never_grantable(db: Any, actor: Any, role: Any) -> bool:
        return False

    monkeypatch.setattr(roles_api, "can_actor_manage_role", never_manage)
    monkeypatch.setattr(roles_api, "is_role_grantable_by_actor", never_grantable)
    actor = SimpleNamespace(id=1, username="admin", permissions=frozenset({"role:write"}))

    async with open_bypass_session() as db:
        role = SysRole(code=f"AUDIT-B-R-{uuid.uuid4().hex[:6]}", name="审计角色", scope="PLATFORM", status="ACTIVE", is_system=False, data_scope="SELF")
        db.add(role)
        await db.commit()
        role_id = int(role.id)
    try:
        async with open_bypass_session() as db:
            detail = await roles_api._detail_for_actor(
                db, actor, await _role_detail(role_id)
            )
        assert detail.can_manage is False and detail.grantable is False
    finally:
        async with open_bypass_session() as db:
            await db.execute(delete(SysRole).where(SysRole.id == role_id))
            await db.commit()


async def _role_detail(role_id: int) -> tuple[Any, int, int, int, list[str]]:
    from agent_eval.services.auth.service import get_role_detail

    async with open_bypass_session() as db:
        return await get_role_detail(db, role_id)


# --------------------------------------------------------------------------- #
# AUDIT-058
# --------------------------------------------------------------------------- #
def test_audit058_pat_project_filter_for_project_locked_tokens() -> None:
    from agent_eval.api.v1.notifications import _pat_project_filter

    project_pat = CurrentUser(
        id=5,
        username="pat",
        display_name="pat",
        roles=frozenset(),
        permissions=frozenset({"notification:read"}),
        is_admin=False,
        project_id=3,
        is_pat=True,
    )
    user_pat = CurrentUser(
        id=5,
        username="pat",
        display_name="pat",
        roles=frozenset(),
        permissions=frozenset({"notification:read"}),
        is_admin=False,
        project_id=None,
        is_pat=True,
    )
    human = CurrentUser(
        id=5,
        username="pat",
        display_name="pat",
        roles=frozenset(),
        permissions=frozenset({"notification:read"}),
        is_admin=False,
    )
    assert len(_pat_project_filter(project_pat)) == 1
    assert _pat_project_filter(user_pat) == []
    assert _pat_project_filter(human) == []


async def test_audit058_project_pat_cannot_mark_or_ack_other_project_notifications() -> None:
    """P2 修复：PROJECT PAT 的 mark_read / read-all / WS ack 都只能作用于本项目事件。"""
    if not await _db_ready():
        pytest.skip("PostgreSQL 不可用")
    from fastapi import HTTPException

    from agent_eval.api.v1.notifications import mark_all_read, mark_read
    from agent_eval.api.v1.ws import _notification_ack
    from agent_eval.models.workspace import Project

    async with open_bypass_session() as db:
        project_a = await _project(db)
        project_b = (
            await db.execute(
                select(Project).where(Project.id != project_a.id).limit(1)
            )
        ).scalar_one_or_none()
        if project_b is None:
            pytest.skip("需要至少两个项目")
        user = await _make_user(db)
        events = []
        deliveries = {}
        for label, project in (("a", project_a), ("b", project_b)):
            event = NotificationEvent(
                event_uid=f"evt_{uuid.uuid4().hex}",
                event_type="task.completed",
                category="TASK",
                level="success",
                project_id=project.id,
                title=label,
                message=label,
                agent_hint_json={},
                dispatch_status="DISPATCHED",
            )
            db.add(event)
            await db.flush()
            inbox = NotificationDelivery(
                event_id=event.id,
                user_id=user.id,
                delivery_kind="INBOX",
                status="SENT",
            )
            db.add(inbox)
            await db.flush()
            events.append(event)
            deliveries[label] = inbox
        await db.commit()
        user_id = int(user.id)
        project_a_id = int(project_a.id)
        event_ids = [int(event.id) for event in events]
        inbox_a = int(deliveries["a"].id)
        inbox_b = int(deliveries["b"].id)

    pat = CurrentUser(
        id=user_id,
        username="project-pat",
        display_name="project-pat",
        roles=frozenset(),
        permissions=frozenset({"notification:read"}),
        is_admin=False,
        project_id=project_a_id,
        is_pat=True,
    )
    try:
        async with open_bypass_session() as db:
            # 跨项目 mark_read：按 404 处理，且不能把 B 标记为已读
            with pytest.raises(HTTPException) as exc:
                await mark_read(inbox_b, db, pat)  # type: ignore[arg-type]
            assert exc.value.status_code == 404
            result = await mark_read(inbox_a, db, pat)  # type: ignore[arg-type]
            assert result["unread_count"] == 0

        # 跨项目 WS ack：不标记 B，且 unread_count 只统计本项目
        remaining = await _notification_ack(
            user_id, inbox_b, project_id=project_a_id
        )
        assert remaining == 0
        async with open_bypass_session() as db:
            row_b = await db.get(NotificationDelivery, inbox_b)
            assert row_b is not None and row_b.read_at is None

        # read-all 只能清空本项目未读，B 仍保持未读
        async with open_bypass_session() as db:
            await mark_all_read(db, pat)  # type: ignore[arg-type]
        async with open_bypass_session() as db:
            row_b = await db.get(NotificationDelivery, inbox_b)
            assert row_b is not None and row_b.read_at is None
            row_a = await db.get(NotificationDelivery, inbox_a)
            assert row_a is not None and row_a.read_at is not None
    finally:
        await _cleanup_notification_user([user_id], event_ids)


# --------------------------------------------------------------------------- #
# AUDIT-046 / 049 / 050 / 051
# --------------------------------------------------------------------------- #
async def test_audit046_excel_import_new_case_gets_stage_tier() -> None:
    if not await _db_ready():
        pytest.skip("PostgreSQL 不可用")
    from openpyxl import Workbook

    from agent_eval.api.v1.cases import import_cases
    from agent_eval.core.context import current_project_stage_var

    marker = uuid.uuid4().hex[:8]
    code = f"AUDIT-B-T46-{marker}"
    wb = Workbook()
    ws = wb.active
    ws.append(["code", "name", "case_type", "query", "status", "priority"])
    ws.append([code, "导入分层", "SINGLE", "本月账单？", "ACTIVE", "P1"])
    buffer = BytesIO()
    wb.save(buffer)
    raw = buffer.getvalue()

    async def _read(_size: int = -1) -> bytes:
        return raw

    upload = SimpleNamespace(read=_read, filename="cases.xlsx")
    try:
        async with SessionLocal() as db:
            token = current_project_stage_var.set("QA")
            try:
                result = await import_cases(
                    file=upload,  # type: ignore[arg-type]
                    dry_run=False,
                    on_conflict="skip",
                    db=db,
                    user=_admin("case:import", "case:create"),
                )
            finally:
                current_project_stage_var.reset(token)
            assert result.created == 1
            case = await db.scalar(select(TestCase).where(TestCase.code == code))
            assert case is not None and case.case_tier == "QA_BASELINE"
    finally:
        async with open_bypass_session() as db:
            await db.execute(
                text("DELETE FROM test_case_revision WHERE case_id IN (SELECT id FROM test_case WHERE code = :c)"),
                {"c": code},
            )
            await db.execute(delete(TestCase).where(TestCase.code == code))
            await db.commit()


def test_audit049_sanitize_headers_covers_common_secret_variants() -> None:
    from agent_eval.services.adapter.target_api import _sanitize_headers

    masked = _sanitize_headers(
        {
            "X-Auth-Token": "t1",
            "Api-Key": "k1",
            "X-Goog-Api-Key": "k2",
            "Authorization": "Bearer x",
            "Content-Type": "application/json",
            "X-Request-Id": "rid-1",
        }
    )
    assert masked["X-Auth-Token"] == "***"
    assert masked["Api-Key"] == "***"
    assert masked["X-Goog-Api-Key"] == "***"
    assert masked["Authorization"] == "***"
    assert masked["Content-Type"] == "application/json"
    assert masked["X-Request-Id"] == "rid-1"


def test_audit050_cookies_template_missing_variable_is_collected_strictly() -> None:
    from agent_eval.services.adapter.target_api import EnvContext, TargetApiAdapter

    env = EnvContext(
        id=1,
        base_url="http://127.0.0.1:8002",
        health_path="/health",
        api_method="POST",
        api_path="/api/chat",
        headers_template={},
        body_template={"query": "{{query}}"},
        is_stream=False,
        extractors=None,
        pre_hook=None,
        pre_hooks=[],
        timeout_seconds=10.0,
        verify_ssl=True,
        basic_username=None,
        basic_password=None,
        cookies_template={"SID": "{{missing_var}}"},
    )
    adapter = TargetApiAdapter(env)
    missing: list[str] = []
    errors: list[str] = []
    adapter._main_request_cookies({"query": "q"}, missing, errors)
    # 与 headers / body 同口径：缺失变量被收集，主对话请求模板据此严格报错
    assert "missing_var" in missing
    assert errors == []
    # 变量齐全时不再报缺失
    missing.clear()
    explicit = adapter._main_request_cookies({"query": "q", "missing_var": "s1"}, missing, errors)
    assert explicit == {"SID": "s1"} and missing == []


async def test_audit051_decryption_error_consumes_retry_instead_of_looping(monkeypatch) -> None:
    """阶段 B 底座密文解密失败：单条跳过并消耗一次重试额度，不无限循环抛异常。"""
    if not await _db_ready():
        pytest.skip("PostgreSQL 不可用")
    from agent_eval.core.crypto import DecryptionError

    async def boom(*_a: Any, **_k: Any) -> Any:
        raise DecryptionError("密文无法用当前 SECRET_KEY 解密")

    monkeypatch.setattr(telemetry_scheduler, "_load_snapshot", boom)
    case_id = await _make_case("AUDIT-B-T51")
    async with SessionLocal() as db:
        record = ExecutionRecord(
            trace_uid=str(uuid.uuid4()),
            case_id=case_id,
            case_version=1,
            source="DEBUG",
            status=ExecutionStatus.PASS.value,
            attempt_no=1,
            started_at=now(),
            telemetry_status="PENDING",
            telemetry_attempts=0,
            telemetry_next_retry_at=now(),
        )
        db.add(record)
        await db.commit()
        execution_id = int(record.id)
    try:
        async with open_bypass_session() as db:
            row = await db.get(ExecutionRecord, execution_id)
            assert row is not None
            candidate = {
                "execution_id": execution_id,
                "project_id": int(row.project_id),
                "stage": row.project_stage,
                "reclaim_count": 0,
                "status": "PENDING",
                "attempts": 0,
                "domain_id": None,
                "domain_code": None,
                "provider_id": None,
            }
        ok = await telemetry_scheduler.process_execution(candidate)
        assert ok is True
        async with open_bypass_session() as db:
            row = await db.get(ExecutionRecord, execution_id)
            assert row is not None
            assert int(row.telemetry_attempts or 0) == 1
            assert row.telemetry_status == "PENDING"
            assert row.telemetry_next_retry_at is not None
    finally:
        await _drop_executions([execution_id])
        await _drop_cases([case_id])
