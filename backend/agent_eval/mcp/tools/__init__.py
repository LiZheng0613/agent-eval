"""MCP 工具注册入口与统一执行守卫。"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager
from typing import Any

from agent_eval.core.context import (
    mcp_allowed_projects_var,
    mcp_connection_project_var,
    mcp_effective_project_var,
    mcp_last_effective_project_var,
    mcp_project_code_override_var,
    mcp_project_id_var,
    mcp_project_override_var,
    mcp_scopes_var,
    mcp_token_scope_type_var,
)
from agent_eval.mcp.client import BackendError, InternalBackendClient
from agent_eval.mcp.confirm import ensure_confirmed
from agent_eval.mcp.formatter import (
    as_call_result,
    error_result,
    unexpected_error,
)
from agent_eval.mcp.project_echo import project_echo
from agent_eval.mcp.schemas import McpToolResult

ToolFactory = Callable[[], Awaitable[McpToolResult]]


async def guarded(factory: ToolFactory, *, summary: str) -> Any:
    """执行工具逻辑并统一包装错误，返回 ``CallToolResult``。

    结果中的 ``project`` 字段由本包装器统一回显本次调用实际生效的项目（MCP-05）：
    ``project_scope`` 在调用期间把生效项目写入 ``mcp_effective_project_var``，这里在
    工具逻辑返回后读取；不经 ``project_scope`` 的工具回显连接绑定项目。
    """
    default_token = mcp_last_effective_project_var.set(mcp_connection_project_var.get())
    try:
        result = await factory()
        if result.project is None:
            result.project = await project_echo()
    except BackendError as exc:
        result = error_result(exc, summary=f"{summary}失败：{exc.message}")
        result.project = await _echo_safely()
    except Exception as exc:
        result = unexpected_error(exc, summary=f"{summary}失败")
        result.project = await _echo_safely()
    finally:
        mcp_last_effective_project_var.reset(default_token)
    return as_call_result(result)


async def _echo_safely() -> dict[str, Any] | None:
    """失败结果同样回显生效项目；回显自身出错时忽略。"""
    try:
        return await project_echo()
    except Exception:  # pragma: no cover - project_echo 内部已兜底
        return None


def require(value: Any, message: str, *, min_value: int | None = None) -> Any:
    """必填参数校验：缺失时抛可恢复的业务错误。

    D-08：``min_value`` 用于正整数/范围校验，拒绝 0、负数、bool 与非整数，
    确保两阶段确认票据签发前即返回 422。
    """
    if min_value is not None:
        if (
            isinstance(value, bool)
            or not isinstance(value, int)
            or value < min_value
        ):
            raise BackendError(
                422,
                "VALIDATION_ERROR",
                message,
                hint="请补充合法参数后重试",
            )
        return value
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


#: D6-05 / R4-A10 / R5-A03：仅豁免自身即覆盖 / 销毁上下文且响应绝不回显密钥的动作
#: （delete / create_version / deprecate），避免与 unmask 指纹叠加消费同一 token。
#: R2-A38：replace_variables 响应可返回 value_plain 明文，不再豁免。
#: R4-A10：deprecate 资产序列化使用 reveal=False 不回显明文密钥，纳入豁免避免两层确认重复消费。
#: R5-A03：publish_to_domain 响应可回显环境 value_plain / BasicAuth 明文，不得豁免 unmask 确认。
UNMASK_EXEMPT_ACTIONS: frozenset[str] = frozenset(
    {"delete", "create_version", "deprecate"}
)


def unmask_required(mask_secrets: bool, action: str) -> bool:
    """``mask_secrets=False`` 是否需要 unmask 两阶段确认（删除 / 覆盖类动作豁免）。"""
    return mask_secrets is False and str(action) not in UNMASK_EXEMPT_ACTIONS


async def unmask_confirmation(
    *,
    tool_name: str,
    confirm_token: str | None,
    target: dict[str, Any],
    subject: str,
    extra_params: dict[str, Any] | None = None,
) -> McpToolResult | None:
    """MCP-08：调用方传入 ``mask_secrets=False`` 时强制两阶段确认。

    关闭脱敏意味着环境密码 / API Key / 原始报文中的凭据会以明文进入外部模型上下文，
    因此在读取任何数据之前先返回确认预览；返回 ``None`` 表示已确认，可以继续读取。
    后端是否真的返回明文仍由 ``environment:secret_read`` / ``model:secret_read`` 等权限决定。
    """
    async def _preview() -> Any:
        return {
            "mask_secrets": False,
            "target": target,
            "warning": "确认后返回的密钥 / 凭据为明文，将直接进入外部模型上下文",
        }

    params: dict[str, Any] = {"target": target, "mask_secrets": False}
    if extra_params:
        params.update(extra_params)
    return await ensure_confirmed(
        tool_name=tool_name,
        action="unmask_secrets",
        params=params,
        confirm_token=confirm_token,
        preview_factory=_preview,
        summary=f"关闭敏感信息掩码：{subject}的密钥 / 凭据将以明文返回给外部模型",
        hints=[
            "如只需核对配置结构，请保持 mask_secrets=True（默认掩码）",
            "后端仅在令牌持有 environment:secret_read / model:secret_read 等权限时才返回明文",
        ],
    )


def _set_effective_project(project_id: int | None) -> Any:
    """记录本次工具调用的生效项目。

    ``mcp_effective_project_var`` 仅在 ``project_scope`` 作用域内有效（退出即复位），
    供作用域内的二次确认文案使用；``mcp_last_effective_project_var`` 由 ``guarded()``
    在每次工具调用结束时复位，供工具逻辑返回后统一回显。
    """
    mcp_last_effective_project_var.set(project_id)
    return mcp_effective_project_var.set(project_id)


@asynccontextmanager
async def project_scope(
    project_id: int | None = None,
    project_code: str | None = None,
    *,
    project_required: bool = True,
):
    """单次工具调用级项目解析（ARCH-007 §6.1；MCP-02 / MCP-04 连接级强锁定）。

    * **连接头已绑定项目**（``PROJECT`` 令牌恒绑定；``USER`` / ``GLOBAL`` 令牌携带
      ``X-Project-Id`` / ``X-Project-Code`` 时绑定，``USER`` 强锁定）：``PROJECT`` /
      ``USER`` 禁止通过 ``project_id`` / ``project_code`` 参数切换到其他项目，冲突抛
      ``403 MCP_PROJECT_LOCKED``；``GLOBAL`` 仍可按参数切换目标项目；
    * **``USER`` / ``GLOBAL`` 令牌连接头未绑定项目**：调用项目级工具必须显式传入
      ``project_id`` 或 ``project_code``，否则抛 ``400 MCP_PROJECT_REQUIRED``，绝不回退
      ``DEFAULT_PROJECT_CODE``；``USER`` 显式指定的项目还必须落在令牌白名单内；
    * ``GLOBAL`` 超管令牌按显式项目（或连接头绑定项目）执行，未指定时同样
      ``MCP_PROJECT_REQUIRED``；开发兼容模式保持原有的单次覆盖语义。

    ``project_required=False`` 仅用于**用户级自服务工具**（通知收件箱 / 订阅管理）：这类工具的
    后端接口按用户隔离而不依赖项目上下文，未指定项目时不需要项目参数，``project_id`` 仅作为
    可选的过滤条件。

    传 ``project_code`` 时会尽力解析真实 ``project.id`` 写入 ``mcp_project_id_var``，
    使两阶段确认指纹中的项目身份与请求头完全一致（P0-01）。
    """
    scope_type = (mcp_token_scope_type_var.get() or "").upper()
    bound_project_id = mcp_project_id_var.get()
    connection_locked = scope_type in ("PROJECT", "USER") and bound_project_id is not None
    if project_id is None and project_code is None:
        if scope_type in ("USER", "GLOBAL") and bound_project_id is None and project_required:
            label = "个人多项目令牌" if scope_type == "USER" else "超管全局令牌"
            raise BackendError(
                400,
                "MCP_PROJECT_REQUIRED",
                f"{label}的当前连接未绑定项目，调用项目级工具必须显式传入 project_id 或 project_code",
                hint=(
                    "请先调用 get_my_context 查看可访问项目，再在工具参数中传入目标项目；"
                    "或在 MCP 连接头配置 X-Project-Id / X-Project-Code"
                ),
            )
        effective_token = _set_effective_project(bound_project_id)
        try:
            yield
        finally:
            mcp_effective_project_var.reset(effective_token)
        return
    if connection_locked:
        if project_id is not None and int(project_id) != int(bound_project_id):
            raise BackendError(
                403,
                "MCP_PROJECT_LOCKED",
                "当前连接已绑定项目，禁止通过 project_id 切换项目",
            )
        if project_code is not None:
            resolved_code_id = await _resolve_project_id_by_code(project_code)
            if resolved_code_id is None or int(resolved_code_id) != int(bound_project_id):
                raise BackendError(
                    403,
                    "MCP_PROJECT_LOCKED",
                    "当前连接已绑定项目，禁止通过 project_code 切换项目",
                )
        effective_token = _set_effective_project(int(bound_project_id))
        try:
            yield
        finally:
            mcp_effective_project_var.reset(effective_token)
        return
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
    resolved_id = int(project_id) if project_id is not None else None
    if resolved_id is None and project_code:
        resolved_id = await _resolve_project_id_by_code(project_code)
    allowed_projects = mcp_allowed_projects_var.get()
    if (
        scope_type == "USER"
        and allowed_projects is not None
        and resolved_id is not None
        and int(resolved_id) not in allowed_projects
    ):
        raise BackendError(
            403,
            "MCP_PROJECT_LOCKED",
            "目标项目不在该令牌的项目白名单内",
        )
    id_token = mcp_project_override_var.set(
        int(project_id) if project_id is not None else None
    )
    code_token = mcp_project_code_override_var.set(project_code)
    pid_token = None
    effective_token = None
    if scope_type != "PROJECT":
        if resolved_id is not None:
            # USER / GLOBAL：本次调用期间视作绑定到目标项目，confirm_token 指纹与请求头一致。
            pid_token = mcp_project_id_var.set(resolved_id)
        effective_token = _set_effective_project(resolved_id)
    try:
        yield
    finally:
        if effective_token is not None:
            mcp_effective_project_var.reset(effective_token)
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
    {"manage_access_and_audit", "manage_ops_workers"}
)

#: 写 / 破坏性工具 → 所需写作用域（未申请则从 tools/list 动态隐藏）。
#: 值可为单个 scope，或「任一满足即可」的 scope 元组。元组口径与后端各端点的
#: ``require_permission`` 对齐（MCP-11）：令牌只要能执行该工具的至少一个动作即可见，
#: 具体动作是否放行仍以后端为准。
_WRITE_TOOL_REQUIREMENTS: dict[str, str | tuple[str, ...]] = {
    "create_task": "task:create",
    # start / resume 需要 task:create；abort / stop_plan / schedule 需要 task:stop；重跑类需要 execution:retry
    "control_task": ("task:stop", "task:create", "execution:retry"),
    # schedule 需要 task:create；runtime-config 需要 task:stop
    "update_task_config": ("task:create", "task:stop"),
    # R1-A38：ai_draft/create 需要 case:create；update 需要 case:update；delete 需要 case:delete
    "manage_case": ("case:create", "case:update", "case:delete"),
    # verify_fact 需要 case:update；review 需要 case:review；freeze 需要 case:freeze；rollback 需要 case:rollback
    "manage_case_governance": (
        "case:update",
        "case:review",
        "case:freeze",
        "case:rollback",
    ),
    # list / diff 需要 case_flow:pull；ignore_upstream（R1-D09）需要 case:update 写权限
    "manage_case_flow": ("case_flow:pull", "case:update"),
    # 登记与分诊需要 candidate:triage；转正需要 candidate:promote；转交需提交流转单 case_flow:promote_submit
    "manage_candidate": (
        "candidate:triage",
        "candidate:promote",
        "case_flow:promote_submit",
    ),
    "debug_case_sandbox": "case:debug",
    # export 需要 case:export；正式导入需要 case:import
    "import_or_export_cases": ("case:import", "case:export"),
    # 标注接口允许 execution:annotate 或 execution:retry（R1-A38 口径与后端 require_any 对齐）
    "annotate_execution": ("execution:annotate", "execution:retry"),
    # R2-A34：后端 require_any(execution:retry, execution:annotate)
    "refresh_execution_telemetry": ("execution:retry", "execution:annotate"),
    "manage_environment": "environment:write",
    "manage_environment_variables_and_debug": "environment:write",
    # test action 需要 model:test，其余写动作需要 model:write
    "manage_model": ("model:write", "model:test"),
    # A2-07：manage_prompt 补齐 rollback 动作（requires prompt:rollback），
    # 可见性为 prompt:write 或 prompt:rollback 任一即可。
    "manage_prompt": ("prompt:write", "prompt:rollback"),
    "manage_caliber": "caliber:write",
    # 写/差量动作需要 capability:write；probe / execute_evidence 需要 capability:execute
    "manage_capability_and_datasource": ("capability:write", "capability:execute"),
    "manage_grader": "grader:run",
    "manage_telemetry_provider": "environment:write",
    "manage_notifications": "notification:subscribe_self",
    # drain_worker/drain_old 需要 ops:workers:drain；list_workers 需要 ops:workers:read；
    # storage_summary 需要 ops:platform:read
    "manage_ops_workers": (
        "ops:workers:drain",
        "ops:workers:read",
        "ops:platform:read",
    ),
    # 用户写/重置密码、角色写/分配与审计日志读取的并集
    # R2-A35：用户/角色只读查询 scope 同样纳入可见性并集
    "manage_access_and_audit": (
        "audit:read",
        "user:read",
        "user:write",
        "user:reset_password",
        "role:read",
        "role:write",
        "role:assign",
    ),
    # get_retention/preview_cleanup/list_runs 需要 maintenance:read；run_cleanup 需要 maintenance:write
    "manage_maintenance": ("maintenance:read", "maintenance:write"),
    # ARCH-009 P1-08：统一审批工具按任一审批域权限裁剪；只读 dashboard PAT
    # 不得在 tools/list 看到 / 调用它。含提交类与审批类动作权限并集。
    "manage_approvals": (
        "case_flow:promote_submit",
        "case_flow:promote_approve",
        "domain:asset_write",
        "domain:members:manage",
        "project:members:manage",
        "env:manage_shared",
        "user:write",
        "domain:manage",
        "prompt:write",
        "caliber:write",
        "capability:write",
        "model:write",
        "environment:write",
    ),
}

#: A4-06：只读 / 查询类工具 → 所需读作用域（逐个对齐后端路由的
#: ``require_module_access`` / ``require_permission`` / 导出预检口径），
#: 未满足时从 ``tools/list`` 隐藏，使工具列表与 ``tools/call`` 实际权限一致。
#:
#: 取值语义：
#: * ``None``：任意有效令牌均可调用（如 ``get_my_context`` 仅读本人身份/项目）；
#: * ``str``：需要该单个 scope（支持 ``module:*`` 通配）；
#: * ``tuple[str, ...]``：**全部** scope 均需满足（如 dashboard 同时调用
#:   ``/executions/*`` 与 ``/stats/*``；导出预检同时校验读权限与导出权限）；
#: * ``tuple[tuple[str, ...], ...]``：任一组合满足即可（每组内部为 AND），用于
#:   ``export_results`` 按 target 对应不同导出权限集合的混合入口。
#:
#: 读工具矩阵（18 个）：
#: * 大盘：get_dashboard_overview(execution:read+stats:read)、compare_environments(execution:read)、
#:   get_fact_stats(stats:read)、get_my_context(无)；
#: * 通知：list_notifications(notification:read)；
#: * 用例：search_cases / get_case_detail / get_case_revisions /
#:   get_case_trend_and_compare 均经 /cases 路由 require_module_access 读权限 case:read；
#: * 任务：list_tasks / get_task_progress / get_task_failures /
#:   get_task_failure_summary 均经 /tasks 路由 task:read；
#: * 执行：list_executions / get_execution_trace / get_execution_raw_excerpt
#:   均经 /executions 路由 execution:read；
#: * 导出：get_task_export_info 预检同时要求 task:read + task:export；
#:   export_results 按 target 为 task:read+task:export 或
#:   case:read+(execution:export|case:export)。
#: 读写混合工具仍由 ``_WRITE_TOOL_REQUIREMENTS`` 的合法写动作并集裁剪；
#: ``manage_notifications`` 在过滤器中按 notification:read / notification:subscribe_self 并集处理。
_READ_TOOL_REQUIREMENTS: dict[
    str,
    str | tuple[str, ...] | tuple[tuple[str, ...], ...] | None,
] = {
    "get_dashboard_overview": ("execution:read", "stats:read"),
    "compare_environments": "execution:read",
    "get_fact_stats": "stats:read",
    "get_my_context": None,
    "list_notifications": "notification:read",
    "search_cases": "case:read",
    "get_case_detail": "case:read",
    "get_case_revisions": "case:read",
    "get_case_trend_and_compare": "case:read",
    "list_tasks": "task:read",
    "get_task_progress": "task:read",
    "get_task_failures": "task:read",
    "list_executions": "execution:read",
    "get_execution_trace": "execution:read",
    "get_execution_raw_excerpt": "execution:read",
    "get_task_failure_summary": "task:read",
    "get_task_export_info": ("task:read", "task:export"),
    # target=task_results/task_rounds 需 task:read+task:export；
    # target=case_executions 需 case:read + (execution:export 或 case:export)。
    "export_results": (
        ("task:read", "task:export"),
        ("case:read", "execution:export"),
        ("case:read", "case:export"),
    ),
}


def _read_requirement_allows(
    scopes: frozenset[str],
    requirement: str | tuple[str, ...] | tuple[tuple[str, ...], ...] | None,
) -> bool:
    """A4-06：判断令牌 scopes 是否满足只读工具要求（AND / OR-of-AND）。"""
    if requirement is None:
        return True
    if isinstance(requirement, str):
        return _scope_allows(scopes, requirement)
    if not requirement:
        return True
    if all(isinstance(item, str) for item in requirement):
        return all(_scope_allows(scopes, str(item)) for item in requirement)
    for group in requirement:
        if isinstance(group, str):
            if _scope_allows(scopes, group):
                return True
        elif all(_scope_allows(scopes, str(item)) for item in group):
            return True
    return False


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


_RESOURCE_REQUIREMENTS: dict[str, str | tuple[str, ...] | None] = {
    "my_projects": None,
    "my_inbox": "notification:read",
    # R3-A20：dashboard_overview 实际调用 /executions/* 与 /stats/*，必须同时具备
    # execution:read 与 stats:read 才可见且可读（可见即可读 100% 一致）。
    "dashboard_overview": ("execution:read", "stats:read"),
    "environments": "environment:read",
    "models": "model:read",
    "prompts": "prompt:read",
    "calibers": "caliber:read",
    "capabilities": "capability:read",
    "case_detail": "case:read",
    "task_progress": "task:read",
    "task_failure_summary": "task:read",
    "execution_trace": "execution:read",
}


def filter_resources_for_token(resources: list[Any]) -> list[Any]:
    """AUDIT-055 / R3-A20：``resources/list`` 按当前 PAT scopes 裁剪，与读取权限对齐。"""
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
        if required is None:
            result.append(resource)
        elif isinstance(required, tuple):
            if all(_scope_allows(scopes, item) for item in required):
                result.append(resource)
        elif _scope_allows(scopes, required):
            result.append(resource)
    return result


def filter_tools_for_token(tools: list[Any]) -> list[Any]:
    """按当前 PAT 作用域类型与 scopes 动态裁剪 ``tools/list``。

    * ``USER`` / ``PROJECT``：隐藏平台专属工具，并按读写工具所需 scope 过滤；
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
        registered = False
        if name in _READ_TOOL_REQUIREMENTS:
            registered = True
            requirement = _READ_TOOL_REQUIREMENTS[name]
            if scopes is not None and not _read_requirement_allows(scopes, requirement):
                continue
        required = _WRITE_TOOL_REQUIREMENTS.get(name)
        if required is not None:
            registered = True
            if scopes is not None:
                accepted = (required,) if isinstance(required, str) else required
                if not any(_scope_allows(scopes, item) for item in accepted):
                    continue
        if not registered:
            # 观察 #4：受限令牌下未登记工具一律 fail-closed 隐藏，避免未来新增
            # 工具漏登记即默认放行；开发兼容模式（scope_type 为空）已在上面提前返回。
            continue
        result.append(tool)
    return result


def register_all_tools(mcp: Any, client: InternalBackendClient) -> None:
    """注册全部 42 个工具（7 个业务域、9 个工具模块）。"""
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
