"""ARCH-006 SEC-03：allow_dev_debug 端点级零 Cookie/Token 明文回归。"""

from __future__ import annotations

import asyncio
import json
import uuid
from collections.abc import AsyncIterator

import httpx
import pytest
from sqlalchemy import delete, select

from billing_qa.core.crypto import encrypt_value
from billing_qa.db.session import open_bypass_session
from billing_qa.main import app
from billing_qa.models.environment import Environment, EnvironmentVariable
from billing_qa.models.test_case import TestCase
from billing_qa.models.user import SysAuditLog
from billing_qa.models.workspace import Project

TOKEN = "leak-token-abc123"
SSO = "leak-sso-abc123"
GW = "leak-gw-abc123"
ENV_SECRET = "leak-env-secret-xyz"
DEBUG_PASSWORD = "leak-debug-pass-xyz"
DIRECT_TOKEN = "leak-direct-token-xyz"


async def _start_leak_target() -> tuple[asyncio.AbstractServer, str]:
    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            raw_head = await reader.readuntil(b"\r\n\r\n")
            head, _, rest = raw_head.partition(b"\r\n\r\n")
            lines = head.decode("latin-1").split("\r\n")
            path = lines[0].split(" ", 2)[1].split("?", 1)[0]
            headers: dict[str, str] = {}
            for line in lines[1:]:
                key, _, value = line.partition(":")
                headers[key.strip().lower()] = value.strip()
            length = int(headers.get("content-length", "0") or 0)
            body = rest
            while len(body) < length:
                body += await reader.read(length - len(body))
            if path == "/login":
                response = {"data": {"token": TOKEN}}
                cookies = [f"SSO_TICKET={SSO}; Path=/"]
            elif path == "/conversation":
                response = {"data": {"conversationId": "leak-conv-abc"}}
                cookies = [f"GW_SID={GW}; Path=/"]
            else:
                response = {
                    "answer": f"回显 {TOKEN} / {SSO} / {GW} / {ENV_SECRET}",
                    "sessionId": "sess-leak",
                }
                cookies = []
            raw = json.dumps(response).encode("utf-8")
            header_lines = [
                "HTTP/1.1 200 OK",
                "Content-Type: application/json",
                f"Content-Length: {len(raw)}",
                "Connection: close",
            ]
            header_lines.extend(f"Set-Cookie: {item}" for item in cookies)
            writer.write(
                ("\r\n".join(header_lines) + "\r\n\r\n").encode("latin-1") + raw
            )
            await writer.drain()
        finally:
            writer.close()

    server = await asyncio.start_server(handle, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    return server, f"http://127.0.0.1:{port}"


@pytest.fixture
async def leak_world() -> AsyncIterator[dict]:
    server, target_url = await _start_leak_target()
    suffix = uuid.uuid4().hex[:8]
    async with open_bypass_session() as db:
        dev = (await db.execute(select(Project).where(Project.code == "ask-bill-dev"))).scalar_one()
        qa = (await db.execute(select(Project).where(Project.code == "ask-bill-qa"))).scalar_one()
        env = Environment(
            code=f"SEC03-QA-{suffix}",
            name="SEC-03 域调试环境",
            base_url=target_url,
            visibility="SHARED",
            project_id=qa.id,
            allow_dev_debug=True,
            api_path="/chat",
            body_template={"query": "{{query}}"},
            extractors={"final_answer": "$.answer", "session_id": "$.sessionId"},
            pre_hooks=[
                {
                    "step_id": "login",
                    "method": "POST",
                    "base_url": target_url,
                    "path": "/login",
                    "body": {"account": "{{username}}", "password": "{{password}}"},
                    "extract": {"auth_token": {"source": "body", "expr": "$.data.token"}},
                    "forward_cookies_across_hosts": True,
                },
                {
                    "step_id": "create_conv",
                    "method": "POST",
                    "path": "/conversation",
                    "headers": {"Authorization": "Bearer {{auth_token}}"},
                    "body": {},
                    "extract": {
                        "conversation_id": {
                            "source": "body",
                            "expr": "$.data.conversationId",
                        },
                        "gw_session_cookie": {
                            "source": "cookie",
                            "expr": "GW_SID",
                            "required": False,
                        },
                    },
                },
            ],
            cookies_template={
                "x-auth-token": "{{auth_token}}",
                "GW_SID": "{{gw_session_cookie | default('')}}",
            },
        )
        env.variables.append(
            EnvironmentVariable(
                project_id=qa.id,
                key="API_SECRET",
                value_encrypted=encrypt_value(ENV_SECRET),
                is_secret=True,
            )
        )
        db.add(env)
        await db.flush()
        case = TestCase(
            project_id=dev.id,
            code=f"SEC03-DEV-CASE-{suffix}",
            name="SEC-03 域调试用例",
            case_type="SINGLE",
            status="ACTIVE",
            query="查一下本月账单",
            environment_id=env.id,
            current_version=1,
            request_variables={"username": "u_dev", "password": DEBUG_PASSWORD},
        )
        db.add(case)
        await db.commit()
        data = {
            "dev_id": int(dev.id),
            "qa_id": int(qa.id),
            "env_id": int(env.id),
            "case_id": int(case.id),
        }
    try:
        yield data
    finally:
        server.close()
        await server.wait_closed()
        async with open_bypass_session() as db:
            await db.execute(delete(SysAuditLog).where(SysAuditLog.resource_id == str(data["env_id"])))
            await db.execute(delete(TestCase).where(TestCase.id == data["case_id"]))
            await db.execute(delete(EnvironmentVariable).where(EnvironmentVariable.environment_id == data["env_id"]))
            await db.execute(delete(Environment).where(Environment.id == data["env_id"]))
            await db.commit()


@pytest.mark.asyncio
async def test_domain_debug_endpoint_redacts_all_cookie_and_token_values(leak_world: dict) -> None:
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://test/api/v1", timeout=30
        ) as client:
            login = await client.post(
                "/auth/login", json={"username": "admin", "password": "admin123"}
            )
            assert login.status_code == 200, login.text
            headers = {
                "Authorization": f"Bearer {login.json()['access_token']}",
                "X-Project-Id": str(leak_world["dev_id"]),
            }
            response = await client.post(
                f"/environments/domain-debug/{leak_world['env_id']}/debug-chat",
                headers=headers,
                json={
                    "case_id": leak_world["case_id"],
                    "query": "查一下本月账单",
                    "debug_variables": {
                        "username": "u_tmp",
                        "password": DEBUG_PASSWORD,
                        "auth_token": DIRECT_TOKEN,
                    },
                },
            )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["ok"] is True
    assert body["persisted"] is False
    text = response.text
    for secret in (TOKEN, SSO, GW, ENV_SECRET, DEBUG_PASSWORD, DIRECT_TOKEN):
        assert secret not in text, secret
    # 请求预览中的 Cookie / Authorization 也必须已脱敏
    preview = body["request_preview"]
    serialized = json.dumps(preview, ensure_ascii=False)
    assert TOKEN not in serialized and SSO not in serialized and GW not in serialized
    headers_preview = preview.get("headers") or {}
    for key, value in headers_preview.items():
        if str(key).lower() in {"cookie", "authorization", "set-cookie"}:
            assert value == "***", (key, value)
