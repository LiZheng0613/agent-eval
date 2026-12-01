"""MCP 工具注册入口与统一执行守卫。"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

from billing_qa.mcp.client import BackendError, InternalBackendClient
from billing_qa.mcp.formatter import (
    as_call_result,
    error_result,
    unexpected_error,
)
from billing_qa.mcp.schemas import McpToolResult

ToolFactory = Callable[[], Awaitable[McpToolResult]]


async def guarded(factory: ToolFactory, *, summary: str) -> Any:
    """执行工具逻辑并统一包装错误，返回 ``CallToolResult``。"""
    try:
        result = await factory()
    except BackendError as exc:
        result = error_result(exc, summary=f"{summary}失败：{exc.message}")
    except Exception as exc:
        result = unexpected_error(exc, summary=f"{summary}失败")
    return as_call_result(result)


def require(value: Any, message: str) -> Any:
    """必填参数校验：缺失时抛可恢复的业务错误。"""
    if value is None or (isinstance(value, (str, list, dict)) and len(value) == 0):
        raise BackendError(
            422,
            "VALIDATION_ERROR",
            message,
            hint="请补充必填参数后重试",
        )
    return value


def page_params(
    page: int, page_size: int, *, max_page_size: int = 50
) -> tuple[int, int]:
    """收敛分页参数，避免把非法值透传给后端。"""
    safe_page = max(1, int(page))
    safe_size = max(1, min(int(page_size), max_page_size))
    return safe_page, safe_size


def register_all_tools(mcp: Any, client: InternalBackendClient) -> None:
    """注册全部 33 个工具（7 个业务域）。"""
    from billing_qa.mcp.tools import (
        admin,
        cases,
        dashboard,
        executions,
        infra,
        ops,
        tasks,
    )

    dashboard.register(mcp, client)
    cases.register(mcp, client)
    tasks.register(mcp, client)
    executions.register(mcp, client)
    infra.register(mcp, client)
    ops.register(mcp, client)
    admin.register(mcp, client)


__all__ = ["guarded", "page_params", "register_all_tools", "require"]
