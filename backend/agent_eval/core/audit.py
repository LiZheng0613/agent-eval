"""统一审计写入辅助（支持项目级与业务域级事件）。"""

from __future__ import annotations

import asyncio
import re
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from agent_eval.core.config import settings
from agent_eval.core.context import CurrentUser, mcp_internal_channel_var
from agent_eval.core.logging import get_logger
from agent_eval.core.secret_masker import (
    MASK,
    NON_SENSITIVE_KEY_EXACT,
    is_placeholder,
    is_sensitive_object_key,
    is_template_reference,
)
from agent_eval.db.session import current_project_id, open_bypass_session
from agent_eval.models.user import SysAuditLog

logger = get_logger(__name__)


# ---------------------------------------------------------------------- #
# 定长列安全截断（R2 FINAL-10）
# ---------------------------------------------------------------------- #
def audit_column_limits() -> dict[str, int]:
    """按 ``sys_audit_log`` ORM 定义推导各定长字符串列的宽度（与模型严格一致）。"""
    limits: dict[str, int] = {}
    for name, column in SysAuditLog.__table__.columns.items():
        length = getattr(column.type, "length", None)
        if isinstance(length, int):
            limits[name] = length
    return limits


#: (user_agent=512, ip=64, path=512, resource_id=64, action=64, resource=64, method=8, actor_username=64)
AUDIT_COLUMN_LIMITS: dict[str, int] = audit_column_limits()


def fit_audit_value(column: str, value: Any) -> Any:
    """把审计字段裁剪到列宽内；超长值直接截断，避免整条 INSERT 失败回滚业务事务。"""
    if value is None:
        return None
    limit = AUDIT_COLUMN_LIMITS.get(column)
    if limit is None or not isinstance(value, str):
        return value
    return value if len(value) <= limit else value[:limit]


def _with_token_id(detail: dict[str, Any] | None, token_id: int | None) -> dict[str, Any] | None:
    """MCP / API 令牌发起的写操作在审计 detail 中附带 ``token_id``（ARCH-001 §7 全链路溯源）。"""
    if token_id is None:
        return detail
    merged = dict(detail or {})
    merged.setdefault("token_id", int(token_id))
    return merged


_AUDIT_NON_SENSITIVE_KEYS: frozenset[str] = frozenset(
    {
        "token_id",
        "max_tokens",
        "min_tokens",
        "max_completion_tokens",
        "prompt_tokens",
        "completion_tokens",
        "total_tokens",
        "max_input_tokens",
        "max_output_tokens",
        "token_limit",
        "token_count",
        "tokens_limit",
        "cookies_template",
        "cookie_template",
        "cookie_jar_mode",
        "token_version",
        "timeout_seconds",
        "token_estimate",
        "estimated_tokens",
        "revoked_tokens",
        "revoked_credentials",
        "token_prefix",
        # R7-A03：LLM / 统计类 token 键与审批白名单保持同一口径
        "simulator_tokens",
        "judge_tokens",
        # R8-A04：补齐 judge 对称统计键
        "judge_prompt_tokens",
        "judge_completion_tokens",
        "simulator_prompt_tokens",
        "simulator_completion_tokens",
        "input_tokens",
        "output_tokens",
        "cached_tokens",
        "reasoning_tokens",
        "run_id",
        "project_id",
        "domain_id",
        "task_id",
        "execution_id",
        "case_id",
    }
)


def _normalized_audit_key(key: Any) -> str:
    return re.sub(r"[-_\s]", "", str(key or "")).lower()


_AUDIT_NON_SENSITIVE_NORMALIZED: frozenset[str] = frozenset(
    [_normalized_audit_key(item) for item in _AUDIT_NON_SENSITIVE_KEYS]
    + [_normalized_audit_key(item) for item in NON_SENSITIVE_KEY_EXACT]
)


