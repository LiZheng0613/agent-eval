"""ARCH-006 多步鉴权链、双向 CookieJar 与每执行强隔离回归测试。"""

from __future__ import annotations

import asyncio
import json
from typing import Any

import httpx
import pytest

from agent_eval.core.config import settings
from agent_eval.core.context import current_secret_values_var
from agent_eval.core.net_guard import SSRFBlockedError
from agent_eval.core.secret_masker import mask_cookies_template, mask_pre_hook
from agent_eval.services.adapter.target_api import (
    EnvContext,
    TargetApiAdapter,
    _sanitize_headers,
)
from agent_eval.services.storage.trace_store import trace_store


class _State:
    def __init__(self) -> None:
        self.login_count = 0
        self.conversation_count = 0
        self.chat_count = 0
        self.records: list[dict[str, Any]] = []
        self.lock = asyncio.Lock()


def _parse_cookies(raw: str | None) -> dict[str, str]:
    result: dict[str, str] = {}
    for part in (raw or "").split(";"):
        key, _, value = part.strip().partition("=")
        if key:
            result[key] = value
    return result


async def _start_server(state: _State, kind: str) -> tuple[asyncio.AbstractServer, int]:
    """kind=login 提供登录；kind=agent 提供建会话与主对话。"""

    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            raw_head = await reader.readuntil(b"\r\n\r\n")
            head, _, rest = raw_head.partition(b"\r\n\r\n")
            lines = head.decode("latin-1").split("\r\n")
            method, target, _ = lines[0].split(" ", 2)
            path = target.split("?", 1)[0]
            headers: dict[str, str] = {}
            for line in lines[1:]:
                key, _, value = line.partition(":")
                headers[key.strip().lower()] = value.strip()
            content_length = int(headers.get("content-length", "0") or 0)
            body = rest
            while len(body) < content_length:
                body += await reader.read(content_length - len(body))
            payload = json.loads(body) if body else {}
            cookies = _parse_cookies(headers.get("cookie"))
            async with state.lock:
                state.records.append(
                    {
                        "kind": kind,
                        "path": path,
                        "headers": headers,
                        "cookies": cookies,
                        "body": payload,
                    }
                )
                if path == "/login":
                    state.login_count += 1
                    seq = state.login_count
                elif path == "/conversation":
                    state.conversation_count += 1
                    seq = state.conversation_count
                else:
                    state.chat_count += 1
                    seq = state.chat_count
            status = "200 OK"
            set_cookie: list[str] = []
            if path == "/login":
                if payload.get("password") == "bad":
                    status = "401 Unauthorized"
                    response: dict[str, Any] = {"error": "bad credentials"}
                else:
                    response = {"data": {"token": f"tok-{seq}"}}
                    set_cookie.append(f"SSO_TICKET=sso-{seq}; Path=/")
            elif path == "/conversation":
                if not headers.get("authorization", "").startswith("Bearer tok-"):
                    status = "401 Unauthorized"
                    response = {"error": "missing token"}
                elif not cookies.get("SSO_TICKET") and "tok-vip" not in headers.get(
                    "authorization", ""
                ):
                    status = "401 Unauthorized"
                    response = {"error": "missing sso cookie"}
                else:
                    response = {"data": {"conversationId": f"conv-{seq}"}}
                    set_cookie.append(f"GW_SID=gw-{seq}; Path=/")
            else:
                required = {
                    "conversationId": bool(payload.get("conversationId")),
                    "x-auth-token": bool(cookies.get("x-auth-token")),
                    "GW_SID": bool(cookies.get("GW_SID")),
                }
                missing = [name for name, ok in required.items() if not ok]
                if missing:
                    status = "400 Bad Request"
                    response = {"error": f"missing {missing}"}
                else:
                    response = {"answer": f"ok:{payload.get('conversationId')}"}
            body_bytes = json.dumps(response).encode("utf-8")
            header_lines = [
                f"HTTP/1.1 {status}",
                "Content-Type: application/json",
                f"Content-Length: {len(body_bytes)}",
                "Connection: close",
            ]
            header_lines.extend(f"Set-Cookie: {item}" for item in set_cookie)
            writer.write(
                ("\r\n".join(header_lines) + "\r\n\r\n").encode("latin-1") + body_bytes
            )
            await writer.drain()
        finally:
            writer.close()

    server = await asyncio.start_server(handle, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    return server, port


def _env(
    *,
    agent_url: str,
    sso_url: str,
    skip_login: bool = False,
) -> EnvContext:
    login_skip = "auth_token is defined and auth_token" if skip_login else None
    return EnvContext(
        id=None,
        base_url=agent_url,
        health_path="/health",
        api_method="POST",
        api_path="/chat",
        headers_template=None,
        body_template={
            "query": "{{query}}",
            "conversationId": "{{conversation_id}}",
        },
        is_stream=False,
        extractors={"final_answer": "$.answer"},
        pre_hook=None,
        timeout_seconds=10.0,
        verify_ssl=False,
        pre_hooks=[
            {
                "step_id": "toc_login",
                "name": "ToC 用户登录",
                "skip_if": login_skip,
                "method": "POST",
                "base_url": sso_url,
                "path": "/login",
                "body": {"account": "{{username}}", "password": "{{password}}"},
                "extract": {
                    "auth_token": {"source": "body", "expr": "$.data.token"},
                    "sso_ticket": {
                        "source": "cookie",
                        "expr": "SSO_TICKET",
                        "required": False,
                    },
                },
                "forward_cookies_across_hosts": True,
            },
            {
                "step_id": "create_conv",
                "name": "创建独立会话",
                "method": "POST",
                "path": "/conversation",
                "headers": {"Authorization": "Bearer {{auth_token}}"},
                "cookies": {"uid": "{{username}}"},
                "body": {"userId": "{{username}}"},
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
            "x-user-id": "{{username}}",
            "GW_SID": "{{gw_session_cookie | default('')}}",
        },
    )


@pytest.fixture
async def mock_apis():
    state = _State()
    sso, sso_port = await _start_server(state, "login")
    agent, agent_port = await _start_server(state, "agent")
    try:
        yield {
            "state": state,
            "sso_url": f"http://127.0.0.1:{sso_port}",
            "agent_url": f"http://127.0.0.1:{agent_port}",
        }
    finally:
        sso.close()
        agent.close()
        await sso.wait_closed()
        await agent.wait_closed()


@pytest.mark.asyncio
async def test_three_step_chain_with_cross_host_cookies(monkeypatch) -> None:
    """AUDIT-052：使用真实不同主机名（login.example.com / agent.example.com）验证跨主机桥接。

    两台同 IP 不同端口属于同一 host，会掩盖 host-only Cookie 不回发其它主机的
    RFC 6265 语义；这里用 MockTransport 保留不同主机名且无需真实 DNS。
    """
    monkeypatch.setattr(
        settings,
        "ssrf_allowlist_hosts",
        "login.example.com,agent.example.com",
    )
    env = _env(
        agent_url="http://agent.example.com",
        sso_url="http://login.example.com",
    )
    state = _State()

    def handler(request: httpx.Request) -> httpx.Response:
        cookies = _parse_cookies(request.headers.get("cookie"))
        state.records.append(
            {
                "host": request.url.host,
                "path": request.url.path,
                "headers": dict(request.headers),
                "cookies": cookies,
                "body": json.loads(request.content or b"{}"),
            }
        )
        if request.url.path == "/login":
            state.login_count += 1
            return httpx.Response(
                200,
                json={"data": {"token": "tok-1"}},
                # 显式 Domain 才允许跨主机（同父域）桥接。
                headers={"set-cookie": "SSO_TICKET=sso-1; Domain=.example.com; Path=/"},
            )
        if request.url.path == "/conversation":
            state.conversation_count += 1
            if not request.headers.get("authorization", "").startswith("Bearer tok-"):
                return httpx.Response(401, json={"error": "missing token"})
            if not cookies.get("SSO_TICKET"):
                return httpx.Response(401, json={"error": "missing sso cookie"})
            return httpx.Response(
                200,
                json={"data": {"conversationId": "conv-1"}},
                headers={"set-cookie": "GW_SID=gw-1; Domain=.example.com; Path=/"},
            )
        state.chat_count += 1
        if not all(
            cookies.get(name)
            for name in ("SSO_TICKET", "GW_SID", "x-auth-token", "x-user-id")
        ):
            return httpx.Response(400, json={"error": "missing cookies"})
        return httpx.Response(200, json={"answer": "ok:" + str(cookies.get("GW_SID"))})

    adapter = TargetApiAdapter(env)
    _attach_mock_client(adapter, handler)
    try:
        response = await adapter.chat(
            "查一下本月账单",
            extra_variables={"username": "u_alice", "password": "pw-alice"},
        )
        assert response.final_answer.startswith("ok:gw-")
    finally:
        await adapter.aclose()
        adapter.close()
    assert (state.login_count, state.conversation_count, state.chat_count) == (1, 1, 1)
    hosts = {item["host"] for item in state.records}
    assert hosts == {"login.example.com", "agent.example.com"}
    chat = [item for item in state.records if item["path"] == "/chat"][-1]
    assert chat["cookies"]["SSO_TICKET"] == "sso-1"
    assert chat["cookies"]["GW_SID"] == "gw-1"
    assert chat["cookies"]["x-auth-token"] == "tok-1"
    assert chat["cookies"]["x-user-id"] == "u_alice"


def test_host_only_cookie_is_not_bridged_to_other_host(monkeypatch) -> None:
    """AUDIT-052：host-only Cookie 只回发原主机，跨主机必须显式 Domain 或 cookies_template。"""
    monkeypatch.setattr(
        settings,
        "ssrf_allowlist_hosts",
        "login.example.com,agent.example.com",
    )
    adapter = TargetApiAdapter(
        _env(
            agent_url="http://agent.example.com",
            sso_url="http://login.example.com",
        )
    )
    try:
        host_only = httpx.Response(
            200,
            headers=[("set-cookie", "HOST_ONLY=1; Path=/")],
            request=httpx.Request("GET", "https://login.example.com/auth"),
        )
        adapter._sync_bridge_cookies(host_only)
        assert adapter._bridge_values_for("https://login.example.com/any")["HOST_ONLY"] == "1"
        assert "HOST_ONLY" not in adapter._bridge_values_for(
            "https://agent.example.com/chat"
        )

        domain_wide = httpx.Response(
            200,
            headers=[("set-cookie", "DOMAIN_WIDE=2; Domain=.example.com; Path=/")],
            request=httpx.Request("GET", "https://login.example.com/auth"),
        )
        adapter._sync_bridge_cookies(domain_wide)
        assert (
            adapter._bridge_values_for("https://agent.example.com/chat")["DOMAIN_WIDE"]
            == "2"
        )
    finally:
        adapter.close()


@pytest.mark.asyncio
async def test_two_accounts_run_isolated(mock_apis) -> None:
    env = _env(agent_url=mock_apis["agent_url"], sso_url=mock_apis["sso_url"])

    async def run(username: str) -> str:
        adapter = TargetApiAdapter(env)
        try:
            response = await adapter.chat(
                "问题", extra_variables={"username": username, "password": "pw"}
            )
            return response.final_answer
        finally:
            await adapter.aclose()
            adapter.close()

    first, second = await asyncio.gather(run("user_a"), run("user_b"))
    assert first != second
    state: _State = mock_apis["state"]
    assert state.login_count == 2
    assert state.conversation_count == 2
    chats = [item for item in state.records if item["path"] == "/chat"]
    assert len({item["body"]["conversationId"] for item in chats}) == 2
    users = sorted(item["cookies"]["x-user-id"] for item in chats)
    assert users == ["user_a", "user_b"]


@pytest.mark.asyncio
async def test_same_account_five_concurrent_isolated(mock_apis) -> None:
    env = _env(agent_url=mock_apis["agent_url"], sso_url=mock_apis["sso_url"])

    async def run() -> str:
        adapter = TargetApiAdapter(env)
        try:
            response = await adapter.chat(
                "问题", extra_variables={"username": "u_alice", "password": "pw"}
            )
            return response.final_answer
        finally:
            await adapter.aclose()
            adapter.close()

    results = await asyncio.gather(*(run() for _ in range(5)))
    state: _State = mock_apis["state"]
    assert state.login_count == 5
    assert state.conversation_count == 5
    assert len(set(results)) == 5
    chat_records = [item for item in state.records if item["path"] == "/chat"]
    assert len({item["cookies"]["GW_SID"] for item in chat_records}) == 5
    assert len({item["cookies"]["x-auth-token"] for item in chat_records}) == 5
    assert len({item["cookies"]["SSO_TICKET"] for item in chat_records}) == 5


@pytest.mark.asyncio
async def test_skip_if_bypasses_login_when_token_supplied(mock_apis) -> None:
    env = _env(
        agent_url=mock_apis["agent_url"],
        sso_url=mock_apis["sso_url"],
        skip_login=True,
    )
    adapter = TargetApiAdapter(env)
    try:
        response = await adapter.chat(
            "问题",
            extra_variables={
                "username": "u_vip",
                "password": "ignored",
                "auth_token": "tok-vip",
            },
        )
        assert response.final_answer.startswith("ok:")
    finally:
        await adapter.aclose()
        adapter.close()
    state: _State = mock_apis["state"]
    assert state.login_count == 0
    assert state.conversation_count == 1
    assert state.chat_count == 1
    chat = [item for item in state.records if item["path"] == "/chat"][-1]
    assert chat["cookies"]["x-auth-token"] == "tok-vip"


def test_ssrf_blocks_pre_hook_base_url() -> None:
    env = _env(
        agent_url="http://127.0.0.1:1",
        sso_url="http://169.254.169.254",
    )
    with pytest.raises(SSRFBlockedError):
        TargetApiAdapter(env)


def test_trace_headers_and_extracted_values_are_masked() -> None:
    # 同步校验纯函数：Cookie / Set-Cookie / Authorization 一律掩码
    assert _sanitize_headers(
        {"Cookie": "a=1", "Set-Cookie": "b=2", "Authorization": "Bearer x"}
    ) == {"Cookie": "***", "Set-Cookie": "***", "Authorization": "***"}
    # 环境回显脱敏保留模板骨架
    hooks = [
        {
            "step_id": "login",
            "cookies": {"literal": "plain-cookie", "templated": "{{auth_token}}"},
            "headers": {"Authorization": "Bearer literal"},
            "body": {"password": "plain-password"},
        }
    ]
    masked = mask_pre_hook(hooks)
    assert masked[0]["cookies"]["literal"] == "***"
    assert masked[0]["cookies"]["templated"] == "{{auth_token}}"
    assert masked[0]["headers"]["Authorization"] == "***"
    assert masked[0]["body"]["password"] == "***"
    assert mask_cookies_template({"x-auth-token": "{{auth_token}}", "uid": "u1"}) == {
        "x-auth-token": "{{auth_token}}",
        "uid": "***",
    }


@pytest.mark.asyncio
async def test_adapter_payload_has_no_plaintext_token(mock_apis) -> None:
    env = _env(agent_url=mock_apis["agent_url"], sso_url=mock_apis["sso_url"])
    adapter = TargetApiAdapter(env)
    try:
        response = await adapter.chat(
            "问题", extra_variables={"username": "u_alice", "password": "pw"}
        )
    finally:
        await adapter.aclose()
        adapter.close()
    dumped = json.dumps(
        {"request": response.request_payload, "response": response.response_payload},
        ensure_ascii=False,
        default=str,
    )
    assert "tok-" not in dumped
    assert "sso-" not in dumped
    assert "gw-" not in dumped


@pytest.mark.asyncio
async def test_cold_trace_file_contains_no_plaintext(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr("agent_eval.services.storage.trace_store.settings.trace_storage_dir", str(tmp_path))
    token = "secret-token-123456"
    cookie_value = "secret-cookie-abcdef"
    token_var = current_secret_values_var.set(frozenset({token, cookie_value}))
    try:
        ref = await trace_store.save_execution_trace(
            project_id=1,
            execution_id=99,
            task_id=None,
            payload={
                "turns": {
                    "1": {
                        "request_payload": {
                            "headers": {"Cookie": f"sid={cookie_value}", "Authorization": f"Bearer {token}"}
                        },
                        "telemetry_tracks": {
                            "session_sync": {"raw_payload": {"token": token}}
                        },
                    }
                }
            },
            merge=False,
        )
        data = await trace_store.read_execution_trace(project_id=1, ref=ref.ref)
    finally:
        current_secret_values_var.reset(token_var)
    raw = json.dumps(data, ensure_ascii=False)
    assert token not in raw
    assert cookie_value not in raw
    assert "***REDACTED***" in raw


# ---------------------------------------------------------------------- #
# P1-1 回归：Cookie 头按名去重，轮换 / 模板覆盖后绝不出现重复同名 Cookie
# ---------------------------------------------------------------------- #
def _cookie_name_occurrences(raw_header: str, name: str) -> int:
    """统计原始 Cookie 头中某名称出现次数（用于识别 ``SID=old; SID=new``）。"""
    count = 0
    for part in (raw_header or "").split(";"):
        key, sep, _ = part.strip().partition("=")
        if sep and key.strip() == name:
            count += 1
    return count


def _single_hop_env() -> EnvContext:
    """同一主机（Cookie 作用域相同）上的登录 → 建会话 → 主对话三步链。"""
    base = "http://127.0.0.1:18080"
    return EnvContext(
        id=None,
        base_url=base,
        health_path="/health",
        api_method="POST",
        api_path="/chat",
        headers_template=None,
        body_template={
            "query": "{{query}}",
            "conversationId": "{{conversation_id}}",
        },
        is_stream=False,
        extractors={"final_answer": "$.answer"},
        pre_hook=None,
        timeout_seconds=10.0,
        verify_ssl=False,
        pre_hooks=[
            {
                "step_id": "login",
                "method": "POST",
                "base_url": base,
                "path": "/login",
                "body": {"account": "u"},
                "extract": {
                    "auth_token": {"source": "body", "expr": "$.data.token"},
                },
                "forward_cookies_across_hosts": True,
            },
            {
                "step_id": "conversation",
                "method": "POST",
                "path": "/conversation",
                "headers": {"Authorization": "Bearer {{auth_token}}"},
                "body": {"userId": "u"},
                "extract": {
                    "conversation_id": {
                        "source": "body",
                        "expr": "$.data.conversationId",
                    }
                },
            },
        ],
        cookies_template={},
    )


def _attach_mock_client(adapter: TargetApiAdapter, handler) -> None:
    """给适配器注入共享同一 CookieJar 的 MockTransport 客户端。"""
    adapter._shared_client = httpx.AsyncClient(
        transport=httpx.MockTransport(handler),
        cookies=adapter._cookies.jar,
        follow_redirects=False,
    )


@pytest.mark.asyncio
async def test_cookie_header_not_duplicated_when_server_rotates() -> None:
    """登录下发 SID=old、主对话首轮轮换 SID=new 后，第二轮只携带最新 SID=new。"""
    env = _single_hop_env()
    seen: list[str] = []
    chat_calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/login":
            return httpx.Response(
                200,
                json={"data": {"token": "tok-1"}},
                headers={"set-cookie": "SID=old; Path=/"},
            )
        if request.url.path == "/conversation":
            return httpx.Response(
                200,
                json={"data": {"conversationId": "conv-1"}},
                headers={"set-cookie": "GW_SID=gw-1; Path=/"},
            )
        chat_calls["n"] += 1
        seen.append(request.headers.get("cookie", ""))
        if chat_calls["n"] == 1:
            return httpx.Response(
                200,
                json={"answer": "ok"},
                headers={"set-cookie": "SID=new; Path=/"},
            )
        return httpx.Response(200, json={"answer": "ok"})

    adapter = TargetApiAdapter(env)
    _attach_mock_client(adapter, handler)
    try:
        first = await adapter.chat("问题一")
        second = await adapter.chat("问题二")
    finally:
        await adapter.aclose()
        adapter.close()

    assert first.final_answer == "ok" and second.final_answer == "ok"
    assert len(seen) == 2
    for raw in seen:
        assert _cookie_name_occurrences(raw, "SID") == 1, raw
    # 第一轮还是登录态旧值，第二轮必须是服务端轮换后的最新值
    first_cookies = _parse_cookies(seen[0])
    second_cookies = _parse_cookies(seen[1])
    assert first_cookies["SID"] == "old"
    assert second_cookies["SID"] == "new"
    assert second_cookies["GW_SID"] == "gw-1"


@pytest.mark.asyncio
async def test_cookie_template_and_header_override_without_duplicates() -> None:
    """显式 cookies_template / headers Cookie 高于 Jar 与桥接，且仍只保留一个同名 Cookie。"""
    env = _single_hop_env()
    env.cookies_template = {"SID": "override"}
    env.headers_template = {"Cookie": "SID=header-override; extra=header"}
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/login":
            return httpx.Response(
                200,
                json={"data": {"token": "tok-1"}},
                headers={"set-cookie": "SID=old; Path=/"},
            )
        if request.url.path == "/conversation":
            return httpx.Response(
                200,
                json={"data": {"conversationId": "conv-1"}},
                headers={"set-cookie": "GW_SID=gw-1; Path=/"},
            )
        seen.append(request.headers.get("cookie", ""))
        return httpx.Response(200, json={"answer": "ok"})

    adapter = TargetApiAdapter(env)
    _attach_mock_client(adapter, handler)
    try:
        await adapter.chat("问题")
    finally:
        await adapter.aclose()
        adapter.close()

    raw = seen[-1]
    assert _cookie_name_occurrences(raw, "SID") == 1, raw
    cookies = _parse_cookies(raw)
    # headers 里的显式 Cookie 头是最高优先级
    assert cookies["SID"] == "header-override"
    assert cookies["extra"] == "header"
    # 其余来源仍保留
    assert cookies["GW_SID"] == "gw-1"


async def test_cookie_deletion_max_age_zero_and_case_insensitive_headers() -> None:
    """P2：主对话 Max-Age=0 删除桥接 Cookie；同时存在 Cookie/cookie 头全部摘除不重传。"""
    env = _single_hop_env()
    env.pre_hooks = []
    env.pre_hook = None
    env.body_template = {"query": "{{query}}"}
    env.cookies_template = {"TEMPL": "1"}
    env.headers_template = {"Cookie": "A=1", "cookie": "B=2"}
    seen: list[list[str]] = []
    turn = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        turn["n"] += 1
        seen.append(request.headers.get_list("cookie"))
        if turn["n"] == 1:
            return httpx.Response(
                200,
                json={"answer": "t1"},
                headers={"set-cookie": "GW_SID=alive; Path=/"},
            )
        if turn["n"] == 2:
            return httpx.Response(
                200,
                json={"answer": "t2"},
                headers={"set-cookie": "GW_SID=; Max-Age=0; Path=/"},
            )
        return httpx.Response(200, json={"answer": "t3"})

    adapter = TargetApiAdapter(env)
    _attach_mock_client(adapter, handler)
    try:
        await adapter.chat("turn1")
        await adapter.chat("turn2")
        await adapter.chat("turn3")
    finally:
        await adapter.aclose()
        adapter.close()

    # 每次只发出唯一一个 Cookie 请求头
    assert all(len(item) == 1 for item in seen), seen
    c2 = _parse_cookies(seen[1][0])
    c3 = _parse_cookies(seen[2][0])
    assert c2["A"] == "1" and c2["B"] == "2" and c2["GW_SID"] == "alive"
    assert "GW_SID" not in c3


@pytest.mark.asyncio
async def test_forward_false_preserves_same_host_jar_cookies_with_explicit_templates() -> None:
    """P1-01：forward_cookies_across_hosts=False 且存在显式 cookies/cookies_template 时，同主机 Jar Cookie 仍全程粘性携带。"""
    env = _single_hop_env()
    for step in env.pre_hooks or []:
        step["forward_cookies_across_hosts"] = False
    env.pre_hooks[1]["cookies"] = {"uid": "u"}  # type: ignore[index]
    env.cookies_template = {"x-auth-token": "{{auth_token}}"}
    seen: dict[str, list[str]] = {"/conversation": [], "/chat": []}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/login":
            return httpx.Response(
                200,
                json={"data": {"token": "tok-jar-1"}},
                headers={"set-cookie": "SID=login-jar; Path=/"},
            )
        if request.url.path == "/conversation":
            seen["/conversation"] = request.headers.get_list("cookie")
            return httpx.Response(
                200,
                json={"data": {"conversationId": "conv-jar-1"}},
                headers={"set-cookie": "GW_SID=conv-jar; Path=/"},
            )
        seen["/chat"] = request.headers.get_list("cookie")
        return httpx.Response(200, json={"answer": "ok"})

    adapter = TargetApiAdapter(env)
    real_client = adapter._client()
    adapter._shared_client = httpx.AsyncClient(
        transport=httpx.MockTransport(handler),
        cookies=real_client.cookies.jar,
        follow_redirects=False,
    )
    await real_client.aclose()
    try:
        await adapter.chat("hello")
        await adapter.chat("turn2")
    finally:
        await adapter.aclose()
        adapter.close()

    assert len(list(adapter._cookies.jar)) >= 2
    # P2-16：forward=false 时登录/会话 Cookie 只落在 Jar，也必须进入敏感值集合。
    sensitive = adapter.sensitive_values
    assert "login-jar" in sensitive
    assert "conv-jar" in sensitive
    assert len(seen["/conversation"]) == 1
    conv_cookies = _parse_cookies(seen["/conversation"][0])
    assert conv_cookies["SID"] == "login-jar"
    assert conv_cookies["uid"] == "u"

    assert len(seen["/chat"]) == 1
    chat_cookies = _parse_cookies(seen["/chat"][0])
    assert chat_cookies["SID"] == "login-jar"
    assert chat_cookies["GW_SID"] == "conv-jar"
    assert chat_cookies["x-auth-token"] == "tok-jar-1"


def test_bridge_cookie_domain_path_secure_and_expiry_filtering() -> None:
    """P2-21：桥接 Cookie 保存并校验 Domain/Path/Secure/Expires/Max-Age。"""
    env = _single_hop_env()
    adapter = TargetApiAdapter(env)
    response = httpx.Response(
        200,
        headers=[
            ("set-cookie", "SECURE_ONLY=1; Path=/app; Secure"),
            ("set-cookie", "DOMAIN_WIDE=2; Domain=.example.com; Path=/"),
            ("set-cookie", "OTHER_DOMAIN=6; Domain=.other.com; Path=/"),
            ("set-cookie", "EXPIRED=3; Path=/; Expires=Wed, 21 Oct 2015 07:28:00 GMT"),
            ("set-cookie", "MAXAGE_ZERO=4; Path=/; Max-Age=0"),
            ("set-cookie", "SUBPATH=5; Path=/app"),
        ],
        request=httpx.Request("GET", "https://login.example.com/auth"),
    )
    try:
        adapter._sync_bridge_cookies(response)

        same_host_https = adapter._bridge_values_for(
            "https://login.example.com/app/detail"
        )
        assert same_host_https["SECURE_ONLY"] == "1"
        assert same_host_https["SUBPATH"] == "5"
        assert same_host_https["DOMAIN_WIDE"] == "2"
        assert "OTHER_DOMAIN" not in same_host_https

        same_host_http = adapter._bridge_values_for(
            "http://login.example.com/app/detail"
        )
        assert "SECURE_ONLY" not in same_host_http
        assert same_host_http["SUBPATH"] == "5"

        wrong_path = adapter._bridge_values_for("https://login.example.com/other")
        assert "SECURE_ONLY" not in wrong_path
        assert "SUBPATH" not in wrong_path

        cross_host = adapter._bridge_values_for("https://api.example.com/anything")
        assert cross_host["DOMAIN_WIDE"] == "2"
        assert "SECURE_ONLY" not in cross_host

        assert "EXPIRED" not in adapter._bridge_values_for(
            "https://login.example.com/app"
        )
        assert "MAXAGE_ZERO" not in adapter._bridge_values_for(
            "https://login.example.com/app"
        )
    finally:
        adapter.close()


def test_set_cookie_domain_attribute_must_match_origin() -> None:
    """P3：跨站 Domain=evil.com 必须拒绝，合法父域/同域接受，单标签域拒绝。"""
    assert (
        TargetApiAdapter._parse_set_cookie(
            "EVIL=1; Domain=evil.com; Path=/", "login.example.com", "/auth"
        )
        is None
    )
    legal = TargetApiAdapter._parse_set_cookie(
        "WIDE=2; Domain=.example.com; Path=/", "login.example.com", "/auth"
    )
    assert legal is not None
    assert legal[1]["domain"] == "example.com"
    same = TargetApiAdapter._parse_set_cookie(
        "SAME=3; Domain=login.example.com; Path=/", "login.example.com", "/auth"
    )
    assert same is not None and same[1]["domain"] == "login.example.com"
    assert (
        TargetApiAdapter._parse_set_cookie(
            "TLD=4; Domain=com; Path=/", "login.example.com", "/auth"
        )
        is None
    )
    assert (
        TargetApiAdapter._parse_set_cookie(
            "IP=5; Domain=127.0.0.1; Path=/", "127.0.0.1", "/auth"
        )
        is None
    )


def test_set_cookie_cross_site_domain_is_not_stored_in_bridge_pool() -> None:
    """P3：_sync_bridge_cookies 对恶意 Domain 直接丢弃，不去污染桥接池。"""
    env = _single_hop_env()
    adapter = TargetApiAdapter(env)
    response = httpx.Response(
        200,
        headers=[
            ("set-cookie", "EVIL=1; Domain=evil.com; Path=/"),
            ("set-cookie", "WIDE=2; Domain=.example.com; Path=/"),
        ],
        request=httpx.Request("GET", "https://login.example.com/auth"),
    )
    adapter._sync_bridge_cookies(response)
    assert "EVIL" not in adapter._bridge_cookies
    assert "WIDE" in adapter._bridge_cookies


def test_set_cookie_huge_max_age_does_not_overflow() -> None:
    """P3：超大 Max-Age 必须安全封顶，不得抛 OverflowError 中断执行。"""
    parsed = TargetApiAdapter._parse_set_cookie(
        "HUGE=1; Max-Age=99999999999999999999; Path=/",
        "login.example.com",
        "/auth",
    )
    assert parsed is not None
    _, entry, delete = parsed
    assert delete is False
    assert entry["expires"] is not None
    assert entry["expires"].year == 9999
