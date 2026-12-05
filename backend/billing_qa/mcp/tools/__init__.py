"""MCP 工具注册入口与统一执行守卫。"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager
from typing import Any

from billing_qa.core.context import (
    mcp_project_code_override_var,
    mcp_project_id_var,
    mcp_project_override_var,
    mcp_scopes_var,
    mcp_token_scope_type_var,
)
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


@asynccontextmanager
async def project_scope(
    project_id: int | None = None, project_code: str | None = None
):
    """单次工具调用级项目切换（ARCH-007 §6.1）。

    ``PROJECT`` 令牌越权切换立即抛 ``403 MCP_PROJECT_LOCKED``；``USER`` / ``GLOBAL``
    令牌临时覆盖 ``X-Project-Id`` / ``X-Project-Code``，退出即 reset 防协程串号。
    """
    if project_id is None and project_code is None:
        yield
        return
    scope_type = (mcp_token_scope_type_var.get() or "").upper()
    bound_project_id = mcp_project_id_var.get()
    if scope_type == "PROJECT":
        if project_id is not None and int(project_id) != int(bound_project_id or -1):
            raise BackendError(
                403,
                "MCP_PROJECT_LOCKED",
                "PROJECT 级令牌已锁定绑定项目，禁止通过 project_id 切换项目",
            )
        if project_code is not None:
            raise BackendError(
                403,
                "MCP_PROJECT_LOCKED",
                "PROJECT 级令牌已锁定绑定项目，禁止通过 project_code 切换项目",
            )
    id_token = mcp_project_override_var.set(
        int(project_id) if project_id is not None else None
    )
    code_token = mcp_project_code_override_var.set(project_code)
    pid_token = None
    if scope_type != "PROJECT" and project_id is not None:
        # USER / GLOBAL：本次调用期间视作绑定到目标项目，confirm_token 指纹与请求头一致。
        pid_token = mcp_project_id_var.set(int(project_id))
    try:
        yield
    finally:
        if pid_token is not None:
            mcp_project_id_var.reset(pid_token)
        mcp_project_code_override_var.reset(code_token)
        mcp_project_override_var.reset(id_token)


_GLOBAL_ONLY_TOOLS = frozenset(
    {"manage_access_and_audit", "manage_maintenance", "manage_ops_workers"}
)

#: 写 / 破坏性工具 → 所需写作用域（未申请则从 tools/list 动态隐藏）。
_WRITE_TOOL_REQUIREMENTS: dict[str, str] = {
    "create_task": "task:create",
    "control_task": "task:stop",
    "update_task_config": "task:create",
    "manage_case": "case:update",
    "manage_case_governance": "case:review",
    "manage_case_flow": "case:read",
    "manage_candidate": "candidate:triage",
    "debug_case_sandbox": "case:debug",
    "import_or_export_cases": "case:import",
    "annotate_execution": "execution:annotate",
    "refresh_execution_telemetry": "execution:retry",
    "manage_environment": "environment:write",
    "manage_environment_variables_and_debug": "environment:write",
    "manage_model": "model:write",
    "manage_prompt": "prompt:write",
    "manage_caliber": "caliber:write",
    "manage_capability_and_datasource": "capability:write",
    "manage_grader": "grader:run",
    "manage_telemetry_provider": "environment:write",
    "manage_notifications": "notification:subscribe_self",
    "manage_ops_workers": "ops:workers:drain",
}


def _scope_allows(scopes: frozenset[str], permission: str) -> bool:
    if permission in scopes:
        return True
    return any(
        scope.endswith(":*") and permission.startswith(scope[:-1]) for scope in scopes
    )


def filter_tools_for_token(tools: list[Any]) -> list[Any]:
    """按当前 PAT 作用域类型与 scopes 动态裁剪 ``tools/list``。"""
    scope_type = (mcp_token_scope_type_var.get() or "").upper()
    if scope_type in {"", "GLOBAL"}:
        return tools
    scopes = mcp_scopes_var.get()
    result: list[Any] = []
    for tool in tools:
        name = str(getattr(tool, "name", ""))
        if name in _GLOBAL_ONLY_TOOLS:
            continue
        required = _WRITE_TOOL_REQUIREMENTS.get(name)
        if required is not None and scopes is not None and not _scope_allows(scopes, required):
            continue
        result.append(tool)
    return result


def register_all_tools(mcp: Any, client: InternalBackendClient) -> None:
    """注册全部 35 个工具（7 个业务域）。"""
    from billing_qa.mcp.tools import (
        admin,
        case_flow,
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
    case_flow.register(mcp, client)
    infra.register(mcp, client)
    ops.register(mcp, client)
    admin.register(mcp, client)


__all__ = [
    "filter_tools_for_token",
    "guarded",
    "page_params",
    "project_scope",
    "register_all_tools",
    "require",
]
