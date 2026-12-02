"""FastMCP 实例构建、Origin 防护与 FastAPI 挂载。

集成要点（对应 MCP_DESIGN.md 第 3.2 / 7 节）：

* ``stateless_http=True``：无状态抗重启，客户端无需保存会话；
* ``json_response=True``：直接返回 JSON，避免不必要的 SSE；
* ``streamable_http_path=settings.mcp_path``，并把 Starlette 子应用挂在根路径，
  这样 ``POST /mcp``（无尾斜杠）直接命中，不会产生 307 重定向；
* 由 FastAPI ``lifespan`` 托管 ``session_manager.run()``，并在关闭时释放
  ``InternalBackendClient``；
* 自行校验浏览器 ``Origin``：非法来源返回 403，无 ``Origin`` 的 CLI Agent 放行。

TODO(security) — 当前为「个人自用全能力无鉴权」模式，仅适用于个人内网 /
受控网络环境。禁止将无鉴权的 ``/mcp`` 暴露到公网；后续转向多人 / 公网时需
补齐 HTTPS、MCP OAuth 2.1（RFC 9728 + RFC 8707）/ 最小权限 PAT、按角色动态
裁剪 ``tools/list`` 以及独立速率限制。
"""

from __future__ import annotations

import asyncio
import contextlib
import hmac
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any

from fastapi import FastAPI
from fastapi.responses import JSONResponse
from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings

from billing_qa.core.config import settings
from billing_qa.core.logging import get_logger
from billing_qa.mcp.client import InternalBackendClient
from billing_qa.mcp.prompts import register_prompts
from billing_qa.mcp.resources import register_resources
from billing_qa.mcp.tools import register_all_tools

logger = get_logger(__name__)

_INSTRUCTIONS = (
    "问账智能客服批量测试平台的 MCP 接入。可查询质量大盘、管理测试用例、"
    "创建并跟踪批量任务、读取全链路 Trace、导出报表，以及维护环境/模型/"
    "Prompt/口径/数据源/判分器/账号角色等平台资产。"
    "所有读取类工具默认对密钥做掩码；删除、清理、终止、回滚、重置密码等"
    "破坏性操作请先与用户确认。"
)


@dataclass
class _McpState:
    mcp: FastMCP
    client: InternalBackendClient
    origin_guard_installed: bool = False


_state: _McpState | None = None


def get_state() -> _McpState | None:
    return _state


def create_mcp_server(app: FastAPI) -> _McpState:
    """构建 FastMCP 实例并注册 33 Tools / 8 Resources / 5 Prompts。"""
    client = InternalBackendClient(app)
    mcp = FastMCP(
        name=f"{settings.app_name} MCP",
        instructions=_INSTRUCTIONS,
        stateless_http=True,
        json_response=True,
        streamable_http_path=settings.mcp_path,
        # DNS Rebinding 防护交由下面的 Origin 中间件实现：FastMCP 自带的
        # Host 白名单会拒绝反向代理 / 内网 IP 的合法请求。
        transport_security=TransportSecuritySettings(
            enable_dns_rebinding_protection=False
        ),
    )
    register_all_tools(mcp, client)
    register_resources(mcp, client)
    register_prompts(mcp)
    return _McpState(mcp=mcp, client=client)


def install_origin_guard(app: FastAPI) -> None:
    """安装 Streamable HTTP 规范要求的 Origin 校验。"""
    allowed = {
        origin.strip().rstrip("/")
        for origin in settings.cors_origin_list
        if origin.strip()
    }
    mcp_path = settings.mcp_path.rstrip("/") or "/"

    @app.middleware("http")
    async def _mcp_origin_guard(request: Any, call_next: Any) -> Any:
        path = request.url.path.rstrip("/") or "/"
        if path == mcp_path:
            if "origin" in request.headers:
                origin = (request.headers.get("origin") or "").strip().rstrip("/")
                if origin not in allowed:
                    logger.warning("拒绝非法 Origin 的 MCP 请求: %s", origin)
                    return JSONResponse(
                        status_code=403,
                        content={
                            "code": "FORBIDDEN_ORIGIN",
                            "message": "MCP Origin 不在允许列表内",
                        },
                    )
            expected_token = (settings.mcp_auth_token or "").strip()
            if not expected_token and settings.is_production:
                logger.warning("生产环境未配置 MCP_AUTH_TOKEN，拒绝无鉴权 MCP 请求")
                return JSONResponse(
                    status_code=401,
                    content={
                        "code": "MCP_TOKEN_REQUIRED",
                        "message": "生产环境访问 MCP 必须配置 MCP_AUTH_TOKEN",
                    },
                )
            if expected_token:
                auth_header = (request.headers.get("authorization") or "").strip()
                provided = (
                    auth_header[7:].strip()
                    if auth_header.lower().startswith("bearer ")
                    else ""
                )
                if not provided or not hmac.compare_digest(provided, expected_token):
                    return JSONResponse(
                        status_code=401,
                        content={
                            "code": "MCP_UNAUTHORIZED",
                            "message": "缺少或无效的 MCP 访问令牌",
                        },
                    )
        return await call_next(request)


def mount_mcp(app: FastAPI) -> _McpState | None:
    """把 MCP Streamable HTTP 端点挂载到现有 FastAPI 应用。"""
    global _state
    if not settings.mcp_enabled:
        logger.info("MCP 已禁用（MCP_ENABLED=false）")
        return None
    if _state is not None:
        return _state
    state = create_mcp_server(app)
    install_origin_guard(app)
    # 子应用内部路由为 settings.mcp_path；挂在根路径可避免 Mount 尾斜杠 307。
    app.mount("/", state.mcp.streamable_http_app())
    _state = state
    logger.info(
        "MCP 已挂载: POST %s（stateless / JSON 响应；监听地址由 uvicorn 启动参数决定）",
        settings.mcp_path,
    )
    return state


@asynccontextmanager
async def mcp_lifespan():
    """在 FastAPI lifespan 中托管 MCP 会话管理器与内部客户端。

    ``StreamableHTTPSessionManager.run()`` 内部使用 anyio TaskGroup，其
    cancel scope 必须在创建它的同一个 asyncio Task 中退出。FastAPI 正常
    部署时 lifespan 天然同任务，但 pytest 等场景可能在不同任务中触发
    teardown，因此把 run() 放进独立后台任务，确保进入/退出始终发生在
    同一个 Task 内；关闭时通过事件优雅停止。
    """
    state = _state
    if state is None:
        yield
        return
    session_manager = state.mcp.session_manager
    # run() 官方限制「单实例只能启动一次」；测试会重复进入 lifespan，
    # 关闭后重置标记以复用同一实例（单进程 / 单事件循环场景）。
    if getattr(session_manager, "_has_started", False):
        session_manager._has_started = False

    started = asyncio.Event()
    stop = asyncio.Event()
    errors: list[BaseException] = []

    async def _runner() -> None:
        try:
            async with session_manager.run():
                started.set()
                await stop.wait()
        except BaseException as exc:
            errors.append(exc)
            started.set()

    task = asyncio.create_task(_runner())
    await started.wait()
    if errors:
        with contextlib.suppress(BaseException):
            await task
        raise errors[0]
    try:
        yield
    finally:
        await state.client.aclose()
        stop.set()
        try:
            await task
        except BaseException:  # pragma: no cover - 关闭阶段不再抛出
            logger.exception("MCP 会话管理器关闭异常")
        if getattr(session_manager, "_has_started", False):
            session_manager._has_started = False


__all__ = [
    "create_mcp_server",
    "get_state",
    "install_origin_guard",
    "mcp_lifespan",
    "mount_mcp",
]
