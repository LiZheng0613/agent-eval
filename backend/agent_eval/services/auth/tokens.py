"""用户绑定 MCP / API 令牌（ARCH-001 §7）：PROJECT / USER / GLOBAL 三档签发、查询与吊销。

数据库仅存 SHA-256 哈希，明文仅签发时返回一次；日志与审计严禁打印明文令牌。
"""

from __future__ import annotations

import secrets
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from agent_eval.core.audit import write_audit
from agent_eval.core.authz import is_platform_admin
from agent_eval.core.config import settings
from agent_eval.core.context import CurrentUser
from agent_eval.core.crypto import DecryptionError, decrypt_value, encrypt_value
from agent_eval.core.exceptions import (
    AppError,
    ConflictError,
    ForbiddenError,
    NotFoundError,
    ValidationError,
)
from agent_eval.core.permissions import (
    ALL_PERMISSION_CODES,
    PAT_ALLOWED_PLATFORM_PERMISSIONS,
    PAT_FORBIDDEN_PERMISSIONS,
    PERMISSION_CATALOG,
)
from agent_eval.core.project_scope import compute_project_permissions
from agent_eval.core.security import ADMIN_TOKEN_PREFIX, PAT_PREFIX, hash_api_token
from agent_eval.db.base import now
from agent_eval.models.workspace import Project, SysApiToken
from agent_eval.services.workspaces.access import resolve_workspace_access

TOKEN_SCOPE_TYPES = ("PROJECT", "USER", "GLOBAL")


def expand_scopes(scopes: list[str]) -> set[str]:
    """把 ``module:*`` 通配符展开为 ``ALL_PERMISSION_CODES`` 中的具体权限码集合。"""
    expanded: set[str] = set()
    for item in scopes:
        if item in ALL_PERMISSION_CODES:
            expanded.add(item)
        elif item.endswith(":*"):
            expanded.update(code for code in ALL_PERMISSION_CODES if code.startswith(item[:-1]))
    return expanded


def validate_scopes(scopes: list[str], *, scope_type: str) -> list[str]:
    """校验 scopes：去重去空白；必须非空；``*`` 永远拒绝；必须是已知权限码或 ``module:*``。

    对 ``PROJECT`` / ``USER`` 令牌：通配符按 ``ALL_PERMISSION_CODES`` 展开后，凡命中任一
    ``PAT_FORBIDDEN_PERMISSIONS``（如 ``user:*``、``ops:*``、``role:*``、``domain:*``、
    ``audit:*``、``grader:*``、``project:*``）一律 422 拒绝，杜绝借通配符夹带越权权限。
    """
    requested = sorted({str(item).strip() for item in scopes if str(item).strip()})
    if not requested:
        raise ValidationError("令牌必须显式声明至少一个 scopes 权限")
    if "*" in requested:
        raise ValidationError("令牌 scopes 不允许使用 * 通配符")
    for item in requested:
        if item in ALL_PERMISSION_CODES:
            continue
        if item.endswith(":*") and any(code.startswith(item[:-1]) for code in ALL_PERMISSION_CODES):
            continue
        raise ValidationError(f"包含未知权限码: {item}")
    if scope_type in {"PROJECT", "USER"}:
        expanded = expand_scopes(requested)
        forbidden = sorted(expanded & PAT_FORBIDDEN_PERMISSIONS)
        if forbidden:
            raise ValidationError(
                "个人令牌不能申请平台管理、域治理或项目管理权限（含通配符展开后命中的权限）: "
                + ", ".join(forbidden)
            )
    return requested


