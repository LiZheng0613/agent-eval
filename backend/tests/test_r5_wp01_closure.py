"""R5-WP01 回归：审计/日志/Nginx/WS 脱敏闭环与 MCP 权限/确认修复。"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import re
import uuid
from pathlib import Path
from typing import Any
from urllib.parse import unquote

import pytest
from fastapi import WebSocketDisconnect
from pydantic import ValidationError
from sqlalchemy import select
from test_arch007_mcp import FakeClient

from agent_eval.api.v1 import ws as ws_module
from agent_eval.api.v1.environments import _has_path_credentials
from agent_eval.core.audit import sanitize_audit_detail, write_audit
from agent_eval.core.context import CurrentUser, mcp_actor_id_var
from agent_eval.core.logging import _redact_text
from agent_eval.core.secret_masker import (
    is_sensitive_key,
    is_sensitive_object_key,
    mask_url_credentials,
)
from agent_eval.db.session import open_bypass_session
from agent_eval.mcp.tools import infra as infra_tool
from agent_eval.mcp.tools import unmask_required
from agent_eval.models.user import SysAuditLog, SysUser
from agent_eval.models.workspace import Project
from agent_eval.schemas.environment import (
    EnvironmentUpdate,
    PreHookConfig,
    PreHookStep,
)
from agent_eval.services.approvals.handlers.base import redact_payload
from agent_eval.services.auth.service import add_audit

pytestmark = [pytest.mark.postgres_rls]


# --------------------------------------------------------------------------- #
# R5-A01：semantic_diff 包装脱敏（审计 detail + 审批 detail_json 同口径）
# --------------------------------------------------------------------------- #
async def test_r5_a01_semantic_diff_wrapper_redaction() -> None:
    semantic_diff = [
        {
            "field": "request_variables",
            "before": {"userid": "13800138000", "手机号": "13800001111"},
            "after": {"userid": "13900139000", "手机号": "13900002222"},
        },
        {
            "field": "variables",
            "before": {"password": "PLAIN-BEFORE"},
            "after": {"password": "PLAIN-AFTER"},
        },
        {
            "field": "access_token",
            "before": "TOKEN-OLD",
            "after": "TOKEN-NEW",
        },
        {"field": "query", "before": "旧问题", "after": "新问题"},
    ]
    redacted = redact_payload({"semantic_diff": semantic_diff})
    for secret in (
        "13800138000",
        "13800001111",
        "13900139000",
        "13900002222",
        "PLAIN-BEFORE",
        "PLAIN-AFTER",
        "TOKEN-OLD",
        "TOKEN-NEW",
    ):
        assert secret not in str(redacted)
    assert redacted["semantic_diff"][0]["before"] == {"userid": "***", "手机号": "***"}
    assert redacted["semantic_diff"][0]["after"] == {"userid": "***", "手机号": "***"}
    assert redacted["semantic_diff"][3]["before"] == "旧问题"

    detail = {
        "gate_report": {"passed": False, "gates": [{"key": "LINEAGE_DEDUPE", "details": {"semantic_diff": semantic_diff}}]},
    }
    cleaned = sanitize_audit_detail(detail)
    assert cleaned is not None
    assert "13800138000" not in str(cleaned)
    assert "13800001111" not in str(cleaned)
    assert "13900002222" not in str(cleaned)
    assert cleaned["gate_report"]["gates"][0]["key"] == "LINEAGE_DEDUPE"
    wrapped = cleaned["gate_report"]["gates"][0]["details"]["semantic_diff"]
    assert wrapped[0]["before"]["userid"] == "***"
    assert wrapped[0]["before"]["手机号"] == "***"
    assert wrapped[3]["after"] == "新问题"

    action = f"r5a01.probe.{uuid.uuid4().hex[:8]}"
    async with open_bypass_session() as db:
        dev = await db.scalar(select(Project).where(Project.code == "ask-bill-dev"))
        assert dev is not None
        row = write_audit(
            db,
            project_id=int(dev.id),
            user=None,
            actor_username="probe",
            action=action,
            resource="probe",
            resource_id=1,
            detail=detail,
        )
        db.add(row)
        await db.flush()
        stored = await db.scalar(
            select(SysAuditLog).where(SysAuditLog.action == action).limit(1)
        )
        assert stored is not None and stored.detail is not None
        text = str(stored.detail)
        assert "13800138000" not in text
        assert "13800001111" not in text
        assert "13900002222" not in text
        assert stored.detail["gate_report"]["gates"][0]["key"] == "LINEAGE_DEDUPE"
        await db.rollback()


# --------------------------------------------------------------------------- #
# R5-A02 / R5-A08：add_audit 统一脱敏；非敏感 "key" 保留
# --------------------------------------------------------------------------- #
async def test_r5_a02_a08_add_audit_sanitizes_and_keeps_business_key() -> None:
    assert is_sensitive_key("key") is True
    assert is_sensitive_key("sig") is True
    assert is_sensitive_object_key("key") is False
    assert is_sensitive_object_key("sig") is False
    assert is_sensitive_object_key("api_key") is True
    assert is_sensitive_object_key("phone") is True

    cleaned = sanitize_audit_detail(
        {
            "gates": [{"key": "LINEAGE_DEDUPE", "name": "血缘查重"}],
            "key": "CALIBER_TAX",
            "api_key": "SECRET-API-KEY",
            "email": "old@example.com",
            "phone": "13800001111",
            "token": "SECRET-TOKEN",
        }
    )
    assert cleaned is not None
    assert cleaned["gates"][0]["key"] == "LINEAGE_DEDUPE"
    assert cleaned["key"] == "CALIBER_TAX"
    assert cleaned["api_key"] == "***"
    assert cleaned["email"] == "***"
    assert cleaned["phone"] == "***"
    assert cleaned["token"] == "***"

    action = f"r5a02.user.update.{uuid.uuid4().hex[:8]}"
    async with open_bypass_session() as db:
        actor_id = await db.scalar(select(SysUser.id).limit(1))
        assert actor_id is not None
        actor = CurrentUser(
            id=int(actor_id),
            username="admin",
            display_name="admin",
            roles=frozenset(),
            permissions=frozenset(),
            is_admin=True,
            token_id=777,
        )
        add_audit(
            db,
            actor=actor,
            actor_username="admin",
            action=action,
            resource="user",
            resource_id="9",
            detail={
                "before": {
                    "email": "old@example.com",
                    "phone": "13800001111",
                    "status": "ACTIVE",
                },
                "after": {
                    "email": "new@example.com",
                    "phone": "13900002222",
                    "status": "ACTIVE",
                },
                "key": "USER_UPDATE",
                "completed_registration_approvals": [],
                "revoked_credentials": 0,
                "revoked_tokens": 2,
            },
        )
        await db.flush()
        row = await db.scalar(
            select(SysAuditLog).where(SysAuditLog.action == action).limit(1)
        )
        assert row is not None and row.detail is not None
        text = str(row.detail)
        for secret in (
            "13800001111",
            "13900002222",
            "old@example.com",
            "new@example.com",
        ):
            assert secret not in text
        assert row.detail["before"]["email"] == "***"
        assert row.detail["before"]["phone"] == "***"
        assert row.detail["after"]["email"] == "***"
        assert row.detail["after"]["phone"] == "***"
        assert row.detail["before"]["status"] == "ACTIVE"
        assert row.detail["key"] == "USER_UPDATE"
        assert row.detail["revoked_tokens"] == 2
        assert row.detail["token_id"] == 777
        await db.rollback()


# --------------------------------------------------------------------------- #
# R5-A03：publish_to_domain(mask_secrets=False) 不得豁免 unmask 确认
# --------------------------------------------------------------------------- #
async def test_r5_a03_publish_to_domain_mask_false_requires_bound_confirmation() -> None:
    assert unmask_required(False, "publish_to_domain") is True
    assert unmask_required(False, "deprecate") is False
    secret_payload = {
        "id": 5,
        "code": "ENV-5",
        "variables": [{"key": "API_TOKEN", "value_plain": "PLAIN-ENV-TOKEN"}],
        "basic_auth": {"username": "u", "password": "PLAIN-BASIC-PASSWORD"},
    }
    client = FakeClient(
        {
            ("GET", "/environments/5/usage"): {"case_count": 2},
            ("PUT", "/environments/5"): secret_payload,
        }
    )
    actor_token = mcp_actor_id_var.set(987001)
    try:
        # mask_secrets=True 的发布确认票据
        masked_confirm = await infra_tool.manage_environment(
            client, action="publish_to_domain", env_id=5, mask_secrets=True
        )
        assert masked_confirm.data["confirm_required"] is True
        masked_token = masked_confirm.data["confirm_token"]
        assert "PLAIN-ENV-TOKEN" not in str(masked_confirm.data)

        # 用 mask_secrets=True 的票据切换 mask_secrets=False：不可执行且必须重新确认
        switched = await infra_tool.manage_environment(
            client,
            action="publish_to_domain",
            env_id=5,
            mask_secrets=False,
            confirm_token=masked_token,
        )
        assert switched.data["confirm_required"] is True
        assert "明文" in switched.summary
        assert "PLAIN-ENV-TOKEN" not in str(switched.data)
        assert not any(call[0] == "PUT" for call in client.calls)

        # 第 1 次 mask_secrets=False 无票据：返回带 mask_secrets 绑定的发布/明文确认
        first = await infra_tool.manage_environment(
            client, action="publish_to_domain", env_id=5, mask_secrets=False
        )
        assert first.data["confirm_required"] is True
        assert first.data["preview"]["mask_secrets"] is False
        assert "明文" in first.summary
        assert "PLAIN-ENV-TOKEN" not in str(first.data)
        assert not any(call[0] == "PUT" for call in client.calls)
        token = first.data["confirm_token"]

        # 篡改 mask_secrets 不可复用同一票据
        flipped = await infra_tool.manage_environment(
            client,
            action="publish_to_domain",
            env_id=5,
            mask_secrets=True,
            confirm_token=token,
        )
        assert flipped.data["confirm_required"] is True
        assert not any(call[0] == "PUT" for call in client.calls)

        fresh = await infra_tool.manage_environment(
            client, action="publish_to_domain", env_id=5, mask_secrets=False
        )
        confirmed = await infra_tool.manage_environment(
            client,
            action="publish_to_domain",
            env_id=5,
            mask_secrets=False,
            confirm_token=fresh.data["confirm_token"],
        )
        assert confirmed.ok is True
        puts = [call for call in client.calls if call[0] == "PUT"]
        assert len(puts) == 1
        assert puts[0][2]["json"] == {"share_template_in_domain": True}
    finally:
        mcp_actor_id_var.reset(actor_token)


# --------------------------------------------------------------------------- #
# R5-A04：超长路径不得截断尾部绕过，schema 路径字段加长度上限
# --------------------------------------------------------------------------- #
def test_r5_a04_path_guard_and_schema_length_limits() -> None:
    assert _has_path_credentials("/" + "a" * 8190 + "%3Bkey=SECRET") is True
    assert _has_path_credentials("/" + "a" * 900 + "%3Bkey=SECRET") is True
    assert _has_path_credentials("/" + "a" * 5000) is True
    assert _has_path_credentials("/chat%3Bkey=SECRET") is True
    assert _has_path_credentials("/chat%3Bpage=1") is False

    with pytest.raises(ValidationError):
        EnvironmentUpdate(api_path="/" + "a" * 8200 + "%3Bkey=SECRET")
    with pytest.raises(ValidationError):
        EnvironmentUpdate(health_path="/" + "a" * 257)
    with pytest.raises(ValidationError):
        PreHookConfig(path="/" + "a" * 513)
    with pytest.raises(ValidationError):
        PreHookStep(step_id="s1", path="/" + "a" * 513)


# --------------------------------------------------------------------------- #
# R5-A05：日志脱敏补齐矩阵参数 / 分号 query / fragment / Basic / JSON 头
# --------------------------------------------------------------------------- #
def test_r5_a05_logging_and_url_mask_matrix_query_fragment() -> None:
    fragment = mask_url_credentials("https://h/cb#access_token=FRAGSECRET")
    assert "FRAGSECRET" not in fragment
    matrix = mask_url_credentials("/chat;key=SECRET?x=1")
    assert "SECRET" not in matrix
    semicolon = mask_url_credentials("/api/v1/x?a=1;ticket=SECRET")
    assert "SECRET" not in semicolon
    fragment_multi = mask_url_credentials("https://h/cb#a=1;sig=SIGSECRET&token=TOKSECRET")
    assert "SIGSECRET" not in fragment_multi and "TOKSECRET" not in fragment_multi

    for text in (
        "GET /api/v1/x?a=1;ticket=SECRET HTTP/1.1",
        "POST https://api.example.com/chat;key=SECRET?x=1",
        "GET /api/v1/x;key=SECRET?ticket=T HTTP/1.1",
        "/api/v1/x;key=SECRET",
    ):
        redacted = _redact_text(text)
        assert "SECRET" not in redacted, (text, redacted)

    basic = _redact_text("Authorization: Basic dXNlcjpwYXNz")
    assert "dXNlcjpwYXNz" not in basic
    bearer = _redact_text("Authorization: Bearer HEADERSECRET")
    assert "HEADERSECRET" not in bearer
    json_auth = _redact_text('{"authorization": "Bearer JSONSECRET"}')
    assert "JSONSECRET" not in json_auth
    assert "***" in json_auth

    record = logging.LogRecord(
        name="uvicorn.access",
        level=logging.INFO,
        pathname=__file__,
        lineno=1,
        msg='GET /api/v1/x;key=RECDESECRET?ticket=RECTICKET HTTP/1.1',
        args=(),
        exc_info=None,
    )
    from agent_eval.core.logging import SecretRedactionFilter

    SecretRedactionFilter().filter(record)
    assert "RECDESECRET" not in record.getMessage()
    assert "RECTICKET" not in record.getMessage()


# --------------------------------------------------------------------------- #
# R5-A06：Nginx 按已解码规范化 $uri 匹配 map $uri $loggable_uri
# --------------------------------------------------------------------------- #
def test_r5_a06_nginx_map_uses_normalized_uri() -> None:
    template = (
        Path(__file__).resolve().parents[2]
        / "frontend"
        / "nginx"
        / "default.conf.template"
    ).read_text(encoding="utf-8")
    assert "map $uri $loggable_uri" in template
    assert "map $request_uri $loggable_uri" not in template
    map_match = re.search(r"map \$uri \$loggable_uri \{(.*?)\}", template, re.DOTALL)
    assert map_match is not None
    block = map_match.group(1)
    assert "~^/api/v1/ws/" in block
    assert "~^/api/v1/.*/export" in block
    assert "$uri;" in block
    assert "default" in block and "$request_uri" in block
    export_re = re.compile(r"^/api/v1/.*/export(?:[/?]|$)")
    for encoded in (
        "/api/v1/tasks/1/%65xport",
        "/api/v1/tasks/1/export/rounds",
        "/api/v1/tasks/1/export/executions",
        "/api/v1/%77s/notifications",
    ):
        decoded = unquote(encoded)
        ws_ok = decoded.startswith("/api/v1/ws/")
        export_ok = export_re.match(decoded) is not None
        assert ws_ok or export_ok, decoded


# --------------------------------------------------------------------------- #
# R5-A07：notification.read_all 交集放行后原样转发白名单外 project_ids
# --------------------------------------------------------------------------- #
def test_r5_a07_read_all_project_ids_intersection() -> None:
    event = {
        "type": "notification.read_all",
        "data": {"project_ids": [1, 2], "unread_count": 9},
    }
    assert ws_module._notification_frame_allowed(event, frozenset({1})) is True
    scoped = ws_module._scope_notification_frame(event, frozenset({1}))
    assert scoped["data"]["project_ids"] == [1]
    assert scoped["data"]["unread_count"] == 9
    # 原始事件不得被原地修改
    assert event["data"]["project_ids"] == [1, 2]
    global_scoped = ws_module._scope_notification_frame(
        {"type": "notification.read_all", "data": {"unread_count": 3}},
        frozenset({1}),
    )
    assert "project_ids" not in global_scoped["data"]


class _FakeWs:
    def __init__(self) -> None:
        self.sent: list[dict[str, object]] = []
        self.incoming: asyncio.Queue[dict[str, object] | None] = asyncio.Queue()

    async def accept(self) -> None:
        return None

    async def close(self, code: int = 1000) -> None:
        return None

    async def send_json(self, data: dict[str, object]) -> None:
        self.sent.append(data)

    async def receive_json(self) -> dict[str, object]:
        message = await self.incoming.get()
        if message is None:
            raise WebSocketDisconnect()
        return message


async def test_r5_a07_read_all_forwarding_filters_project_ids(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    event_queue: asyncio.Queue[dict[str, object]] = asyncio.Queue()
    user = CurrentUser(
        id=101,
        username="r5a07",
        display_name="r5a07",
        roles=frozenset(),
        permissions=frozenset(),
        is_admin=False,
    )

    async def _subscribe(_user_id: int) -> asyncio.Queue[dict[str, object]]:
        return event_queue

    async def _unsubscribe(_user_id: int, _queue: object) -> None:
        return None

    async def _resolve(*_args: object, **_kwargs: object):
        return user, "ae_pat_test", {}, None

    async def _replay(*_args: object, **_kwargs: object) -> dict[str, object]:
        return {
            "frames": [],
            "unread": 1,
            "replay_truncated": False,
            "missed_count": 0,
        }

    async def _enabled(_user_id: int) -> bool:
        return True

    async def _quiet(_user_id: int) -> bool:
        return False

    async def _unread(_user_id: int, **_kwargs: object) -> int:
        return 1

    monkeypatch.setattr(ws_module.event_bus, "subscribe_notifications", _subscribe)
    monkeypatch.setattr(ws_module.event_bus, "unsubscribe_notifications", _unsubscribe)
    monkeypatch.setattr(ws_module, "_resolve_notification_ws_user", _resolve)
    monkeypatch.setattr(
        ws_module, "pat_notification_project_ids", lambda _user: frozenset({1})
    )
    monkeypatch.setattr(ws_module, "_notification_initial_replay", _replay)
    monkeypatch.setattr(ws_module, "_notification_ws_enabled", _enabled)
    monkeypatch.setattr(ws_module, "_notification_quiet_now", _quiet)
    monkeypatch.setattr(ws_module, "_notification_unread_count", _unread)
    monkeypatch.setattr(ws_module, "_REVALIDATE_INTERVAL_SECONDS", 3600.0)

    async def _wait_for(predicate: Any, timeout: float = 3.0) -> bool:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        while loop.time() < deadline:
            if predicate():
                return True
            await asyncio.sleep(0.01)
        return bool(predicate())

    ws = _FakeWs()
    server = asyncio.create_task(
        ws_module.notification_socket(ws, token=None, ticket=None, since_id=None)
    )
    try:
        assert await _wait_for(
            lambda: any(frame.get("type") == "ready" for frame in ws.sent)
        )
        event_queue.put_nowait(
            {
                "type": "notification.read_all",
                "data": {"project_ids": [1, 2], "unread_count": 999},
            }
        )
        assert await _wait_for(
            lambda: any(
                frame.get("type") == "notification.read_all" for frame in ws.sent
            )
        )
        frame = next(f for f in ws.sent if f.get("type") == "notification.read_all")
        assert frame["data"]["project_ids"] == [1]  # type: ignore[index]
        assert frame["data"]["unread_count"] == 1  # type: ignore[index]
        ws.incoming.put_nowait(None)
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await asyncio.wait_for(server, timeout=2.0)
    finally:
        if not server.done():
            server.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await server