def sanitize_audit_detail(detail: dict[str, Any] | None) -> dict[str, Any] | None:
    """统一审计 detail 脱敏（R4-A12 / R5-A08）。

    复用审批 ``redact_payload``（覆盖 ``request_variables`` / ``variables`` /
    ``semantic_diff`` / 敏感键与 diff_snapshots 敏感路径），并叠加 secret_masker
    的对象属性敏感键口径（不含 URL 泛化短键 ``key`` / ``sig``，保留
    ``gate_report.gates[].key`` 与口径 ``detail["key"]``）。保留非敏感字段供排障与 token_id 溯源。
    """
    if detail is None:
        return None
    from agent_eval.services.approvals.handlers.base import (
        is_non_sensitive_numeric_key,
        is_secret_key,
        redact_payload,
    )

    def _post(node: Any) -> Any:
        if isinstance(node, dict):
            cleaned: dict[str, Any] = {}
            for key, value in node.items():
                key_text = str(key)
                normalized = _normalized_audit_key(key_text)
                is_whitelisted_numeric = (
                    isinstance(value, (int, float))
                    and not isinstance(value, bool)
                    and is_non_sensitive_numeric_key(key_text)
                )
                is_maskable_value = isinstance(value, (str, dict, list)) or (
                    isinstance(value, (int, float)) and not isinstance(value, bool)
                )
                if (
                    normalized not in _AUDIT_NON_SENSITIVE_NORMALIZED
                    and not is_whitelisted_numeric
                    and not isinstance(value, bool)
                    and is_maskable_value
                    and value not in (None, "")
                    and not is_placeholder(value)
                    and not is_template_reference(value)
                    and (is_secret_key(key_text) or is_sensitive_object_key(key_text))
                ):
                    cleaned[key_text] = MASK
                else:
                    cleaned[key_text] = _post(value)
            return cleaned
        if isinstance(node, list):
            return [_post(item) for item in node]
        return node

    raw = redact_payload(dict(detail))
    result = _post(raw)
    return result if isinstance(result, dict) else {}


def write_audit(
    db: AsyncSession,
    *,
    project_id: int | None,
    domain_id: int | None = None,
    user: CurrentUser | None,
    action: str,
    resource: str,
    resource_id: int | str,
    detail: dict[str, Any] | None = None,
    method: str | None = None,
    path: str | None = None,
    ip: str | None = None,
    user_agent: str | None = None,
    status_code: int | None = None,
    success: bool = True,
    actor_id: int | None = None,
    actor_username: str | None = None,
    token_id: int | None = None,
) -> SysAuditLog:
    resolved_token_id = token_id if token_id is not None else (user.token_id if user is not None else None)
    row = SysAuditLog(
        project_id=project_id,
        domain_id=domain_id,
        actor_id=(user.id if user is not None else actor_id),
        actor_username=fit_audit_value(
            "actor_username",
            user.username if user is not None else (actor_username or "system"),
        ),
        action=fit_audit_value("action", action),
        resource=fit_audit_value("resource", resource),
        resource_id=fit_audit_value("resource_id", str(resource_id)),
        method=fit_audit_value("method", method),
        path=fit_audit_value("path", path),
        ip=fit_audit_value("ip", ip),
        user_agent=fit_audit_value("user_agent", user_agent),
        status_code=status_code,
        success=success,
        detail=_with_token_id(sanitize_audit_detail(detail), resolved_token_id),
    )
    db.add(row)
    return row


