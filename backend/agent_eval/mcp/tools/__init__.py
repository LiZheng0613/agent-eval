"""MCP 工具注册入口与统一执行守卫。"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager
from typing import Any

from agent_eval.core.context import (
    mcp_project_code_override_var,
    mcp_project_id_var,
    mcp_project_override_var,
    mcp_scopes_var,
    mcp_token_scope_type_var,
)
from agent_eval.mcp.client import BackendError, InternalBackendClient
from agent_eval.mcp.formatter import (
    as_call_result,
    error_result,
    unexpected_error,
)
from agent_eval.mcp.schemas import McpToolResult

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

    传 ``project_code`` 时会尽力解析真实 ``project.id`` 写入 ``mcp_project_id_var``，
    使两阶段确认指纹中的项目身份与请求头完全一致（P0-01）。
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
    if scope_type != "PROJECT":
        resolved_id = int(project_id) if project_id is not None else None
        if resolved_id is None and project_code:
            resolved_id = await _resolve_project_id_by_code(project_code)
        if resolved_id is not None:
            # USER / GLOBAL：本次调用期间视作绑定到目标项目，confirm_token 指纹与请求头一致。
            pid_token = mcp_project_id_var.set(resolved_id)
    try:
        yield
    finally:
        if pid_token is not None:
            mcp_project_id_var.reset(pid_token)
        mcp_project_code_override_var.reset(code_token)
        mcp_project_override_var.reset(id_token)


async def _resolve_project_id_by_code(project_code: str) -> int | None:
    """把项目编码解析为真实 ``project.id``；无数据库上下文时安全降级为 ``None``。"""
    try:
        from sqlalchemy import select

        from agent_eval.db.session import open_bypass_session
        from agent_eval.models.workspace import Project

        async with open_bypass_session() as db:
            return await db.scalar(
                select(Project.id).where(
                    Project.code == project_code,
                    Project.is_active.is_(True),
                )
            )
    except Exception:  # pragma: no cover - 无数据库 / 未迁移的纯逻辑测试
        return None


_GLOBAL_ONLY_TOOLS = frozenset(
    {"manage_access_and_audit", "manage_maintenance", "manage_ops_workers"}
)

#: 写 / 破坏性工具 → 所需写作用域（未申请则从 tools/list 动态隐藏）。
#: 值可为单个 scope，或「任一满足即可」的 scope 元组（统一审批工具跨多个审批域）。
_WRITE_TOOL_REQUIREMENTS: dict[str, str | tuple[str, ...]] = {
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
    # AUDIT-055：只读通知工具同样按 notification:read 裁剪，与 tools/call 保持一致。
    "list_notifications": "notification:read",
    "manage_ops_workers": "ops:workers:drain",
    "manage_access_and_audit": "audit:read",
    "manage_maintenance": "maintenance:read",
    # ARCH-009 P1-08：统一审批工具按任一审批域权限裁剪；只读 dashboard PAT
    # 不得在 tools/list 看到 / 调用它。
    "manage_approvals": (
        "case_flow:promote_approve",
        "domain:asset_write",
        "domain:members:manage",
        "project:members:manage",
        "env:manage_shared",
        "user:write",
        "domain:manage",
    ),
}

#: 工具入口的只读 / 写动作权限拆分（P2-01）。
_NOTIFICATION_READ_ACTIONS = frozenset(
    {
        "inbox",
        "mark_read",
        "mark_all_read",
        "catalog",
        "get_preferences",
        "list_channels",
        "get_matrix",
    }
)
_NOTIFICATION_WRITE_ACTIONS = frozenset(
    {
        "update_preferences",
        "upsert_matrix",
        "create_channel",
        "update_channel",
        "delete_channel",
        "test_channel",
    }
)


def _scope_allows(scopes: frozenset[str], permission: str) -> bool:
    if permission in scopes:
        return True
    return any(
        scope.endswith(":*") and permission.startswith(scope[:-1]) for scope in scopes
    )


_RESOURCE_REQUIREMENTS: dict[str, str | None] = {
    "my_projects": None,
    "my_inbox": "notification:read",
    "dashboard_overview": "dashboard:read",
    "environments": "environment:read",
    "models": "model:read",
    "prompts": "prompt:read",
    "calibers": "caliber:read",
    "capabilities": "capability:read",
    "case_detail": "case:read",
    "task_progress": "task:read",
    "execution_trace": "execution:read",
}


def filter_resources_for_token(resources: list[Any]) -> list[Any]:
    """AUDIT-055：``resources/list`` 按当前 PAT scopes 裁剪，避免隐藏资源仍可枚举。"""
    scope_type = (mcp_token_scope_type_var.get() or "").upper()
    if scope_type == "":
        return resources
    scopes = mcp_scopes_var.get()
    if scopes is None:
        return resources
    result: list[Any] = []
    for resource in resources:
        name = str(getattr(resource, "name", "") or "")
        required = _RESOURCE_REQUIREMENTS.get(name)
        if required is None or _scope_allows(scopes, required):
            result.append(resource)
    return result


def filter_tools_for_token(tools: list[Any]) -> list[Any]:
    """按当前 PAT 作用域类型与 scopes 动态裁剪 ``tools/list``。

    * ``USER`` / ``PROJECT``：隐藏平台专属工具，并按写工具所需 scope 过滤；
    * ``GLOBAL``：保留平台专属工具资格，但同样按 ``mcp_scopes_var`` 裁剪
      （仅持 ``dashboard:read`` 的全局令牌看不到审计 / Worker 高权工具，P2-10）；
    * 开发兼容模式（无 scope 类型）保持全量。
    """
    scope_type = (mcp_token_scope_type_var.get() or "").upper()
    if scope_type == "":
        return tools
    scopes = mcp_scopes_var.get()
    result: list[Any] = []
    for tool in tools:
        name = str(getattr(tool, "name", ""))
        if scope_type != "GLOBAL" and name in _GLOBAL_ONLY_TOOLS:
            continue
        if name == "manage_notifications":
            # 只读 PAT（notification:read）同样可见该工具；写动作由工具入口与后端校验
            # notification:subscribe_self（P2-01）。
            if scopes is not None and not (
                _scope_allows(scopes, "notification:read")
                or _scope_allows(scopes, "notification:subscribe_self")
            ):
                continue
            result.append(tool)
            continue
        required = _WRITE_TOOL_REQUIREMENTS.get(name)
        if required is not None and scopes is not None:
            accepted = (required,) if isinstance(required, str) else required
            if not any(_scope_allows(scopes, item) for item in accepted):
                continue
        result.append(tool)
    return result


def register_all_tools(mcp: Any, client: InternalBackendClient) -> None:
    """注册全部 35 个工具（7 个业务域）。"""
    from agent_eval.mcp.tools import (
        admin,
        approvals,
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
    approvals.register(mcp, client)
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