async def token_scope_catalog(
    db: AsyncSession,
    *,
    user: CurrentUser,
    scope_type: str,
    project_id: int | None = None,
) -> list[dict[str, Any]]:
    """令牌签发表单的权限目录：返回完整目录 + ``allowed`` 标记。

    - ``GLOBAL``：仅超管可查看，全部权限可选（显式 scopes 仍由 ``validate_scopes`` 收敛）；
    - ``PROJECT``：需指定 ``project_id``，按签发者在该项目的真实权限裁剪；
    - ``USER``：剔除 ``PAT_FORBIDDEN_PERMISSIONS`` 中的平台 / 域治理 / 项目管理特权。

    令牌本身（``is_pat``）不可查询该目录，避免令牌自举探测。
    """
    if user.is_pat:
        raise ForbiddenError("令牌不能查询令牌权限目录")
    scope_type = (scope_type or "PROJECT").upper()
    if scope_type not in TOKEN_SCOPE_TYPES:
        raise ValidationError("scope_type 仅支持 PROJECT / USER / GLOBAL")

    allowed: set[str]
    if scope_type == "GLOBAL":
        if not is_platform_admin(user):
            raise ForbiddenError("仅系统管理员可签发全局令牌")
        allowed = set(ALL_PERMISSION_CODES)
    elif scope_type == "USER":
        allowed = set(ALL_PERMISSION_CODES) - PAT_FORBIDDEN_PERMISSIONS
    else:
        if project_id is None:
            raise ValidationError("项目令牌权限目录必须指定 project_id")
        project = await db.get(Project, int(project_id))
        if project is None or not project.is_active:
            raise NotFoundError("项目不存在或已停用")
        perms, _ = await compute_project_permissions(db, user, project)
        if "project:tokens:self" not in perms and "project:tokens:manage" not in perms:
            raise ForbiddenError("需要 project:tokens:self 或 project:tokens:manage 权限才能签发项目令牌")
        allowed = (set(perms) | PAT_ALLOWED_PLATFORM_PERMISSIONS) - PAT_FORBIDDEN_PERMISSIONS

    return [
        {
            "code": item.code,
            "name": item.name,
            "module": item.module,
            "action": item.action,
            "description": item.description,
            "scope": item.scope,
            "sort": item.sort,
            "allowed": item.code in allowed,
        }
        for item in PERMISSION_CATALOG
    ]


def _scope_matches(scopes: list[str], permission: str) -> bool:
    for scope in scopes:
        if scope == permission:
            return True
        if scope.endswith(":*") and permission.startswith(scope[:-1]):
            return True
    return False


def _overreach_scopes(requested: list[str], perms: frozenset[str]) -> list[str]:
    """返回超出 ``perms`` 的 scope 条目：通配符展开后的**全部**权限码都必须在 perms 内。"""
    allowed = perms | PAT_ALLOWED_PLATFORM_PERMISSIONS
    overreach: list[str] = []
    for item in requested:
        expanded = expand_scopes([item])
        if not expanded or not expanded.issubset(allowed):
            overreach.append(item)
    return overreach


