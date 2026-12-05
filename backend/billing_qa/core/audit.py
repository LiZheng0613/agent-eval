"""统一审计写入辅助（支持项目级与业务域级事件）。"""

from __future__ import annotations

import asyncio
import re
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from billing_qa.core.config import settings
from billing_qa.core.context import CurrentUser
from billing_qa.core.logging import get_logger
from billing_qa.db.session import current_project_id, open_bypass_session
from billing_qa.models.user import SysAuditLog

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
        success=success,
        detail=_with_token_id(detail, resolved_token_id),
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
    (re.compile(r"^/workspaces/domains/(\d+)/join-requests/?$"), "project_join_request", "domain.join_request"),
    (re.compile(r"^/workspaces/projects/?$"), "project", "project.create"),
    (re.compile(r"^/workspaces/projects/(\d+)/?$"), "project", "project.write"),
    (re.compile(r"^/workspaces/projects/(\d+)/members/?$"), "project_member", "project.member_add"),
    (re.compile(r"^/workspaces/projects/(\d+)/members/\d+/?$"), "project_member", "project.member_write"),
    (re.compile(r"^/workspaces/projects/(\d+)/member-candidates$"), "project_member", "project.member_candidates"),
    (re.compile(r"^/workspaces/projects/(\d+)/tokens/?$"), "project_token", "project.token_create"),
    (re.compile(r"^/workspaces/projects/(\d+)/tokens/\d+/?$"), "project_token", "project.token_revoke"),
    (re.compile(r"^/workspaces/projects/(\d+)/invites/?$"), "project_invite", "project.invite_create"),
    (re.compile(r"^/workspaces/projects/(\d+)/invites/\d+/?$"), "project_invite", "project.invite_revoke"),
    (re.compile(r"^/workspaces/projects/(\d+)/join-requests/?$"), "project_join_request", "project.join_request"),
    # ARCH-001 §9.1 / §9.3：自助注册、个人令牌、入驻申请、邀请码兑换、新域注册
    (re.compile(r"^/auth/register$"), "auth", "auth.register"),
    (re.compile(r"^/auth/tokens/?$"), "sys_api_token", "token.create"),
    (re.compile(r"^/auth/tokens/\d+/?$"), "sys_api_token", "token.revoke"),
    (re.compile(r"^/users/(\d+)/approve$"), "user", "user.approve"),
    (re.compile(r"^/users/(\d+)/reject$"), "user", "user.reject"),
    (re.compile(r"^/users/(\d+)/domain-roles$"), "user", "user.set_domain_roles"),
    (re.compile(r"^/workspaces/join-requests/?$"), "project_join_request", "join_request.create"),
    (re.compile(r"^/workspaces/join-requests/\d+/?$"), "project_join_request", "join_request.cancel"),
    (re.compile(r"^/workspaces/join-requests/\d+/review$"), "project_join_request", "join_request.review"),
    (re.compile(r"^/workspaces/invites/redeem$"), "project_invite", "invite.redeem"),
    (re.compile(r"^/workspaces/domain-registrations/?$"), "domain_registration_request", "domain_registration.create"),
    (re.compile(r"^/workspaces/domain-registrations/\d+/?$"), "domain_registration_request", "domain_registration.cancel"),
    (re.compile(r"^/workspaces/domain-registrations/\d+/review$"), "domain_registration_request", "domain_registration.review"),
    # R2 FINAL-28：手动 / 全平台数据清理属于破坏性写操作，必须落审计
    # （与 api/v1/ops.py 实际路由 ``/ops/maintenance/cleanup/run`` 严格一致）
    (re.compile(r"^/maintenance/cleanup/run$"), "maintenance_run", "maintenance.cleanup"),
    (re.compile(r"^/ops/maintenance/cleanup/run$"), "maintenance_run", "ops.cleanup"),
)

MUTATING_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})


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
                detail={"method": method, "status_code": status_code},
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
                from billing_qa.models.user import SysUser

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
    账号状态 / token_version / 令牌哈希），MCP 令牌（``bqb_pat_`` / ``bqb_adm_``）由此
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
        from billing_qa.core.security import decode_access_token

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
    )
    return response
