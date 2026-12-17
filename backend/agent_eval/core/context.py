"""请求级当前用户与项目租户上下文。"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar, Token
from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class CurrentUser:
    id: int
    username: str
    display_name: str
    roles: frozenset[str]
    permissions: frozenset[str]
    is_admin: bool
    project_id: int | None = None
    project_stage: str | None = None
    token_scopes: frozenset[str] | None = None
    is_pat: bool = False
    # ARCH-001 §5.2：平台级权限独立保存，不受 X-Project-Id 项目上下文覆盖；PAT（PROJECT/USER）恒为空集
    platform_permissions: frozenset[str] = frozenset()
    # ARCH-001 §7：超管全局令牌 ae_adm_（持有人仍是活跃 SYSTEM_ADMIN 时生效）
    is_global_admin_token: bool = False
    # ARCH-001 §7：USER 令牌可选的项目白名单；None 表示跟随本人全部有权访问的项目
    allowed_project_ids: frozenset[int] | None = None
    # ARCH-001 §7：签发本次请求的 MCP / API 令牌 ID（sys_api_token.id），用于审计溯源
    token_id: int | None = None
    # ARCH-001 §7：PAT 作用域类型（PROJECT / USER / GLOBAL）；非 PAT 为 None
    token_scope_type: str | None = None

    @property
    def is_token(self) -> bool:
        """任何 MCP / API 令牌（PROJECT / USER / GLOBAL）。"""
        return self.is_pat


@dataclass(frozen=True, slots=True)
class ProjectContext:
    project_id: int
    stage: str | None = None


@dataclass(frozen=True, slots=True)
class ProjectInfo:
    id: int
    code: str
    stage: str
    domain_id: int


current_project_id_var: ContextVar[int | None] = ContextVar("current_project_id", default=None)
current_project_stage_var: ContextVar[str | None] = ContextVar("current_project_stage", default=None)
current_domain_id_var: ContextVar[int | None] = ContextVar("current_domain_id", default=None)
current_domain_code_var: ContextVar[str | None] = ContextVar("current_domain_code", default=None)
# ARCH-007 §3.2：用户级 PG RLS 上下文（notification_* 私有表校验 app.current_user_id）。
current_user_id_var: ContextVar[int | None] = ContextVar("current_user_id", default=None)
current_secret_values_var: ContextVar[frozenset[str]] = ContextVar(
    "current_secret_values", default=frozenset()
)
current_project_var: ContextVar[ProjectInfo | None] = ContextVar("current_project", default=None)
current_permissions_var: ContextVar[frozenset[str] | None] = ContextVar(
    "current_permissions", default=None
)
rls_bypass_var: ContextVar[bool] = ContextVar("rls_bypass", default=False)
# 当前请求是否具备对业务域（DOMAIN）共享资产的写权；由 PG RLS 与 ORM before_flush 共同校验。
can_write_domain_var: ContextVar[bool] = ContextVar("can_write_domain", default=False)
# MCP 项目级 PAT 透传上下文
mcp_token_var: ContextVar[str | None] = ContextVar("mcp_token", default=None)
mcp_project_id_var: ContextVar[int | None] = ContextVar("mcp_project_id", default=None)
mcp_scopes_var: ContextVar[frozenset[str] | None] = ContextVar("mcp_scopes", default=None)
# MCP 当前操作者（PAT 所属 user_id），用于把二次确认 token 绑定到具体用户
mcp_actor_id_var: ContextVar[int | None] = ContextVar("mcp_actor_id", default=None)
# ARCH-007 §6.1：PAT 作用域类型（PROJECT / USER / GLOBAL）与单次工具调用级项目覆盖。
mcp_token_scope_type_var: ContextVar[str | None] = ContextVar(
    "mcp_token_scope_type", default=None
)
mcp_project_override_var: ContextVar[int | None] = ContextVar(
    "mcp_project_override", default=None
)
mcp_project_code_override_var: ContextVar[str | None] = ContextVar(
    "mcp_project_code_override", default=None
)
# MCP-01 / MCP-06：签发本次 MCP 请求的令牌 ID（二次确认票据按令牌绑定）与 USER 令牌项目白名单
mcp_token_id_var: ContextVar[int | None] = ContextVar("mcp_token_id", default=None)
mcp_allowed_projects_var: ContextVar[frozenset[int] | None] = ContextVar(
    "mcp_allowed_projects", default=None
)
# MCP-05：本次工具调用实际生效的项目（连接绑定项目或单次调用显式指定的项目），用于返回值回显。
# ``mcp_effective_project_var`` 只在 project_scope 作用域内有效（退出即复位）；
# ``mcp_last_effective_project_var`` 由 guarded() 在每次工具调用开始时置为连接绑定项目、结束时复位，
# project_scope 在解析出生效项目后同步写入，供 guarded() 在工具逻辑返回后回显。
mcp_effective_project_var: ContextVar[int | None] = ContextVar(
    "mcp_effective_project", default=None
)
mcp_last_effective_project_var: ContextVar[int | None] = ContextVar(
    "mcp_last_effective_project", default=None
)
# MCP-02：连接头解析出的绑定项目（整个请求期间不变），供请求头拼装处判断「连接是否已绑定项目」。
# mcp_project_id_var 在单次调用内会被 project_scope 临时改写为显式指定的项目，不能用于该判断。
mcp_connection_project_var: ContextVar[int | None] = ContextVar(
    "mcp_connection_project", default=None
)
# MCP-07：进程内 MCP 客户端发起 REST 请求时置为 "mcp"，供审计区分调用通道（MCP / Web / 直接调用 REST）。
# 仅能由服务端代码在当前请求上下文内设置，外部请求头无法伪造。
mcp_internal_channel_var: ContextVar[str | None] = ContextVar(
    "mcp_internal_channel", default=None
)

# 日志全链路上下文：由统一 Formatter / ContextInjectionFilter 自动注入。
request_id_var: ContextVar[str | None] = ContextVar("request_id", default=None)
worker_id_var: ContextVar[str | None] = ContextVar("worker_id", default=None)
execution_id_var: ContextVar[int | None] = ContextVar("execution_id", default=None)
task_id_var: ContextVar[int | None] = ContextVar("task_id", default=None)

#: ``log_context`` 的省略哨兵：区分「未传参」与「显式传入 None 以清空」。
_UNSET = object()


@contextmanager
def project_context(
    project_id: int | None,
    stage: str | None = None,
    bypass_rls: bool = False,
    domain_id: int | None = None,
    domain_code: str | None = None,
    can_write_domain: bool = False,
) -> Iterator[ProjectContext]:
    """严格成对 reset 的事务上下文，避免协程复用导致租户串扰。"""
    pid_token: Token = current_project_id_var.set(project_id)
    stage_token: Token = current_project_stage_var.set(stage)
    domain_token: Token = current_domain_id_var.set(domain_id)
    domain_code_token: Token = current_domain_code_var.set(domain_code)
    project_token: Token = current_project_var.set(None)
    perms_token: Token = current_permissions_var.set(None)
    bypass_token: Token = rls_bypass_var.set(bypass_rls)
    cwd_token: Token = can_write_domain_var.set(can_write_domain)
    try:
        yield ProjectContext(project_id=project_id or 0, stage=stage)
    finally:
        can_write_domain_var.reset(cwd_token)
        rls_bypass_var.reset(bypass_token)
        current_permissions_var.reset(perms_token)
        current_project_var.reset(project_token)
        current_domain_code_var.reset(domain_code_token)
        current_domain_id_var.reset(domain_token)
        current_project_stage_var.reset(stage_token)
        current_project_id_var.reset(pid_token)


@contextmanager
def user_context(user_id: int | None) -> Iterator[int | None]:
    """严格成对 reset 的用户级 RLS 上下文（ARCH-007 私有表）。

    REST 认证依赖在请求入口写入；Cron / WebSocket / 测试可显式包裹短事务，
    确保 ``app.current_user_id`` 只在本作用域生效，退出立即复位。
    """
    token: Token = current_user_id_var.set(user_id)
    try:
        yield user_id
    finally:
        current_user_id_var.reset(token)


@contextmanager
def log_context(
    *,
    request_id: str | object | None = _UNSET,
    worker_id: str | object | None = _UNSET,
    project_id: int | object | None = _UNSET,
    domain_id: int | object | None = _UNSET,
    execution_id: int | object | None = _UNSET,
    task_id: int | object | None = _UNSET,
) -> Iterator[None]:
    """成对设置/复位日志链路上下文字段。

    仅对显式传入的参数执行 ``set``，因此支持在 Worker 内按单条执行叠加
    ``task_id`` / ``execution_id``，嵌套退出后外层 ``request_id`` / ``worker_id``
    仍然保留。每个字段独立记录 token，最后按相反顺序精确复位。
    """
    tokens: list[tuple[ContextVar[object], Token]] = []
    pairs: tuple[tuple[ContextVar[object], object], ...] = (
        (request_id_var, request_id),
        (worker_id_var, worker_id),
        (current_project_id_var, project_id),
        (current_domain_id_var, domain_id),
        (execution_id_var, execution_id),
        (task_id_var, task_id),
    )
    try:
        for var, value in pairs:
            if value is not _UNSET:
                tokens.append((var, var.set(value)))  # type: ignore[arg-type]
        yield
    finally:
        for var, token in reversed(tokens):
            var.reset(token)
