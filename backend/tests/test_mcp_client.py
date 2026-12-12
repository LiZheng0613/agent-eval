"""InternalBackendClient 单元测试：自动登录、401 续期、JSON / 文本 / multipart。"""

from __future__ import annotations

import pytest
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse, Response

from agent_eval.core.config import settings
from agent_eval.core.context import mcp_project_id_var
from agent_eval.mcp.client import BackendError, InternalBackendClient


def build_fake_app(state: dict) -> FastAPI:
    app = FastAPI()

    @app.post(f"{settings.api_prefix}/auth/login")
    async def login(payload: dict) -> dict:
        state["logins"] += 1
        token = f"tok-{state['logins']}"
        if state.get("flaky") and state["logins"] == 1:
            raise HTTPException(status_code=401, detail="expired")
        state["valid_token"] = token
        return {
            "access_token": token,
            "expires_in": 3600,
            "username": "admin",
            "user": {},
        }

    @app.get(f"{settings.api_prefix}/items/{{item_id}}")
    async def item(item_id: int, request: Request):
        if request.headers.get("authorization") != f"Bearer {state['valid_token']}":
            return JSONResponse(
                status_code=401,
                content={"code": "UNAUTHORIZED", "message": "登录已过期"},
            )
        return {"id": item_id}

    @app.post(f"{settings.api_prefix}/upload")
    async def upload(request: Request) -> dict:
        form = await request.form()
        file = form["file"]
        content = await file.read()
        return {"filename": file.filename, "size": len(content)}

    @app.post(f"{settings.api_prefix}/auth/download-ticket")
    async def download_ticket(request: Request) -> dict:
        state["ticket_project_header"] = request.headers.get("X-Project-Id")
        return {"ticket": "ticket-abc", "expires_in": 60}

    @app.get(f"{settings.api_prefix}/text")
    async def text() -> Response:
        return Response("line1\nline2\n", media_type="application/x-ndjson")

    @app.get(f"{settings.api_prefix}/missing")
    async def missing() -> JSONResponse:
        return JSONResponse(
            status_code=404,
            content={"code": "NOT_FOUND", "message": "资源不存在"},
        )

    return app


@pytest.mark.asyncio
async def test_login_is_cached_across_requests():
    state = {"logins": 0, "valid_token": None, "flaky": False}
    client = InternalBackendClient(build_fake_app(state))
    assert await client.request_json("GET", "/items/1") == {"id": 1}
    assert await client.request_json("GET", "/items/2") == {"id": 2}
    assert state["logins"] == 1
    await client.aclose()


@pytest.mark.asyncio
async def test_401_triggers_relogin_and_retries_once():
    state = {"logins": 0, "valid_token": None, "flaky": False}
    client = InternalBackendClient(build_fake_app(state))
    # 先登录拿到 tok-1
    assert (await client.login()) == "tok-1"
    # 服务端令牌失效：把有效令牌改成别处，触发 401 → 强制重登为 tok-2 → 重试成功
    state["valid_token"] = "revoked"
    result = await client.request_json("GET", "/items/9")
    assert result == {"id": 9}
    assert state["logins"] == 2
    await client.aclose()


@pytest.mark.asyncio
async def test_error_is_normalized_to_backend_error():
    state = {"logins": 0, "valid_token": None, "flaky": False}
    client = InternalBackendClient(build_fake_app(state))
    with pytest.raises(BackendError) as excinfo:
        await client.request_json("GET", "/missing")
    err = excinfo.value
    assert err.status_code == 404
    assert err.code == "NOT_FOUND"
    assert err.message == "资源不存在"
    await client.aclose()


@pytest.mark.asyncio
async def test_text_and_multipart_requests():
    state = {"logins": 0, "valid_token": None, "flaky": False}
    client = InternalBackendClient(build_fake_app(state))
    text = await client.request_text("GET", "/text")
    assert text == "line1\nline2\n"
    payload = b'{"cases": []}'
    result = await client.request_multipart(
        "POST",
        "/upload",
        files={"file": ("cases.json", payload, "application/json")},
    )
    assert result == {"filename": "cases.json", "size": len(payload)}
    ticket = await client.download_ticket()
    assert ticket == {"ticket": "ticket-abc", "expires_in": 60}
    await client.aclose()


@pytest.mark.asyncio
async def test_aclose_recreates_http_client_on_next_call():
    state = {"logins": 0, "valid_token": None, "flaky": False}
    client = InternalBackendClient(build_fake_app(state))
    assert (await client.request_json("GET", "/items/3")) == {"id": 3}
    await client.aclose()
    assert (await client.request_json("GET", "/items/4")) == {"id": 4}
    assert state["logins"] == 2
    await client.aclose()


@pytest.mark.asyncio
async def test_download_ticket_forwards_bound_project_header():
    """MCP 登录模式签发下载票据时同样透传 PAT/请求锁定的项目。"""
    state = {"logins": 0, "valid_token": None, "flaky": False}
    client = InternalBackendClient(build_fake_app(state))
    token = mcp_project_id_var.set(42)
    try:
        ticket = await client.download_ticket()
    finally:
        mcp_project_id_var.reset(token)
        await client.aclose()
    assert ticket == {"ticket": "ticket-abc", "expires_in": 60}
    assert state["ticket_project_header"] == "42"


@pytest.mark.asyncio
async def test_concurrent_project_overrides_do_not_bleed():
    """T09（MCP-02）：并发携带不同 project_id 的调用各自拼装自己的 X-Project-Id，互不串号；
    连接已绑定项目时，请求头拼装处（第二道闸门）拒绝参数切换，且不污染外层上下文。"""
    import asyncio

    from agent_eval.core.context import (
        mcp_connection_project_var,
        mcp_project_override_var,
        mcp_token_scope_type_var,
        mcp_token_var,
    )

    cases_url = f"{settings.api_prefix}/cases"
    client = InternalBackendClient(build_fake_app({"logins": 0, "valid_token": None, "flaky": False}))

    async def header_for(project_id: int) -> str:
        # 每个 asyncio Task 持有独立的 ContextVar 副本，模拟一次并发的工具调用
        mcp_token_var.set("ae_pat_concurrent")
        mcp_token_scope_type_var.set("USER")
        mcp_connection_project_var.set(None)
        mcp_project_id_var.set(None)
        mcp_project_override_var.set(project_id)
        headers, _pat, _jwt = await client._auth_headers(cases_url)
        return headers["X-Project-Id"]

    try:
        assert await asyncio.gather(*(header_for(pid) for pid in (11, 22, 33, 44))) == [
            "11",
            "22",
            "33",
            "44",
        ]

        async def locked_switch_code() -> str:
            mcp_token_var.set("ae_pat_concurrent")
            mcp_token_scope_type_var.set("USER")
            mcp_connection_project_var.set(11)
            mcp_project_id_var.set(11)
            mcp_project_override_var.set(22)
            with pytest.raises(BackendError) as excinfo:
                await client._auth_headers(cases_url)
            return str(excinfo.value.code)

        assert await asyncio.ensure_future(locked_switch_code()) == "MCP_PROJECT_LOCKED"
        # 子任务内的设置不会泄漏到外层上下文
        assert mcp_project_override_var.get() is None
        assert mcp_connection_project_var.get() is None
    finally:
        await client.aclose()