# ---------------------------------------------------------------------- #
# 声明式写操作审计（P2-15）：任务 / 环境 / 工作空间的关键写接口统一落审计
# ---------------------------------------------------------------------- #
#: (路径正则, resource, action)。按顺序首个命中生效；未命中的写请求不审计。
AUDITED_MUTATION_RULES: tuple[tuple[re.Pattern[str], str, str], ...] = (
    (re.compile(r"^/tasks/?$"), "task", "task.create"),
    (re.compile(r"^/tasks/(\d+)/start$"), "task", "task.start"),
    (re.compile(r"^/tasks/(\d+)/run-now$"), "task", "task.run_now"),
    (re.compile(r"^/tasks/(\d+)/schedule$"), "task", "task.update_schedule"),
    (re.compile(r"^/tasks/(\d+)/runtime-config$"), "task", "task.update_runtime_config"),
    (re.compile(r"^/tasks/(\d+)/abort$"), "task", "task.abort"),
    (re.compile(r"^/tasks/(\d+)/stop-plan$"), "task", "task.stop_plan"),
    (re.compile(r"^/tasks/(\d+)/retry-failed$"), "task", "task.retry_failed"),
    (re.compile(r"^/tasks/(\d+)/continue-rounds$"), "task", "task.continue_rounds"),
    (re.compile(r"^/tasks/(\d+)/resume$"), "task", "task.resume"),
    (re.compile(r"^/tasks/(\d+)/cases/retry$"), "task", "task.retry_cases"),
    (re.compile(r"^/tasks/(\d+)/cases/\d+/retry$"), "task", "task.retry_case"),
    (re.compile(r"^/tasks/(\d+)/?$"), "task", "task.write"),
    (re.compile(r"^/environments/?$"), "environment", "environment.create"),
    (re.compile(r"^/environments/(\d+)/variables$"), "environment", "environment.replace_variables"),
    (re.compile(r"^/environments/(\d+)/archive$"), "environment", "environment.archive"),
    (re.compile(r"^/environments/(\d+)/unarchive$"), "environment", "environment.unarchive"),
    (re.compile(r"^/environments/(\d+)/?$"), "environment", "environment.write"),
    (re.compile(r"^/workspaces/domains/?$"), "domain", "domain.create"),
    (re.compile(r"^/workspaces/domains/(\d+)/?$"), "domain", "domain.write"),
    (re.compile(r"^/workspaces/domains/(\d+)/members/?$"), "domain_member", "domain.member_add"),
    (re.compile(r"^/workspaces/domains/(\d+)/members/\d+/?$"), "domain_member", "domain.member_write"),
    (re.compile(r"^/workspaces/domains/(\d+)/invites/?$"), "project_invite", "domain.invite_create"),
    (re.compile(r"^/workspaces/domains/(\d+)/invites/\d+/?$"), "project_invite", "domain.invite_revoke"),

    (re.compile(r"^/workspaces/projects/?$"), "project", "project.create"),
    (re.compile(r"^/workspaces/projects/(\d+)/?$"), "project", "project.write"),
    (re.compile(r"^/workspaces/projects/(\d+)/members/?$"), "project_member", "project.member_add"),
    (re.compile(r"^/workspaces/projects/(\d+)/members/\d+/?$"), "project_member", "project.member_write"),
    (re.compile(r"^/workspaces/projects/(\d+)/member-candidates$"), "project_member", "project.member_candidates"),
    (re.compile(r"^/workspaces/projects/(\d+)/tokens/?$"), "project_token", "project.token_create"),
    (re.compile(r"^/workspaces/projects/(\d+)/tokens/\d+/?$"), "project_token", "project.token_revoke"),
    (re.compile(r"^/workspaces/projects/(\d+)/invites/?$"), "project_invite", "project.invite_create"),
    (re.compile(r"^/workspaces/projects/(\d+)/invites/\d+/?$"), "project_invite", "project.invite_revoke"),
    # ARCH-001 §9.1 / §9.3：自助注册、个人令牌、邀请码兑换
    (re.compile(r"^/auth/register$"), "auth", "auth.register"),
    (re.compile(r"^/auth/tokens/?$"), "sys_api_token", "token.create"),
    (re.compile(r"^/auth/tokens/\d+/?$"), "sys_api_token", "token.revoke"),
    (re.compile(r"^/users/(\d+)/domain-roles$"), "user", "user.set_domain_roles"),
    (re.compile(r"^/workspaces/invites/redeem$"), "project_invite", "invite.redeem"),
    # R2 FINAL-28：手动 / 全平台数据清理属于破坏性写操作，必须落审计
    # （与 api/v1/ops.py 实际路由 ``/ops/maintenance/cleanup/run`` 严格一致）
    (re.compile(r"^/maintenance/cleanup/run$"), "maintenance_run", "maintenance.cleanup"),
    (re.compile(r"^/ops/maintenance/cleanup/run$"), "maintenance_run", "ops.cleanup"),
    # MCP-07：用例 / 执行标注 / 统一审批 / 用例流转 / 候选池的写操作同样必须落审计
    (re.compile(r"^/cases/import$"), "case", "case.import"),
    (re.compile(r"^/cases/(\d+)/rollback$"), "case", "case.rollback"),
    (re.compile(r"^/cases/(\d+)/?$"), "case", "case.write"),
    (re.compile(r"^/cases/?$"), "case", "case.create"),
    (re.compile(r"^/executions/(\d+)/annotation$"), "execution", "execution.annotate"),
    (re.compile(r"^/approvals/(\d+)/approve$"), "approval_request", "approval.approve"),
    (re.compile(r"^/approvals/(\d+)/reject$"), "approval_request", "approval.reject"),
    (
        re.compile(r"^/approvals/(\d+)/request-changes$"),
        "approval_request",
        "approval.request_changes",
    ),
    (re.compile(r"^/approvals/(\d+)/withdraw$"), "approval_request", "approval.withdraw"),
    (re.compile(r"^/approvals/(\d+)/resubmit$"), "approval_request", "approval.resubmit"),
    (re.compile(r"^/approvals/?$"), "approval_request", "approval.submit"),
    (
        re.compile(r"^/case-flow/cases/(\d+)/(sync-upstream|ignore-upstream)$"),
        "case_flow",
        "case_flow.write",
    ),
    # D6-01：候选转交 DEV 的旧 MCP 路径从未注册为 REST 路由，
    # 候选转交统一走 POST /approvals（kind=CASE_TRANSFER），死正则已移除。
    (re.compile(r"^/candidates/(\d+)/promote$"), "case_candidate", "candidate.promote"),
    (re.compile(r"^/candidates/(\d+)/reject$"), "case_candidate", "candidate.reject"),
    (re.compile(r"^/candidates/(\d+)/?$"), "case_candidate", "candidate.write"),
    (re.compile(r"^/candidates/?$"), "case_candidate", "candidate.create"),
)

