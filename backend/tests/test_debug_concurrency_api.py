"""调试入口并发治理 · 接口级：环境满额返回 429，释放后恢复；Valkey 故障 fail-open。"""

from __future__ import annotations

import asyncio
import json
import uuid
from collections.abc import AsyncIterator

import httpx
import pytest
from sqlalchemy import text

from agent_eval.core import control_store as control_store_module
from agent_eval.core.config import settings
from agent_eval.db.session import SessionLocal
from agent_eval.main import app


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


@pytest.fixture()
def local_store(monkeypatch: pytest.MonkeyPatch):
    """进程内槽位 + 满额立即拒绝，避免测试等待 5s。"""
    store = control_store_module.control_store
    monkeypatch.setattr(store, "_redis", None)
    monkeypatch.setattr(store, "_connected", False)
    monkeypatch.setattr(settings, "debug_slot_wait_seconds", 0.0)
    store._local_slots.clear()
    yield store
    store._local_slots.clear()


async def _start_target() -> tuple[asyncio.AbstractServer, int]:
    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            raw = await reader.readuntil(b"\r\n\r\n")
            head, _, rest = raw.partition(b"\r\n\r\n")
            length = 0
            for line in head.decode("latin-1").split("\r\n")[1:]:
                key, _, value = line.partition(":")
                if key.strip().lower() == "content-length":
                    length = int(value.strip())
            body = rest
            while len(body) < length:
                body += await reader.read(length - len(body))
            payload = json.dumps(
                {"data": {"answer": "ok", "session_id": "sess-1"}}, ensure_ascii=False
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
    return server, server.sockets[0].getsockname()[1]


async def _create_env_and_case(client: httpx.AsyncClient, port: int) -> tuple[int, int]:
    stamp = uuid.uuid4().hex[:8]
    env = await client.post(
        "/environments",
        json={
            "code": f"PYTEST-DBG-SLOT-ENV-{stamp}",
            "name": "调试并发治理环境",
            "base_url": f"http://127.0.0.1:{port}",
            "api_path": "/chat",
            "session_mode": "CLIENT_GENERATED",
            "body_template": {"query": "{{query}}"},
            "max_concurrency": 1,
        },
    )
    assert env.status_code == 200, env.text
    env_id = env.json()["id"]
    assert env.json()["max_concurrency"] == 1
    case = await client.post(
        "/cases",
        json={
            "code": f"PYTEST-DBG-SLOT-CASE-{stamp}",
            "name": "调试并发治理用例",
            "case_type": "SINGLE",
            "query": "帮我查一下账单",
            "expected_answer": "账单没问题",
            "environment_id": env_id,
        },
    )
    assert case.status_code == 200, case.text
    return env_id, case.json()["id"]


def _assert_429(response: httpx.Response) -> None:
    assert response.status_code == 429, response.text
    assert response.json()["code"] == "DEBUG_CONCURRENCY_LIMIT"


@pytest.mark.asyncio
async def test_debug_chat_rejected_when_environment_full_then_recovers(
    client: httpx.AsyncClient, local_store
) -> None:
    server, port = await _start_target()
    env_id, case_id = await _create_env_and_case(client, port)
    holder = "worker-test:1"
    try:
        # 模拟批量任务 Worker 占满环境唯一槽位
        assert await local_store.acquire_concurrency_slot("environment", env_id, 1, 60, holder)
        _assert_429(
            await client.post(
                f"/environments/{env_id}/debug-chat", json={"case_id": case_id, "query": "hi"}
            )
        )
        # 被拒的请求不得泄漏槽位
        assert holder in local_store._local_slots[local_store._slot_key("environment", env_id)]

        await local_store.release_concurrency_slot("environment", env_id, holder)
        response = await client.post(
            f"/environments/{env_id}/debug-chat", json={"case_id": case_id, "query": "hi"}
        )
        assert response.status_code == 200, response.text
        assert response.json()["ok"] is True
        # 调试结束后槽位已归还
        assert not local_store._local_slots.get(local_store._slot_key("environment", env_id))
    finally:
        await local_store.release_concurrency_slot("environment", env_id, holder)
        server.close()
        await server.wait_closed()


@pytest.mark.asyncio
async def test_case_debug_rejected_when_environment_full(
    client: httpx.AsyncClient, local_store
) -> None:
    server, port = await _start_target()
    env_id, case_id = await _create_env_and_case(client, port)
    holder = "worker-test:2"
    try:
        assert await local_store.acquire_concurrency_slot("environment", env_id, 1, 60, holder)
        _assert_429(await client.post(f"/cases/{case_id}/debug", json={"environment_id": env_id}))
        # 未进入执行器：不应产生任何执行记录
        async with SessionLocal() as db:
            count = await db.scalar(
                text("SELECT count(*) FROM execution_record WHERE case_id = :cid"),
                {"cid": case_id},
            )
        assert int(count or 0) == 0
    finally:
        await local_store.release_concurrency_slot("environment", env_id, holder)
        server.close()
        await server.wait_closed()


@pytest.mark.asyncio
async def test_debug_chat_fail_open_when_valkey_unavailable(
    client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch, local_store
) -> None:
    """Valkey 瞬断：即使环境槽位被占满，只要有 DB 余量就放行。"""
    server, port = await _start_target()
    env_id, case_id = await _create_env_and_case(client, port)
    holder = "worker-test:3"

    async def _unavailable(scope, key, limit):
        return None

    monkeypatch.setattr(local_store, "available_concurrency_slots", _unavailable)
    try:
        assert await local_store.acquire_concurrency_slot("environment", env_id, 1, 60, holder)
        response = await client.post(
            f"/environments/{env_id}/debug-chat", json={"case_id": case_id, "query": "hi"}
        )
        assert response.status_code == 200, response.text
        assert response.json()["ok"] is True
    finally:
        await local_store.release_concurrency_slot("environment", env_id, holder)
        server.close()
        await server.wait_closed()
