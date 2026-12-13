"""FastMCP 实例构建、Origin 防护与 FastAPI 挂载。

集成要点（对应 MCP_DESIGN.md 第 3.2 / 7 节）：

* ``stateless_http=True``：无状态抗重启，客户端无需保存会话；
* ``json_response=True``：直接返回 JSON，避免不必要的 SSE；
* ``streamable_http_path=settings.mcp_path``，并把 Starlette 子应用挂在根路径，
  这样 ``POST /mcp``（无尾斜杠）直接命中，不会产生 307 重定向；
* 由 FastAPI ``lifespan`` 托管 ``session_manager.run()``，并在关闭时释放
  ``InternalBackendClient``；
* 自行校验浏览器 ``Origin``：非法来源返回 403，无 ``Origin`` 的 CLI Agent 放行。

鉴权模型（ARCH-001 §7）：``/mcp`` 只接受用户绑定的安全令牌。

* ``PROJECT``（``ae_pat_``）：锁定单个项目，**默认推荐**；连接头可带 ``X-Project-Id``，
  任何跨项目请求头或工具参数都会被 ``MCP_PROJECT_LOCKED`` 拒绝；
* ``USER``（``ae_pat_``）：多项目令牌，受 ``allowed_project_ids`` 白名单约束。连接头带项目
  时同样强锁定；不带项目时每次调用项目级工具必须显式传入 ``project_id`` / ``project_code``，
  否则返回 ``MCP_PROJECT_REQUIRED``，绝不回退默认项目；
* ``GLOBAL``（``ae_adm_``）：仅 ``SYSTEM_ADMIN`` 可签发，按 ``scopes`` 收敛权限；连接未
  绑定项目时同样必须显式传入 ``project_id`` / ``project_code``，否则 ``MCP_PROJECT_REQUIRED``，
  避免静默落到默认项目。

个人令牌会剥离平台 / 域治理 / 项目管理权限；破坏性或高影响操作走两阶段 ``confirm_token``；
每次 ``tools/call`` 均落审计（不记录参数值）。``MCP_ALLOW_DEV_BYPASS`` 仅用于本地开发，
生产环境启动时会被拒绝。
"""

from __future__ import annotations

import asyncio
import contextlib
import hmac
import time
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any

from fastapi import FastAPI
from fastapi.responses import JSONResponse
from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings
from sqlalchemy import select

from agent_eval.core.config import settings
from agent_eval.core.context import (
    mcp_actor_id_var,
    mcp_allowed_projects_var,
    mcp_connection_project_var,
    mcp_project_id_var,
    mcp_scopes_var,
    mcp_token_id_var,
    mcp_token_scope_type_var,
    mcp_token_var,
)
from agent_eval.core.logging import get_logger
from agent_eval.mcp.client import BackendError, InternalBackendClient
from agent_eval.mcp.prompts import register_prompts
from agent_eval.mcp.resources import register_resources
from agent_eval.mcp.tools import (
    filter_resources_for_token,
    filter_tools_for_token,
    register_all_tools,
)

logger = get_logger(__name__)