MUTATING_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})

#: 调用通道：MCP 工具经进程内客户端发起的请求记为 ``mcp``，其余（Web / 直接调用 REST）为 ``rest``
CHANNEL_MCP = "mcp"
CHANNEL_REST = "rest"
#: 预留的内部通道请求头名。当前实现以进程内 ContextVar 作为唯一可信来源；
#: 该请求头由最外层中间件无条件剥离，外部客户端无法伪造调用通道。
CHANNEL_HEADER = "x-agent-eval-channel"


def request_channel() -> str:
    """当前请求的调用通道：仅进程内 MCP 客户端设置的 ContextVar 可信。"""
    return mcp_internal_channel_var.get() or CHANNEL_REST


def strip_channel_header(request: Any) -> None:
    """剥离外部请求携带的内部通道头（防伪造）；仅供最外层中间件调用。"""
    headers = request.scope.get("headers") or []
    if any(key.lower() == CHANNEL_HEADER.encode() for key, _value in headers):
        request.scope["headers"] = [
            (key, value)
            for key, value in headers
            if key.lower() != CHANNEL_HEADER.encode()
        ]


async def record_mcp_tool_audit(
    *,
    actor_id: int | None,
    token_id: int | None,
    project_id: int | None,
    tool_name: str,
    arg_keys: list[str],
    ok: bool,
    error_code: str | None,
    secret_unmasked: bool = False,
    elapsed_ms: float | None = None,
) -> None:
    """MCP ``tools/call`` 审计（MCP-07）：每次工具调用记录工具名、参数名、生效项目、令牌与结果。

    ``detail`` **只记录参数名列表，绝不记录参数值**，防止密钥 / 敏感内容落库。
    独立事务写入；审计失败只记日志，绝不影响工具调用本身。
    """
    try:
        async with open_bypass_session() as db:
            actor_username = None
            if actor_id is not None:
                from agent_eval.models.user import SysUser

                row = await db.get(SysUser, int(actor_id))
                actor_username = row.username if row is not None else None
            detail: dict[str, Any] = {
                "tool_name": tool_name,
                "arg_keys": sorted(str(key) for key in arg_keys),
                "project_id": project_id,
                "token_id": token_id,
                "channel": CHANNEL_MCP,
                "ok": bool(ok),
                "error_code": error_code,
                "secret_unmasked": bool(secret_unmasked),
            }
            if elapsed_ms is not None:
                detail["elapsed_ms"] = round(float(elapsed_ms), 2)
            write_audit(
                db,
                project_id=project_id,
                user=None,
                actor_id=actor_id,
                actor_username=actor_username or "anonymous",
                token_id=token_id,
                action="mcp.tool.call",
                resource="mcp_tool",
                resource_id=tool_name,
                detail=detail,
                method="MCP",
                path=f"tools/call/{tool_name}",
                success=bool(ok),
            )
            await db.commit()
    except Exception:
        logger.exception(
            "MCP 工具调用审计落库失败 tool=%s project=%s", tool_name, project_id
        )


def match_mutation_rule(method: str, path: str) -> tuple[str, str, str] | None:
    """返回 (resource, resource_id, action)；非写请求或未登记路径返回 None。"""
    if method.upper() not in MUTATING_METHODS:
        return None
    normalized = "/" + path.strip("/")
    for pattern, resource, action in AUDITED_MUTATION_RULES:
        match = pattern.match(normalized)
        if match is None:
            continue
        resource_id = match.group(1) if match.lastindex else "-"
        return resource, resource_id, action
    return None


async def record_mutation_audit(
    *,
    actor_id: int | None,
    actor_username: str,
    project_id: int | None,
    resource: str,
    resource_id: str,
    action: str,
    method: str,
    path: str,
    status_code: int,
    token_id: int | None = None,
    channel: str = CHANNEL_REST,
) -> None:
    """独立事务写入审计；审计失败只记日志，绝不影响业务请求。"""
    try:
        async with open_bypass_session() as db:
            write_audit(
                db,
                project_id=project_id,
                user=None,
                actor_id=actor_id,
                actor_username=actor_username,
                token_id=token_id,
                action=action,
                resource=resource,
                resource_id=resource_id,
                detail={
                    "method": method,
                    "status_code": status_code,
                    "channel": channel,
                },
                method=method,
                path=path,
                success=200 <= status_code < 400,
            )
            await db.commit()
    except Exception:
        logger.exception("写操作审计落库失败 action=%s path=%s", action, path)


