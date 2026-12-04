"""执行环境探活调试：选用例直发消息，不写执行记录。"""

from __future__ import annotations

import asyncio
import json
import uuid
from collections.abc import AsyncIterator

import httpx
import pytest
from sqlalchemy import func, select, text

from billing_qa.db.session import SessionLocal
from billing_qa.main import app
from billing_qa.models.execution import ExecutionRecord


async def _db_ready() -> bool:
    try:
        async with SessionLocal() as db:
            await db.execute(text("SELECT 1"))
        return True
    except Exception:
        return False


@pytest.fixture(scope="module")
async def client() -> AsyncIterator[httpx.AsyncClient]:
    if not await _db_ready():
        pytest.skip("PostgreSQL 不可用，跳过 API 集成测试")
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://test/api/v1", timeout=60
        ) as http:
            response = await http.post(
                "/auth/login", json={"username": "admin", "password": "admin123"}
            )
            assert response.status_code == 200, response.text
            http.headers["Authorization"] = f"Bearer {response.json()['access_token']}"
            yield http


async def _start_target(received: list[dict]) -> tuple[asyncio.AbstractServer, int]:
    """启动一个最小 HTTP 目标，记录收到的请求体并返回固定答案。"""

    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            raw_head = await reader.readuntil(b"\r\n\r\n")
            head, _, rest = raw_head.partition(b"\r\n\r\n")
            content_length = 0
            for line in head.decode("latin-1").split("\r\n")[1:]:
                key, _, value = line.partition(":")
                if key.strip().lower() == "content-length":
                    content_length = int(value.strip())
            body = rest
            while len(body) < content_length:
                body += await reader.read(content_length - len(body))
            received.append(json.loads(body.decode("utf-8")) if body else {})
            payload = json.dumps(
                {
                    "data": {
                        "answer": "调试回复：账单没问题",
                        "session_id": "sess-from-target",
                        "intent": "BILL",
                    }
                },
                ensure_ascii=False,
            ).encode("utf-8")
            writer.write(
                b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
                + f"Content-Length: {len(payload)}\r\nConnection: close\r\n\r\n".encode()
                + payload
            )
            await writer.drain()
        finally:
            writer.close()

    server = await asyncio.start_server(handle, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    return server, port


@pytest.mark.asyncio
async def test_debug_chat_sends_message_without_persisting(client: httpx.AsyncClient) -> None:
    stamp = uuid.uuid4().hex[:8]
    received: list[dict] = []
    server, port = await _start_target(received)
    env_id: int | None = None
    case_id: int | None = None
    try:
        env = await client.post(
            "/environments",
            json={
                "code": f"PYTEST-DEBUG-ENV-{stamp}",
                "name": "探活调试环境",
                "base_url": f"http://127.0.0.1:{port}",
                "api_path": "/chat",
                "session_mode": "CLIENT_GENERATED",
                "body_template": {
                    "query": "{{query}}",
                    "conversationId": "{{session_id}}",
                    "user_id": "{{user_id}}",
                },
            },
        )
        assert env.status_code == 200, env.text
        env_id = env.json()["id"]

        case = await client.post(
            "/cases",
            json={
                "code": f"PYTEST-DEBUG-CASE-{stamp}",
                "name": "探活调试用例",
                "case_type": "SINGLE",
                "query": "帮我查一下 13800138000 的账单",
                "environment_id": env_id,
                "request_variables": {"user_id": "u-debug"},
            },
        )
        assert case.status_code == 200, case.text
        case_id = case.json()["id"]

        async with SessionLocal() as db:
            before = (
                await db.execute(
                    select(func.count())
                    .select_from(ExecutionRecord)
                    .where(ExecutionRecord.case_id == case_id)
                )
            ).scalar_one()

        response = await client.post(
            f"/environments/{env_id}/debug-chat",
            json={"case_id": case_id, "query": "调试一下 13800138000 的账单"},
        )
        assert response.status_code == 200, response.text
        body = response.json()

        assert body["ok"] is True
        assert body["persisted"] is False
        assert body["query"] == "调试一下 13800138000 的账单"
        assert body["final_answer"] == "调试回复：账单没问题"
        assert body["intent"] == "BILL"
        assert body["session_mode_resolved"] == "CLIENT_GENERATED"
        assert body["session_id"].startswith("preview-")

        # 请求报文按用例变量渲染，并真实发送到目标环境
        assert body["request_preview"]["body"]["query"] == "调试一下 13800138000 的账单"
        assert body["request_preview"]["body"]["user_id"] == "u-debug"
        assert body["request_preview"]["body"]["conversationId"].startswith("preview-")
        assert received and received[0]["user_id"] == "u-debug"
        assert received[0]["query"] == "调试一下 13800138000 的账单"

        async with SessionLocal() as db:
            after = (
                await db.execute(
                    select(func.count())
                    .select_from(ExecutionRecord)
                    .where(ExecutionRecord.case_id == case_id)
                )
            ).scalar_one()
        assert after == before
    finally:
        server.close()
        await server.wait_closed()
        if case_id is not None:
            await client.delete(f"/cases/{case_id}")
        if env_id is not None:
            await client.delete(f"/environments/{env_id}")

@pytest.mark.asyncio
async def test_debug_chat_and_health_check_are_blocked_by_ssrf_guard(
    client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P0-04：环境 base_url 指向回环 / 元数据地址且未放行时，创建、探活、调试一律 422。"""
    from billing_qa.core.config import settings

    stamp = uuid.uuid4().hex[:8]
    # m-12：生产默认放行列表为空；先在隔离配置下断言 ::1 也被拦截，
    # 再恢复测试基座的回环放行以创建后续环境。
    original_cidrs = settings.ssrf_allowlist_cidrs
    original_hosts = settings.ssrf_allowlist_hosts
    monkeypatch.setattr(settings, "ssrf_allowlist_cidrs", "")
    monkeypatch.setattr(settings, "ssrf_allowlist_hosts", "")
    try:
        # 1) 元数据地址、私网 IP 与回环 IPv6 在创建时即被拒绝（默认空放行列表）
        for bad_url in ("http://169.254.169.254", "http://10.0.0.1", "http://[::1]"):
            response = await client.post(
                "/environments",
                json={"code": f"PYTEST-SSRF-{stamp}", "name": "ssrf", "base_url": bad_url},
            )
            assert response.status_code == 422, response.text
            assert response.json()["code"] == "SSRF_BLOCKED"
    finally:
        monkeypatch.setattr(settings, "ssrf_allowlist_cidrs", original_cidrs)
        monkeypatch.setattr(settings, "ssrf_allowlist_hosts", original_hosts)
    # 2) 路径字段传绝对 URL 被拒绝
    response = await client.post(
        "/environments",
        json={
            "code": f"PYTEST-SSRF-{stamp}",
            "name": "ssrf",
            "base_url": "http://127.0.0.1:8002",
            "api_path": "http://169.254.169.254/latest/meta-data/",
        },
    )
    assert response.status_code == 422, response.text
    assert response.json()["code"] == "SSRF_BLOCKED"

    # 3) 放行回环时创建成功；关闭放行后探活 / 调试请求前被拦截
    env = await client.post(
        "/environments",
        json={
            "code": f"PYTEST-SSRF-{stamp}",
            "name": "ssrf",
            "base_url": "http://127.0.0.1:1",
            "api_path": "/chat",
        },
    )
    assert env.status_code == 200, env.text
    env_id = int(env.json()["id"])
    case = await client.post(
        "/cases",
        json={
            "code": f"PYTEST-SSRF-CASE-{stamp}",
            "name": "ssrf 调试用例",
            "case_type": "SINGLE",
            "query": "调试消息",
            "environment_id": env_id,
        },
    )
    assert case.status_code == 200, case.text
    case_id = int(case.json()["id"])
    monkeypatch.setattr(settings, "ssrf_allowlist_cidrs", "")
    monkeypatch.setattr(settings, "ssrf_allowlist_hosts", "")
    try:
        health = await client.post(f"/environments/{env_id}/health-check")
        assert health.status_code == 422, health.text
        assert health.json()["code"] == "SSRF_BLOCKED"
        debug = await client.post(
            f"/environments/{env_id}/debug-chat", json={"case_id": case_id}
        )
        assert debug.status_code == 422, debug.text
        assert debug.json()["code"] == "SSRF_BLOCKED"
    finally:
        await client.delete(f"/cases/{case_id}")
        await client.delete(f"/environments/{env_id}")
