"""MCP 能力模块：与现有业务解耦的 Streamable HTTP 接入层。

对外仅导出 :func:`mount_mcp`（挂载端点）与 :func:`mcp_lifespan`
（FastAPI lifespan 托管），其余实现细节保持内部可见。
"""

from __future__ import annotations

from billing_qa.mcp.server import (
    create_mcp_server,
    get_state,
    install_origin_guard,
    mcp_lifespan,
    mount_mcp,
)

__all__ = [
    "create_mcp_server",
    "get_state",
    "install_origin_guard",
    "mcp_lifespan",
    "mount_mcp",
]