async def issue_token(
    db: AsyncSession,
    *,
    user: CurrentUser,
    name: str,
    scopes: list[str],
    scope_type: str = "PROJECT",
    project_id: int | None = None,
    allowed_project_ids: list[int] | None = None,
    expires_in_days: float | None = None,
    expires_at: datetime | None = None,
) -> tuple[SysApiToken, str]:
    """签发令牌并返回 (ORM 行, 明文令牌)。"""
    from agent_eval.core.authz import is_platform_admin

    if user.is_pat:
        raise ForbiddenError("令牌不能用于签发新令牌")
    scope_type = (scope_type or "PROJECT").upper()
    if scope_type not in TOKEN_SCOPE_TYPES:
        raise ValidationError("scope_type 仅支持 PROJECT / USER / GLOBAL")
    name = (name or "").strip()[:128]
    if not name:
        raise ValidationError("令牌名称不能为空")
    requested = validate_scopes(scopes, scope_type=scope_type)
    resolved_expires_at: datetime | None = expires_at
    if expires_in_days is not None:
        if expires_in_days <= 0:
            raise ValidationError("有效期必须大于 0 天")
        resolved_expires_at = now() + timedelta(days=float(expires_in_days))
    if resolved_expires_at is not None and resolved_expires_at <= now():
        raise ValidationError("过期时间必须晚于当前时间")

    if scope_type == "GLOBAL":
        if not is_platform_admin(user):
            raise ForbiddenError("仅系统管理员可签发全局令牌")
        if resolved_expires_at is None:
            raise ValidationError("全局令牌必须设置有效期（上限 365 天）")
        if resolved_expires_at > now() + timedelta(days=settings.global_token_max_days):
            raise ValidationError(f"全局令牌有效期不能超过 {settings.global_token_max_days} 天")
        raw = f"{ADMIN_TOKEN_PREFIX}{secrets.token_urlsafe(32)}"
    else:
        raw = f"{PAT_PREFIX}{secrets.token_urlsafe(32)}"

    token = SysApiToken(
        user_id=user.id,
        project_id=None,
        name=name,
        token_prefix=raw[:16],
        token_hash=hash_api_token(raw),
        token_ciphertext=encrypt_value(raw),
        scopes=requested,
        scope_type=scope_type,
        expires_at=resolved_expires_at,
    )
    if scope_type == "PROJECT":
        if project_id is None:
            raise ValidationError("项目令牌必须指定 project_id")
        project = await db.get(Project, int(project_id))
        if project is None or not project.is_active:
            raise NotFoundError("项目不存在或已停用")
        perms, _ = await compute_project_permissions(db, user, project)
        if "project:tokens:self" not in perms and "project:tokens:manage" not in perms:
            raise ForbiddenError("需要 project:tokens:self 或 project:tokens:manage 权限才能签发项目令牌")
        if not is_platform_admin(user):
            # 通配符展开后的全部权限码都必须在操作者项目权限内（而非任一命中）
            overreach = _overreach_scopes(requested, perms)
            if overreach:
                raise ValidationError("不能签发超出自身项目权限的令牌: " + ", ".join(sorted(overreach)))
        token.project_id = int(project_id)
    elif scope_type == "USER":
        access = await resolve_workspace_access(db, user)
        accessible = set(access.allowed_project_ids)
        if not accessible and not is_platform_admin(user):
            raise ForbiddenError("尚未加入任何项目，无法签发个人多项目令牌")
        wanted: set[int] = set()
        if allowed_project_ids:
            wanted = {int(item) for item in allowed_project_ids}
            unknown = wanted - accessible
            if unknown and not is_platform_admin(user):
                raise ValidationError("项目白名单包含无权访问的项目: " + ", ".join(str(x) for x in sorted(unknown)))
            token.allowed_project_ids = sorted(wanted)
        if not is_platform_admin(user):
            # 签发资格：非超管至少在 1 个可访问项目（及全部指定白名单项目）持有
            # project:tokens:self 或 project:tokens:manage；PROJECT_VIEWER 等只读角色禁止签发 USER PAT。
            candidates = sorted(wanted) if allowed_project_ids else sorted(accessible)
            eligible = False
            for pid in candidates:
                project = await db.get(Project, int(pid))
                if project is None or not project.is_active:
                    continue
                try:
                    perms, _ = await compute_project_permissions(db, user, project)
                except AppError:
                    perms = frozenset()
                if "project:tokens:self" in perms or "project:tokens:manage" in perms:
                    eligible = True
                    break
            if not eligible:
                raise ForbiddenError(
                    "签发个人多项目令牌需要至少在 1 个可访问项目持有 project:tokens:self 或 project:tokens:manage 权限"
                )
    # MCP-09：个人令牌默认值收紧（仅约束新签发；存量 expires_at=NULL / 无白名单令牌保持解析兼容）。
    # 校验放在资格校验之后，保证「无签发资格 → 403」的既有语义与错误码不变。
    if scope_type != "GLOBAL":
        max_days = int(settings.global_token_max_days)
        if resolved_expires_at is None:
            raise ValidationError(
                "个人令牌必须设置有效期（expires_in_days 或 expires_at）"
            )
        if resolved_expires_at > now() + timedelta(days=max_days):
            raise ValidationError(f"个人令牌有效期不能超过 {max_days} 天")
    if scope_type == "USER" and not token.allowed_project_ids:
        raise ValidationError(
            "个人多项目令牌必须指定至少一个项目作为白名单（allowed_project_ids），"
            "不再允许签发「空白名单 = 全部有权项目」的通配令牌"
        )
    db.add(token)
    write_audit(
        db,
        project_id=token.project_id,
        user=user,
        action="token.create",
        resource="sys_api_token",
        resource_id=None,
        detail={
            "scope_type": scope_type,
            "scopes": requested,
            "expires_at": resolved_expires_at.isoformat() if resolved_expires_at else None,
        },
    )
    await db.flush()
    await db.commit()
    return token, raw