async def record_cleanup_audit(
    *,
    actor_id: int | None,
    actor_username: str,
    project_id: int | None,
    scope: str,
    run_id: int,
    dry_run: bool,
    categories: list[str] | set[str] | tuple[str, ...],
    trigger: str,
    path: str,
) -> None:
    """手动 / 全平台数据清理的详尽审计（R2 FINAL-28，对齐 DATA_RETENTION_AND_CLEANUP_DESIGN §4）。

    独立事务写入，记录 ``run_id`` / ``dry_run`` / ``categories`` / ``project_id`` /
    ``scope`` / ``trigger``；``actor_id`` 缺省时按 ``actor_username`` 回查；
    审计失败只记日志，绝不影响清理请求本身。
    """
    try:
        async with open_bypass_session() as db:
            resolved_actor_id = actor_id
            if resolved_actor_id is None and actor_username:
                from agent_eval.models.user import SysUser

                resolved_actor_id = await db.scalar(
                    select(SysUser.id).where(
                        func.lower(SysUser.username) == actor_username.strip().lower()
                    )
                )
                resolved_actor_id = (
                    int(resolved_actor_id) if resolved_actor_id is not None else None
                )
            write_audit(
                db,
                project_id=project_id,
                user=None,
                actor_id=resolved_actor_id,
                actor_username=actor_username,
                action="maintenance:cleanup",
                resource="maintenance_run",
                resource_id=run_id,
                detail={
                    "run_id": run_id,
                    "dry_run": bool(dry_run),
                    "categories": sorted(str(item) for item in categories),
                    "project_id": project_id,
                    "scope": scope,
                    "trigger": trigger,
                },
                method="POST",
                path=path,
                success=True,
            )
            await db.commit()
    except Exception:
        logger.exception("数据清理审计落库失败 run_id=%s scope=%s", run_id, scope)


def _actor_from_request(request: Any) -> tuple[int | None, str, int | None]:
    """解析操作者：(actor_id, actor_username, token_id)。

    优先读取鉴权依赖挂到 ``request.state.current_user`` 的 ``CurrentUser``（已完整校验
    账号状态 / token_version / 令牌哈希），MCP 令牌（``ae_pat_`` / ``ae_adm_``）由此
    得到真实 ``actor_id`` / ``actor_username`` / ``token_id``，而不再落为 ``anonymous``。
    """
    resolved = getattr(getattr(request, "state", None), "current_user", None)
    resolved_id = getattr(resolved, "id", None)
    if isinstance(resolved_id, int) and resolved_id > 0:
        username = str(getattr(resolved, "username", "") or "unknown")
        token_id = getattr(resolved, "token_id", None)
        return resolved_id, username, (int(token_id) if isinstance(token_id, int) else None)
    header = str(request.headers.get("authorization") or "")
    token = header[7:] if header.lower().startswith("bearer ") else ""
    if not token:
        return None, "anonymous", None
    payload_raw = token
    try:
        from agent_eval.core.security import decode_access_token

        payload = decode_access_token(payload_raw)
    except Exception:
        return None, "anonymous", None
    subject = str(payload.get("sub") or "")
    username = str(payload.get("username") or subject or "unknown")
    actor_id = int(subject) if subject.isascii() and subject.isdigit() else None
    return actor_id, username, None


def _project_id_from_request(request: Any) -> int | None:
    raw = str(request.headers.get("x-project-id") or "").strip()
    return int(raw) if raw.isdigit() else None


async def audit_mutation_middleware(request: Any, call_next: Any) -> Any:
    """声明式写操作审计中间件：命中的写请求在响应后异步落一条 audit_log。"""
    response = await call_next(request)
    path = str(getattr(request.url, "path", "") or "")
    method = str(request.method or "")
    prefix = settings.api_prefix
    if not path.startswith(prefix):
        return response
    relative = path[len(prefix) :]
    rule = match_mutation_rule(method, relative)
    if rule is None:
        return response
    resource, resource_id, action = rule
    status_code = int(getattr(response, "status_code", 0) or 0)
    actor_id, actor_username, token_id = await asyncio.to_thread(_actor_from_request, request)
    project_id = current_project_id() or _project_id_from_request(request)
    await record_mutation_audit(
        actor_id=actor_id,
        actor_username=actor_username,
        project_id=project_id,
        resource=resource,
        resource_id=resource_id,
        action=action,
        method=method,
        path=relative,
        status_code=status_code,
        token_id=token_id,
        channel=request_channel(),
    )
    return response