_INSTRUCTIONS = (
    "企业级 AI Agent 自动化评测平台的 MCP 接入。可查询质量大盘、管理测试用例、"
    "创建并跟踪批量任务、读取全链路 Trace、导出报表，以及维护环境/模型/"
    "Prompt/口径/数据源/判分器/账号角色等平台资产。"
    "项目级工具需显式传入 project_id / project_code（或在 MCP 连接头绑定 X-Project-Id / "
    "X-Project-Code）；不确定目标项目时先调用 get_my_context 获取可访问项目清单。"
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
    """构建 FastMCP 实例并注册 42 Tools / 11 Resources / 6 Prompts。"""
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
    _install_dynamic_tool_filter(mcp)
    return _McpState(mcp=mcp, client=client)


def _install_dynamic_tool_filter(mcp: FastMCP) -> None:
    """ARCH-007 §6.2：``tools/list`` / ``resources/list`` 按令牌裁剪，``tools/call`` 同步 fail-closed。"""
    original = mcp.list_tools

    async def _filtered_list_tools():
        return filter_tools_for_token(await original())

    # FastMCP 在 __init__ 中已用 bound method 注册 handler；这里替换为过滤版本。
    mcp._mcp_server.list_tools()(_filtered_list_tools)

    # AUDIT-055：隐藏/无权工具在 tools/call 入口直接拒绝，与 tools/list 口径 100% 一致。
    original_call = mcp.call_tool

    async def _guarded_call_tool(name: str, arguments: dict[str, Any]):
        allowed = {str(tool.name) for tool in filter_tools_for_token(await original())}
        if name not in allowed:
            raise BackendError(
                403,
                "MCP_TOOL_FORBIDDEN",
                f"当前令牌无权调用工具 {name}",
                hint="请使用具备对应 scope 的个人访问令牌，或从 tools/list 选择可见工具",
            )
        started = time.perf_counter()
        result = await original_call(name, arguments)
        # MCP-07：每次工具调用落一条审计（工具名 / 参数名 / 生效项目 / 令牌 / 结果），不记录参数值。
        await _audit_tool_call(name, arguments, result, started)
        return result

    mcp._mcp_server.call_tool(validate_input=False)(_guarded_call_tool)

    # AUDIT-055：resources/list 同样按当前身份权限裁剪。
    original_resources = mcp.list_resources

    async def _filtered_list_resources():
        return filter_resources_for_token(await original_resources())

    mcp._mcp_server.list_resources()(_filtered_list_resources)

    # AUDIT-055：resources/templates/list 也必须与 resources/list 同口径裁剪，
    # 否则无 case:read 的 PAT 仍可通过模板枚举发现 case_detail 等高权资源。
    original_templates = mcp.list_resource_templates

    async def _filtered_list_resource_templates():
        return filter_resources_for_token(await original_templates())

    mcp._mcp_server.list_resource_templates()(_filtered_list_resource_templates)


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
            if request.method == "OPTIONS":
                # AUDIT-030：CORS 预检按规范不携带 Authorization，Origin 白名单校验通过
                # （或无 Origin）后直接交给 CORS 中间件返回 200 + Access-Control-Allow-*，
                # 不得被下方的鉴权分支拦成 401。
                return await call_next(request)
            expected_token = (
                "" if settings.is_production else (settings.mcp_auth_token or "").strip()
            )
            auth_header = (request.headers.get("authorization") or "").strip()
            provided = (
                auth_header[7:].strip()
                if auth_header.lower().startswith("bearer ")
                else ""
            )
            tokens = None
            if provided.startswith(("ae_pat_", "ae_adm_")):
                info = await _resolve_pat(provided)
                if info is None:
                    return JSONResponse(
                        status_code=401,
                        content={
                            "code": "MCP_PAT_INVALID",
                            "message": "令牌无效、已过期、已吊销或持有人已失效",
                        },
                    )
                _user_id, project_id, scopes, scope_type, token_id, allowed_projects = info
                if project_id is None:
                    # USER / GLOBAL 令牌：目标项目由调用方通过 X-Project-Id / X-Project-Code 指定，
                    # 后端按实时三层 RBAC 校验（未授权领域 403）。
                    raw_pid = (request.headers.get("x-project-id") or "").strip()
                    raw_code = (request.headers.get("x-project-code") or "").strip()
                    if raw_pid.isdigit():
                        project_id = int(raw_pid)
                    elif raw_code:
                        from agent_eval.db.session import SessionLocal as _SessionLocal
                        from agent_eval.models.workspace import Project as _Project

                        async with _SessionLocal() as _db:
                            project_id = await _db.scalar(
                                select(_Project.id).where(_Project.code == raw_code)
                            )
                    if (
                        scope_type == "USER"
                        and project_id is not None
                        and allowed_projects is not None
                        and int(project_id) not in allowed_projects
                    ):
                        # MCP-02：USER 令牌连接头指定的项目必须落在令牌白名单内，冲突即拒绝
                        return JSONResponse(
                            status_code=403,
                            content={
                                "code": "MCP_PROJECT_LOCKED",
                                "message": "连接指定的项目不在该令牌的项目白名单内",
                            },
                        )
                else:
                    # PROJECT 令牌锁死单项目：任何跨项目 Header 立即拒绝（SEC-05）。
                    raw_pid = (request.headers.get("x-project-id") or "").strip()
                    raw_code = (request.headers.get("x-project-code") or "").strip()
                    if raw_pid and (not raw_pid.isdigit() or int(raw_pid) != int(project_id)):
                        return JSONResponse(
                            status_code=403,
                            content={
                                "code": "MCP_PROJECT_LOCKED",
                                "message": "PROJECT 级令牌已锁定绑定项目，禁止跨项目访问",
                            },
                        )
                    if raw_code:
                        from agent_eval.db.session import SessionLocal as _SessionLocal
                        from agent_eval.models.workspace import Project as _Project

                        async with _SessionLocal() as _db:
                            code_project_id = await _db.scalar(
                                select(_Project.id).where(_Project.code == raw_code)
                            )
                        if code_project_id != project_id:
                            return JSONResponse(
                                status_code=403,
                                content={
                                    "code": "MCP_PROJECT_LOCKED",
                                    "message": "PROJECT 级令牌已锁定绑定项目，禁止跨项目访问",
                                },
                            )
                tokens = (
                    mcp_token_var.set(provided),
                    mcp_project_id_var.set(project_id),
                    mcp_scopes_var.set(scopes),
                    mcp_actor_id_var.set(int(_user_id)),
                    mcp_token_scope_type_var.set(scope_type),
                    mcp_token_id_var.set(token_id),
                    mcp_allowed_projects_var.set(allowed_projects),
                    mcp_connection_project_var.set(project_id),
                )
                try:
                    return await call_next(request)
                finally:
                    mcp_connection_project_var.reset(tokens[7])
                    mcp_allowed_projects_var.reset(tokens[6])
                    mcp_token_id_var.reset(tokens[5])
                    mcp_token_scope_type_var.reset(tokens[4])
                    mcp_actor_id_var.reset(tokens[3])
                    mcp_scopes_var.reset(tokens[2])
                    mcp_project_id_var.reset(tokens[1])
                    mcp_token_var.reset(tokens[0])
            if expected_token:
                if not provided or not hmac.compare_digest(provided, expected_token):
                    return JSONResponse(
                        status_code=401,
                        content={
                            "code": "MCP_UNAUTHORIZED",
                            "message": "缺少或无效的 MCP 访问令牌",
                        },
                    )
            elif settings.is_production or not settings.mcp_allow_dev_bypass:
                logger.warning("MCP 未携带 PAT 且未启用开发兼容，拒绝请求")
                return JSONResponse(
                    status_code=401,
                    content={
                        "code": "MCP_PAT_REQUIRED",
                        "message": "MCP 必须使用用户绑定令牌（Authorization: Bearer ae_pat_... / ae_adm_...）",
                    },
                )
        return await call_next(request)


async def _audit_tool_call(
    name: str, arguments: dict[str, Any], result: Any, started: float
) -> None:
    """MCP-07：记录一次 ``tools/call``；审计自身出错只记日志，不影响工具结果。"""
    try:
        from agent_eval.core.audit import record_mcp_tool_audit
        from agent_eval.core.context import mcp_actor_id_var, mcp_token_id_var

        structured = getattr(result, "structuredContent", None)
        structured = structured if isinstance(structured, dict) else {}
        error = structured.get("error")
        await record_mcp_tool_audit(
            actor_id=mcp_actor_id_var.get(),
            token_id=mcp_token_id_var.get(),
            project_id=(structured.get("project") or {}).get("id"),
            tool_name=name,
            arg_keys=list(arguments.keys()) if isinstance(arguments, dict) else [],
            ok=not bool(getattr(result, "isError", False)),
            error_code=error.get("code") if isinstance(error, dict) else None,
            # MCP-08：关闭脱敏的调用单独标记，便于审计检索明文凭据外泄面
            secret_unmasked=isinstance(arguments, dict)
            and arguments.get("mask_secrets") is False,
            elapsed_ms=(time.perf_counter() - started) * 1000,
        )
    except Exception:  # pragma: no cover - 审计失败不影响工具调用
        logger.exception("MCP 工具调用审计异常 tool=%s", name)


async def _resolve_pat(raw_token: str) -> tuple[
    int, int | None, frozenset[str], str, int | None, frozenset[int] | None
] | None:
    """校验 PROJECT / USER / GLOBAL 令牌。

    返回 ``(user_id, project_id|None, scopes, scope_type, token_id|None, allowed_project_ids|None)``。

    ARCH-001 §7：``ae_pat_`` 为项目锁定 / 个人多项目令牌；``ae_adm_`` 为超管全局令牌
    （仅当持有人仍是活跃 ``SYSTEM_ADMIN`` 时生效，降权 / 禁用立即 401）。
    ``token_id`` 用于二次确认票据按令牌绑定；``allowed_project_ids`` 为 USER 令牌白名单
    （``None`` 表示未声明，跟随本人全部有权项目）。
    """
    from agent_eval.core.security import (
        ADMIN_TOKEN_PREFIX,
        PAT_PREFIX,
        hash_api_token,
        normalize_allowed_project_ids,
        pat_last_used_due,
    )
    from agent_eval.db.base import now
    from agent_eval.db.session import SessionLocal
    from agent_eval.models.enums import UserStatus
    from agent_eval.models.user import SysRole, SysUser, sys_user_role
    from agent_eval.models.workspace import (
        AgentDomain,
        Project,
        ProjectMember,
        SysApiToken,
    )

    async with SessionLocal() as db:
        token = (
            await db.execute(
                select(SysApiToken).where(SysApiToken.token_hash == hash_api_token(raw_token))
            )
        ).scalar_one_or_none()
        if token is None or token.revoked_at is not None:
            return None
        if token.expires_at is not None and token.expires_at <= now():
            return None
        user = await db.get(SysUser, token.user_id)
        if user is None or user.status != UserStatus.ACTIVE.value:
            return None
        scope_type = (token.scope_type or "PROJECT").upper()
        scopes = frozenset(str(item) for item in (token.scopes or ()))
        if scope_type == "GLOBAL":
            if not raw_token.startswith(ADMIN_TOKEN_PREFIX) or raw_token.startswith(PAT_PREFIX):
                return None
            if not scopes:
                return None
            admin_role = (
                await db.execute(
                    select(SysRole.id)
                    .join(sys_user_role, sys_user_role.c.role_id == SysRole.id)
                    .where(
                        sys_user_role.c.user_id == token.user_id,
                        SysRole.code == "SYSTEM_ADMIN",
                        SysRole.status == "ACTIVE",
                    )
                )
            ).scalar_one_or_none()
            if admin_role is None:
                return None
            if pat_last_used_due(token.last_used_at):
                token.last_used_at = now()
                await db.commit()
            return user.id, None, scopes, "GLOBAL", int(token.id), None
        if not raw_token.startswith(PAT_PREFIX) or not scopes:
            return None
        if scope_type == "USER":
            # 个人多项目令牌：目标项目在每次 REST 调用时按实时三层 RBAC 校验
            if pat_last_used_due(token.last_used_at):
                token.last_used_at = now()
                await db.commit()
            return (
                user.id,
                None,
                scopes,
                "USER",
                int(token.id),
                normalize_allowed_project_ids(token.allowed_project_ids),
            )
        project = await db.get(Project, token.project_id) if token.project_id is not None else None
        if project is None or not project.is_active:
            return None
        domain = await db.get(AgentDomain, project.domain_id)
        if domain is None or not domain.is_active:
            return None
        # 人走失效：成员关系或项目角色被移除后 PAT 立即不可用（直属或域派生任一即可）。
        member_role = (
            await db.execute(
                select(SysRole.id)
                .join(ProjectMember, ProjectMember.role_id == SysRole.id)
                .where(
                    ProjectMember.project_id == token.project_id,
                    ProjectMember.user_id == token.user_id,
                    SysRole.status == "ACTIVE",
                    SysRole.scope == "PROJECT",
                )
            )
        ).scalar_one_or_none()
        if member_role is None:
            from agent_eval.core.project_scope import domain_derived_role_ids

            if not await domain_derived_role_ids(db, token.user_id, project.domain_id, project.stage):
                return None
        # P3-09：last_used_at 节流更新，避免每次 MCP 请求都写库
        if pat_last_used_due(token.last_used_at):
            token.last_used_at = now()
            await db.commit()
        return user.id, token.project_id, scopes, "PROJECT", int(token.id), None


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