def token_out(token: SysApiToken) -> dict[str, Any]:
    return {
        "id": token.id,
        "name": token.name,
        "scope_type": token.scope_type or "PROJECT",
        "project_id": token.project_id,
        "allowed_project_ids": token.allowed_project_ids,
        "token_prefix": token.token_prefix,
        "scopes": list(token.scopes or []),
        "expires_at": token.expires_at,
        "last_used_at": token.last_used_at,
        "revoked_at": token.revoked_at,
        "created_at": token.created_at,
        # 历史令牌未保存密文，前端据此禁用「再次查看」
        "can_reveal": bool(token.token_ciphertext),
    }


async def reveal_token(db: AsyncSession, *, token_id: int, user: CurrentUser) -> str:
    """再次查看本人令牌明文：仅持有人本人可读，且每次查看写入审计日志（不含明文）。"""
    if user.is_pat:
        raise ForbiddenError("令牌不能再次查看令牌明文")
    token = await db.get(SysApiToken, int(token_id))
    # 不区分「不存在」与「非本人」，避免横向枚举
    if token is None or token.user_id != user.id:
        raise NotFoundError("令牌不存在")
    if not token.token_ciphertext:
        raise ConflictError("该令牌为历史版本，无法再次查看明文，请吊销后重新签发")
    try:
        raw = decrypt_value(token.token_ciphertext)
    except DecryptionError as exc:
        raise ConflictError("令牌明文解密失败，请吊销后重新签发") from exc
    write_audit(
        db,
        project_id=token.project_id,
        user=user,
        action="token.reveal",
        resource="sys_api_token",
        resource_id=token.id,
        detail={
            "scope_type": token.scope_type or "PROJECT",
            "token_prefix": token.token_prefix,
        },
    )
    await db.commit()
    return raw or ""


async def list_tokens_for_user(db: AsyncSession, user: CurrentUser, *, user_id: int | None = None) -> list[dict[str, Any]]:
    # 任何令牌（PROJECT / USER / GLOBAL）都不得列举令牌，防止令牌自举 / 横向枚举
    if user.is_pat:
        raise ForbiddenError("令牌不能用于查询令牌列表")
    target = int(user_id) if user_id is not None else user.id
    if target != user.id and not is_platform_admin(user):
        raise ForbiddenError("只能查看本人的令牌")
    rows = (
        await db.execute(select(SysApiToken).where(SysApiToken.user_id == target).order_by(SysApiToken.id.desc()))
    ).scalars().all()
    return [token_out(row) for row in rows]


async def revoke_token(db: AsyncSession, *, token_id: int, user: CurrentUser) -> None:
    if user.is_pat:
        raise ForbiddenError("令牌不能用于吊销令牌")
    token = await db.get(SysApiToken, token_id)
    if token is None:
        raise NotFoundError("令牌不存在")
    if token.user_id != user.id and not is_platform_admin(user):
        raise ForbiddenError("只能吊销本人的令牌")
    if token.revoked_at is not None:
        raise ConflictError("令牌已吊销")
    token.revoked_at = now()
    write_audit(
        db,
        project_id=token.project_id,
        user=user,
        action="token.revoke",
        resource="sys_api_token",
        resource_id=token.id,
        detail={"scope_type": token.scope_type},
    )
    await db.commit()


async def revoke_project_tokens(db: AsyncSession, *, project_id: int, user_id: int | None = None) -> int:
    """项目全员令牌吊销（``project:tokens:manage``）。"""
    stmt = (
        update(SysApiToken)
        .where(SysApiToken.project_id == project_id, SysApiToken.revoked_at.is_(None))
        .values(revoked_at=now())
    )
    if user_id is not None:
        stmt = stmt.where(SysApiToken.user_id == int(user_id))
    result = await db.execute(stmt)
    await db.commit()
    return int(result.rowcount or 0)
