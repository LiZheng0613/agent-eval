"""认证、用户、角色与审计的业务实现。"""

from __future__ import annotations

import hashlib
import ipaddress
import logging
import re
import secrets
import string
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import and_, delete, func, or_, select, update
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from agent_eval.core.audit import fit_audit_value, sanitize_audit_detail
from agent_eval.core.authz import is_platform_admin
from agent_eval.core.cache import read_cache
from agent_eval.core.config import settings
from agent_eval.core.context import CurrentUser, current_project_id_var
from agent_eval.core.exceptions import (
    AppError,
    ConflictError,
    ForbiddenError,
    NotFoundError,
    ValidationError,
)
from agent_eval.core.permissions import (
    ALL_PERMISSION_CODES,
    DEFAULT_PLATFORM_ROLE_CODE,
    PAT_ALLOWED_PLATFORM_PERMISSIONS,
    PERMISSION_BY_CODE,
    PLATFORM_AUDITOR_CODE,
    SYSTEM_ADMIN_CODE,
)
from agent_eval.core.rbac_hierarchy import (
    actor_platform_vector,
    count_domain_owners,
    domain_member_vector,
    domain_role_vector,
    is_covered_by,
    is_domain_role_grantable,
    is_strictly_lower_than,
    role_effective_permissions,
    user_platform_vector,
)
from agent_eval.core.search import keyword_condition
from agent_eval.core.security import (
    _is_missing_user_table_error,
    hash_password_async,
    load_user_auth,
    verify_password_async,
)
from agent_eval.db.base import now
from agent_eval.db.session import open_bypass_session, temporary_bypass_rls
from agent_eval.models.approval import ApprovalRequest
from agent_eval.models.enums import ApprovalKind, ApprovalStatus, UserStatus
from agent_eval.models.user import (
    SysAuditLog,
    SysPermission,
    SysRole,
    SysUser,
    sys_role_permission,
    sys_user_role,
)
from agent_eval.models.workspace import (
    AgentDomain,
    DomainMember,
    Project,
    ProjectInvite,
    ProjectMember,
    SysApiToken,
)
from agent_eval.services.auth.seed import sync_auth_seed

logger = logging.getLogger(__name__)

MAX_FAILED_LOGINS = 5
LOCK_MINUTES = 15
_ROLE_CODE_RE = re.compile(r"^[A-Z][A-Z0-9_]{1,63}$")
_USERNAME_RE = re.compile(r"^[A-Za-z0-9_.-]{3,32}$")


@dataclass(slots=True)
class AuthResult:
    id: int
    username: str
    display_name: str
    token_version: int
    roles: frozenset[str]
    permissions: frozenset[str]
    must_change_password: bool
    legacy: bool = False


def _now() -> datetime:
    return datetime.now()


def _normalize_username(username: str) -> str:
    return username.strip().lower()


def _generate_temp_password() -> str:
    """生成 14 位高熵临时密码，确保包含大小写字母与数字且位置随机。"""
    alphabet = string.ascii_letters + string.digits
    chars = [
        secrets.choice(string.ascii_uppercase),
        secrets.choice(string.ascii_lowercase),
        secrets.choice(string.digits),
        *(secrets.choice(alphabet) for _ in range(11)),
    ]
    secrets.SystemRandom().shuffle(chars)
    return "".join(chars)


def add_audit(
    db: AsyncSession,
    *,
    actor: CurrentUser | None,
    actor_username: str | None,
    action: str,
    resource: str,
    resource_id: str | None = None,
    detail: dict[str, Any] | None = None,
    ip: str | None = None,
    user_agent: str | None = None,
    method: str | None = None,
    path: str | None = None,
    success: bool = True,
    status_code: int | None = None,
    actor_id: int | None = None,
) -> None:
    resolved_actor_id = (
        actor_id
        if actor_id is not None
        else (actor.id if actor and actor.id else None)
    )
    resolved_detail = detail
    actor_token_id = getattr(actor, "token_id", None) if actor is not None else None
    if isinstance(actor_token_id, int) and actor_token_id > 0:
        # ARCH-001 §7：令牌发起的写操作在 detail 中附带 token_id 供全链路溯源
        resolved_detail = dict(detail or {})
        resolved_detail.setdefault("token_id", actor_token_id)
    db.add(
        SysAuditLog(
            project_id=current_project_id_var.get(),
            actor_id=resolved_actor_id,
            actor_username=fit_audit_value(
                "actor_username", actor_username or (actor.username if actor else "unknown")
            ),
            action=fit_audit_value("action", action),
            resource=fit_audit_value("resource", resource),
            resource_id=fit_audit_value(
                "resource_id", str(resource_id) if resource_id is not None else None
            ),
            method=fit_audit_value("method", method),
            path=fit_audit_value("path", path),
            ip=fit_audit_value("ip", ip),
            user_agent=fit_audit_value("user_agent", user_agent),
            status_code=status_code,
            success=success,
            detail=sanitize_audit_detail(resolved_detail),
            created_at=_now(),
        )
    )


async def add_login_audit_safe(**fields: Any) -> None:
    """登录链路审计与业务状态解耦（R2 FINAL-10）。

    独立事务写入审计：任何落库异常只记错误日志，绝不回滚已经提交的
    ``failed_login_count`` / ``locked_until``，防止攻击者用超长 UA 等手法
    让审计 INSERT 失败从而绕过账号锁定。
    """
    try:
        async with open_bypass_session() as audit_db:
            add_audit(audit_db, actor=None, **fields)
            await audit_db.commit()
    except Exception:
        logger.exception(
            "登录审计落库失败（已忽略，不影响失败计数与锁定）action=%s", fields.get("action")
        )


def _ip_fingerprint(ip: str | None) -> dict[str, str]:
    """把原始登录 IP 转成脱敏网段 + 不可逆短哈希（N-06）。

    ``NotificationEvent.payload_json`` 只保存脱敏摘要，不落原始 IP：
    * IPv4 → ``a.b.c.*``；IPv6 → 末段掩码 ``...:*``；
    * 无论是否可解析都附 ``ip_hash``（SHA-256 前 12 位）用于关联排查。
    """
    raw = "" if ip is None else str(ip).strip()
    if not raw:
        return {}
    result = {"ip_hash": hashlib.sha256(raw.encode("utf-8")).hexdigest()[:12]}
    try:
        address = ipaddress.ip_address(raw)
    except ValueError:
        return result
    if isinstance(address, ipaddress.IPv4Address):
        result["ip_masked"] = f"{str(address).rsplit('.', 1)[0]}.*"
    else:
        result["ip_masked"] = f"{address.exploded.rsplit(':', 1)[0]}:*"
    return result


def _sanitize_notification_payload(payload: dict[str, Any] | None) -> dict[str, Any] | None:
    """统一把通知载荷中的原始 ``ip`` 替换为脱敏指纹。"""
    if not payload or "ip" not in payload:
        return payload
    sanitized = dict(payload)
    raw_ip = sanitized.pop("ip")
    sanitized.update(_ip_fingerprint(str(raw_ip) if raw_ip is not None else None))
    return sanitized


async def _emit_admin_notification(
    event_type: str,
    *,
    actor: CurrentUser | None,
    owner_user_id: int | None,
    title: str,
    message: str,
    payload: dict[str, Any] | None = None,
    level: str | None = None,
) -> None:
    """账号 / 安全审计事件并流到统一通知收件箱（非阻塞，失败不影响主业务）。"""
    try:
        from agent_eval.services.notifications.emitter import emit_notification_event

        await emit_notification_event(
            event_type,
            actor=actor,
            owner_user_id=owner_user_id,
            resource_type="sys_user",
            resource_id=owner_user_id,
            title=title,
            message=message,
            level=level,
            payload=_sanitize_notification_payload(payload),
        )
    except Exception:
        logger.exception("账号 / 安全通知埋点异常（已忽略）: %s", event_type)


async def _commit_login_outcome(
    db: AsyncSession,
    **audit_fields: Any,
) -> None:
    """先提交登录结果（失败计数 / 锁定 / 最近登录信息），再独立写审计。"""
    await db.commit()
    await add_login_audit_safe(**audit_fields)


async def authenticate(
    db: AsyncSession,
    username: str,
    password: str,
    *,
    ip: str | None = None,
    user_agent: str | None = None,
    path: str | None = None,
) -> AuthResult:
    normalized = _normalize_username(username)
    if not normalized:
        raise AppError("用户名或密码错误", code="AUTH_FAILED", status_code=401)

    try:
        user = (
            await db.execute(
                select(SysUser)
                .where(SysUser.username_lower == normalized)
                .order_by(SysUser.id.asc())
                .with_for_update()
            )
        ).scalar_one_or_none()
    except SQLAlchemyError as exc:
        if (
            _is_missing_user_table_error(exc)
            and username.strip() == settings.admin_username
            and password == settings.admin_password
        ):
            logger.warning("sys_user 表尚未初始化，启用引导管理员兼容登录")
            return AuthResult(
                id=0,
                username=settings.admin_username,
                display_name="管理员",
                token_version=0,
                roles=frozenset({SYSTEM_ADMIN_CODE}),
                permissions=ALL_PERMISSION_CODES,
                must_change_password=False,
                legacy=True,
            )
        logger.error("认证数据库查询失败（fail-closed）: %s", exc)
        raise AppError("认证服务暂时不可用，请稍后重试", code="AUTH_UNAVAILABLE", status_code=503) from exc

    if user is None and username.strip() == settings.admin_username and password == settings.admin_password:
        try:
            await sync_auth_seed(db)
            user = (
                await db.execute(
                    select(SysUser)
                    .where(SysUser.username_lower == normalized)
                    .order_by(SysUser.id.asc())
                    .with_for_update()
                )
            ).scalar_one_or_none()
        except SQLAlchemyError as exc:
            if _is_missing_user_table_error(exc):
                logger.warning("引导管理员表未就绪，退回环境变量登录: %s", exc)
                return AuthResult(
                    id=0,
                    username=settings.admin_username,
                    display_name="管理员",
                    token_version=0,
                    roles=frozenset({SYSTEM_ADMIN_CODE}),
                    permissions=ALL_PERMISSION_CODES,
                    must_change_password=False,
                    legacy=True,
                )
            logger.error("引导管理员初始化失败（fail-closed）: %s", exc)
            raise AppError(
                "认证服务暂时不可用，请稍后重试", code="AUTH_UNAVAILABLE", status_code=503
            ) from exc

    if user is None:
        await _commit_login_outcome(
            db,
            actor_username=username,
            action="auth.login_failed",
            resource="auth",
            success=False,
            ip=ip,
            user_agent=user_agent,
            method="POST",
            path=path,
            status_code=401,
        )
        raise AppError("用户名或密码错误", code="AUTH_FAILED", status_code=401)

    if user.locked_until and user.locked_until > _now():
        await _commit_login_outcome(
            db,
            actor_id=user.id,
            actor_username=user.username,
            action="auth.login_failed",
            resource="auth",
            detail={"reason": "locked"},
            success=False,
            ip=ip,
            user_agent=user_agent,
            method="POST",
            path=path,
            status_code=401,
        )
        raise AppError("账号暂时锁定，请稍后再试", code="ACCOUNT_LOCKED", status_code=401)

    if user.locked_until and user.locked_until <= _now():
        # 锁定窗口已过：自动恢复为可用账号，重置失败计数后再走密码校验。
        user.locked_until = None
        user.failed_login_count = 0
        if user.status == UserStatus.LOCKED.value:
            user.status = UserStatus.ACTIVE.value
        await db.flush()
        logger.info("账号锁定已到期，自动恢复 username=%s", user.username)

    if user.status == UserStatus.PENDING.value:
        await _commit_login_outcome(
            db,
            actor_id=user.id,
            actor_username=user.username,
            action="auth.login_failed",
            resource="auth",
            detail={"reason": user.status},
            success=False,
            ip=ip,
            user_agent=user_agent,
            method="POST",
            path=path,
            status_code=403,
        )
        raise AppError("账号正在等待管理员审批，请稍后再试", code="ACCOUNT_PENDING", status_code=403)

    if user.status != UserStatus.ACTIVE.value:
        await _commit_login_outcome(
            db,
            actor_id=user.id,
            actor_username=user.username,
            action="auth.login_failed",
            resource="auth",
            detail={"reason": user.status},
            success=False,
            ip=ip,
            user_agent=user_agent,
            method="POST",
            path=path,
            status_code=401,
        )
        raise AppError("账号不可用，请联系系统管理员", code="ACCOUNT_DISABLED", status_code=401)

    if not await verify_password_async(password, user.password_hash):
        user.failed_login_count += 1
        if user.failed_login_count >= MAX_FAILED_LOGINS:
            from agent_eval.services.workspaces.onboarding import (
                revoke_all_user_credentials,
            )

            user.locked_until = _now() + timedelta(minutes=LOCK_MINUTES)
            user.status = UserStatus.LOCKED.value
            # R2-A03 / R2-D03：自动锁定同样递增 token_version 并同事务永久吊销全部 PAT
            # 与历史邀请码；锁定到期自动恢复或人工解锁均不复活旧凭据。
            user.token_version += 1
            await revoke_all_user_credentials(
                db, user_id=int(user.id), reason="login_failed_lock"
            )
        # 失败计数与锁定先独立提交，审计再以独立事务落库：审计异常不回滚锁定。
        await _commit_login_outcome(
            db,
            actor_id=user.id,
            actor_username=user.username,
            action="auth.login_failed",
            resource="auth",
            detail={"failed_count": user.failed_login_count},
            success=False,
            ip=ip,
            user_agent=user_agent,
            method="POST",
            path=path,
            status_code=401,
        )
        if user.status == UserStatus.LOCKED.value:
            await _emit_admin_notification(
                "admin.security_event",
                actor=None,
                owner_user_id=user.id,
                title="平台安全事件：账号锁定",
                message=(
                    f"账号 {user.username} 连续登录失败 "
                    f"{user.failed_login_count} 次，已临时锁定"
                ),
                level="warning",
                payload={
                    "reason": "login_failed_lock",
                    "failed_count": user.failed_login_count,
                    **_ip_fingerprint(ip),
                },
            )
        raise AppError("用户名或密码错误", code="AUTH_FAILED", status_code=401)

    user.failed_login_count = 0
    user.locked_until = None
    user.last_login_at = _now()
    user.last_login_ip = ip[:64] if isinstance(ip, str) else ip
    roles, permissions = await load_user_auth(db, user.id)
    await _commit_login_outcome(
        db,
        actor_id=user.id,
        actor_username=user.username,
        action="auth.login",
        resource="auth",
        success=True,
        ip=ip,
        user_agent=user_agent,
        method="POST",
        path=path,
        status_code=200,
    )
    return AuthResult(
        id=user.id,
        username=user.username,
        display_name=user.display_name,
        token_version=user.token_version,
        roles=roles,
        permissions=permissions,
        must_change_password=user.must_change_password,
    )


async def get_user(db: AsyncSession, user_id: int) -> SysUser:
    user = await db.get(SysUser, user_id)
    if user is None:
        raise NotFoundError("用户不存在")
    return user


def _mask_contact(value: str | None) -> str | None:
    if not value:
        return None
    if "@" in value:
        local, _, domain = value.partition("@")
        return f"{local[:1]}***@{domain}"
    return f"{value[:3]}****{value[-2:]}" if len(value) > 5 else "***"


def normalized_registration_mode() -> str:
    from agent_eval.models.enums import RegistrationMode

    value = (settings.registration_mode or "OPEN").strip().upper()
    return value if value in {item.value for item in RegistrationMode} else "OPEN"


async def register_user(
    db: AsyncSession,
    *,
    username: str,
    display_name: str,
    email: str | None,
    phone: str | None,
    password: str,
    invite_code: str | None,
    ip: str | None = None,
    user_agent: str | None = None,
    path: str | None = None,
) -> tuple[SysUser, list[SysRole], bool]:
    """自助注册（ARCH-001 §6.1）。返回 (user, roles, pending)。

    - ``DISABLED``：403；``INVITE_ONLY`` 且无邀请码：403；``APPROVAL`` 且无邀请码：账号 ``PENDING``；
    - 携带有效邀请码：注册与入组在同一事务内原子完成（核销失败整体回滚）；
    - 服务端强绑 ``PLATFORM_MEMBER``，不接受任何客户端传入的角色 / 状态字段。
    """
    from agent_eval.services.workspaces.onboarding import redeem_invite_code

    # TODO(security): 邮箱所有权验证、OAuth 2.0/OIDC SSO、MFA 双因素认证与泄露密码库检测
    #  （ARCH-001 §11 显式延后项）将在接入企业 SMTP / IdP 基础设施后专项补齐；
    #  当前仅校验密码长度与 bcrypt 72 字节上限，邮箱字段不参与任何信任判定。
    mode = normalized_registration_mode()
    if mode == "DISABLED":
        raise AppError("自助注册已关闭，请联系管理员建号", code="REGISTRATION_DISABLED", status_code=403)
    normalized = _normalize_username(username)
    if not _USERNAME_RE.match(username.strip()):
        raise ValidationError("用户名只能包含字母、数字、下划线、点和短横线，长度 3–32")
    code = (invite_code or "").strip()
    if mode == "INVITE_ONLY" and not code:
        raise AppError("当前仅限邀请码注册", code="INVITE_REQUIRED", status_code=403)
    exists = (
        await db.execute(select(SysUser).where(SysUser.username_lower == normalized))
    ).scalar_one_or_none()
    if exists is not None:
        raise ConflictError("用户名已存在")
    role = await _default_platform_role(db)
    pending = mode == "APPROVAL" and not code
    user = SysUser(
        username=username.strip(),
        username_lower=normalized,
        display_name=display_name.strip(),
        email=email,
        phone=phone,
        password_hash=await hash_password_async(password),
        status=UserStatus.PENDING.value if pending else UserStatus.ACTIVE.value,
        must_change_password=False,
        token_version=1,
    )
    db.add(user)
    try:
        await db.flush()
    except IntegrityError as exc:
        # 并发同名注册由 sys_user.username_lower 唯一索引兜底，统一返回 409 而非 500
        await db.rollback()
        raise ConflictError("用户名已存在") from exc
    await db.execute(sys_user_role.insert().values(user_id=user.id, role_id=role.id))
    approval_id: int | None = None
    if pending:
        # ARCH-009 §5.5：APPROVAL 模式无邀请码时同事务创建 USER_REGISTRATION 审批单。
        # 注册请求无登录态（app.current_user_id 为空），审批单写入必须走短作用域 bypass，
        # 退出后立即复位，不污染后续业务写入。
        from agent_eval.db.session import temporary_bypass_rls

        approval = ApprovalRequest(
            kind="USER_REGISTRATION",
            category="ACCESS",
            status="PENDING",
            target_scope="PLATFORM",
            resource_type="sys_user",
            resource_id=int(user.id),
            resource_code=user.username,
            title=f"新用户自助注册待审 · {user.username}"[:255],
            summary=f"{user.display_name} 申请启用账号",
            detail_json={
                "username": user.username,
                "display_name": user.display_name,
                "email_masked": _mask_contact(user.email),
                "phone_masked": _mask_contact(user.phone),
            },
            requested_by_id=int(user.id),
            requested_by_name=user.username,
            dedupe_key=f"USER_REG:{int(user.id)}",
            expires_at=None,
        )
        async with temporary_bypass_rls(db):
            db.add(approval)
            await db.flush()
        approval_id = int(approval.id)
    joined: dict[str, Any] | None = None
    if code:
        # 同事务原子入组：任何核销失败（无效 / 过期 / 吊销 / 超发）都回滚账号创建
        joined = await redeem_invite_code(
            db, raw_code=code, user_id=user.id, actor_username=user.username
        )
    add_audit(
        db,
        actor=None,
        actor_id=user.id,
        actor_username=user.username,
        action="auth.register",
        resource="user",
        resource_id=user.id,
        # 审计不落明文密码 / 邀请码
        detail={"mode": mode, "pending": pending, "invited": bool(joined)},
        ip=ip,
        user_agent=user_agent,
        method="POST",
        path=path,
        status_code=200 if not pending else 201,
    )
    await db.commit()
    await read_cache.bump_epoch("u", user.id)
    if pending and approval_id is not None:
        try:
            from agent_eval.services.notifications.emitter import (
                emit_notification_event,
            )

            await emit_notification_event(
                "approval.user_registration_requested",
                actor_user_id=int(user.id),
                actor_username=user.username,
                resource_type="approval_request",
                resource_id=approval_id,
                title="新用户自助注册待审",
                message=f"{user.username} 提交自助注册，等待平台管理员审批",
                payload={
                    "approval_id": approval_id,
                    "kind": "USER_REGISTRATION",
                    "status": "PENDING",
                    "resource_type": "sys_user",
                    "resource_id": int(user.id),
                    "deep_link": f"/approvals?id={approval_id}",
                },
            )
        except Exception:  # pragma: no cover - 通知永不阻断注册
            pass
    return user, [role], pending


async def approve_registration(db: AsyncSession, *, user_id: int, actor: CurrentUser, ip=None, user_agent=None, path=None) -> SysUser:
    """批准 PENDING 自助注册账号：激活且不强制改密（用户已自行设置密码）。"""
    user = await get_user(db, user_id)
    if user.status != UserStatus.PENDING.value:
        raise ConflictError("仅待审批账号可以批准")
    user.status = UserStatus.ACTIVE.value
    user.locked_until = None
    user.failed_login_count = 0
    add_audit(
        db,
        actor=actor,
        actor_username=actor.username if actor else None,
        action="user.approve",
        resource="user",
        resource_id=user.id,
        ip=ip,
        user_agent=user_agent,
        method="POST",
        path=path,
        status_code=200,
    )
    await db.commit()
    await read_cache.bump_epoch("u", user.id)
    await _emit_admin_notification(
        "admin.user_role_changed",
        actor=actor,
        owner_user_id=user.id,
        title="账号注册已批准",
        message=f"账号 {user.username} 已由 {actor.username if actor else 'system'} 批准启用",
        payload={"status": user.status},
    )
    return user


async def reject_registration(db: AsyncSession, *, user_id: int, actor: CurrentUser, ip=None, user_agent=None, path=None) -> SysUser:
    """拒绝 PENDING 自助注册账号：置为 DISABLED 并递增 token_version。"""
    user = await get_user(db, user_id)
    # A1-06：先锁并刷新用户行，再校验 PENDING 状态，避免覆盖并发已通过的 ACTIVE 账号。
    await _lock_user_rows_for_update(db, [int(user.id)])
    if user.status != UserStatus.PENDING.value:
        raise ConflictError("仅待审批账号可以拒绝")
    user.status = UserStatus.DISABLED.value
    user.token_version += 1
    from agent_eval.services.workspaces.onboarding import revoke_all_user_credentials

    await revoke_all_user_credentials(
        db, user_id=int(user.id), reason="registration_rejected", actor=actor
    )
    add_audit(
        db,
        actor=actor,
        actor_username=actor.username if actor else None,
        action="user.reject",
        resource="user",
        resource_id=user.id,
        ip=ip,
        user_agent=user_agent,
        method="POST",
        path=path,
        status_code=200,
    )
    await db.commit()
    await read_cache.bump_epoch("u", user.id)
    await _emit_admin_notification(
        "admin.user_role_changed",
        actor=actor,
        owner_user_id=user.id,
        title="账号注册已拒绝",
        message=f"账号 {user.username} 已由 {actor.username if actor else 'system'} 拒绝并禁用",
        level="warning",
        payload={"status": user.status},
    )
    return user


async def user_domain_assignments(db: AsyncSession, user_id: int) -> list[tuple[DomainMember, AgentDomain, SysRole]]:
    rows = (
        await db.execute(
            select(DomainMember, AgentDomain, SysRole)
            .join(AgentDomain, AgentDomain.id == DomainMember.domain_id)
            .join(SysRole, SysRole.id == DomainMember.role_id)
            .where(DomainMember.user_id == user_id)
            .order_by(AgentDomain.id)
        )
    ).all()
    return [(member, domain, role) for member, domain, role in rows]


async def user_project_assignments(db: AsyncSession, user_id: int) -> list[tuple[ProjectMember, Project, SysRole]]:
    rows = (
        await db.execute(
            select(ProjectMember, Project, SysRole)
            .join(Project, Project.id == ProjectMember.project_id)
            .join(SysRole, SysRole.id == ProjectMember.role_id)
            .where(ProjectMember.user_id == user_id)
            .order_by(Project.id)
        )
    ).all()
    return [(member, project, role) for member, project, role in rows]


async def membership_counts_for_users(db: AsyncSession, user_ids: list[int]) -> dict[int, tuple[int, int]]:
    """批量统计用户领域数 / 直属项目数。"""
    if not user_ids:
        return {}
    domain_counts = dict(
        (
            await db.execute(
                select(DomainMember.user_id, func.count(func.distinct(DomainMember.domain_id)))
                .where(DomainMember.user_id.in_(user_ids))
                .group_by(DomainMember.user_id)
            )
        ).all()
    )
    project_counts = dict(
        (
            await db.execute(
                select(ProjectMember.user_id, func.count(func.distinct(ProjectMember.project_id)))
                .where(ProjectMember.user_id.in_(user_ids))
                .group_by(ProjectMember.user_id)
            )
        ).all()
    )
    return {uid: (int(domain_counts.get(uid, 0)), int(project_counts.get(uid, 0))) for uid in user_ids}


async def set_user_domain_roles(
    db: AsyncSession,
    *,
    user_id: int,
    assignments: list[tuple[int, int]],
    actor: CurrentUser,
    ip: str | None = None,
    user_agent: str | None = None,
    path: str | None = None,
) -> list[tuple[DomainMember, AgentDomain, SysRole]]:
    """一键批量设置用户的多业务域角色（员工 → 主管自上而下提拔通道）。

    ``assignments`` 为 (domain_id, role_id) 全量列表；不在列表中的既有领域成员关系将被移除。
    R2-A07 / R2-D02：比较权限集合，仅权限缩减 / 移除递增 ``token_version``、吊销历史邀请码与
    失去资格项目的 PAT；纯新增 / 升权保持旧会话与历史邀请码有效。

    A1-04 / A1-06：超管全局令牌与单成员接口一致地通过 ``is_domain_role_grantable`` 判定；
    全过程按 SysUser → Domain → SysApiToken → ProjectInvite → ApprovalRequest 顺序加锁。
    """
    from agent_eval.services.workspaces.onboarding import (
        complete_pending_access_approvals,
        domain_role_permission_snapshot,
        revoke_invites_created_by,
        sync_tokens_after_membership_change,
    )

    user = await get_user(db, user_id)
    pre_target_is_admin = await _is_system_admin(db, user.id)
    await _ensure_can_manage_target_user(db, actor, user.id)
    # A-11：全局加锁顺序先锁定目标用户行（ORDER BY id），锁后复核管理员身份与层级。
    await _lock_user_rows_for_update(db, [int(user.id)])
    post_target_is_admin = await _is_system_admin(db, user.id)
    if post_target_is_admin != pre_target_is_admin:
        raise ConflictError("账号管理员角色已变更，请刷新后重试")
    await _ensure_can_manage_target_user(db, actor, user.id)
    before = {int(member.domain_id): (member, domain, role) for member, domain, role in await user_domain_assignments(db, user_id)}
    target: dict[int, int] = {}
    target_roles: dict[int, SysRole] = {}
    for raw_domain_id, raw_role_id in assignments:
        domain_id, role_id = int(raw_domain_id), int(raw_role_id)
        domain = await db.get(AgentDomain, domain_id)
        if domain is None or not domain.is_active:
            raise ValidationError(f"业务域 #{domain_id} 不存在或已停用")
        role = await _active_domain_role(db, role_id)
        target[domain_id] = role_id
        target_roles[domain_id] = role
    # A1-06：在 Token / Invite / Approval 之前按 id 升序锁定涉及的 Domain 父行。
    lock_domain_ids = sorted(set(before) | set(target))
    if lock_domain_ids:
        await db.execute(
            select(AgentDomain.id)
            .where(AgentDomain.id.in_(lock_domain_ids))
            .order_by(AgentDomain.id.asc())
            .with_for_update()
        )
    if not is_platform_admin(actor):
        actor_perms = frozenset(actor.permissions)
        if actor.is_global_admin_token:
            # A1-04：超管全局令牌与单成员接口一致：结合 compute_domain_permissions
            # 的 is_domain_role_grantable 允许新增 / 升权 / 降权 / 移除，仍由
            # _ensure_can_manage_target_user 守住平台角色与未授权范围红线。
            for domain_id, old_tuple in before.items():
                old_role = old_tuple[2]
                changed_or_removed = domain_id not in target or int(old_role.id) != target[domain_id]
                if not changed_or_removed:
                    continue
                if not await is_domain_role_grantable(db, actor, domain_id, old_role):
                    raise ForbiddenError("不能调整或移出权限不低于自身的项目成员")
                if (
                    old_role.code == "DOMAIN_OWNER"
                    and (domain_id not in target or target_roles[domain_id].code != "DOMAIN_OWNER")
                    and await count_domain_owners(db, domain_id) <= 1
                ):
                    raise ConflictError("项目至少保留一位负责人，不能降级或移除最后一位负责人")
            for domain_id, role in target_roles.items():
                if not await is_domain_role_grantable(db, actor, domain_id, role):
                    raise ForbiddenError("不能授予超出自身权限范围的项目角色")
        else:
            for domain_id, old_tuple in before.items():
                old_role = old_tuple[2]
                changed_or_removed = domain_id not in target or int(old_role.id) != target[domain_id]
                if not changed_or_removed:
                    continue
                _, target_vec = await domain_member_vector(db, user_id, domain_id)
                actor_vec = (actor_perms, actor_perms, actor_perms)
                if not is_strictly_lower_than(target_vec, actor_vec):
                    raise ForbiddenError("不能调整或移出权限不低于自身的项目成员")
                if (
                    old_role.code == "DOMAIN_OWNER"
                    and (domain_id not in target or target_roles[domain_id].code != "DOMAIN_OWNER")
                    and await count_domain_owners(db, domain_id) <= 1
                ):
                    raise ConflictError("项目至少保留一位负责人，不能降级或移除最后一位负责人")
            for _domain_id, role in target_roles.items():
                vec = await domain_role_vector(db, role)
                if not is_covered_by(vec, (actor_perms, actor_perms, actor_perms)):
                    raise ForbiddenError("不能授予超出自身权限范围的项目角色")
    before_project_ids = await _accessible_project_ids(db, user_id)
    removed_any = False
    permission_reduced = False
    revoke_invite_reasons: dict[int, str] = {}
    approval_ops: list[dict[str, Any]] = []
    for domain_id in list(before):
        if domain_id not in target:
            await db.delete(before[domain_id][0])
            # R1-A03：移除域成员时同事务吊销其在该域历史签发的邀请码，并收口在途 ACCESS 审批。
            revoke_invite_reasons[int(domain_id)] = "domain_member_removed"
            approval_ops.append({"domain_id": int(domain_id), "removed": True})
            removed_any = True
    result: list[tuple[DomainMember, AgentDomain, SysRole]] = []
    for domain_id, role_id in target.items():
        is_new = domain_id not in before
        role_changed = domain_id in before and int(before[domain_id][2].id) != role_id
        if role_changed:
            # R2-A07 / R2-D02：比较变更前后域 / 派生项目权限快照；仅权限集合缩减才吊销
            # 其在该域历史签发的邀请码，纯升权 / 等价角色切换不吊销。
            old_perms = await domain_role_permission_snapshot(db, before[domain_id][2])
            new_perms = await domain_role_permission_snapshot(db, target_roles[domain_id])
            if old_perms - new_perms:
                permission_reduced = True
                revoke_invite_reasons[int(domain_id)] = "domain_role_changed"
        member = await upsert_domain_member_internal(db, domain_id=domain_id, user_id=user_id, role_id=role_id)
        domain = await db.get(AgentDomain, domain_id)
        role = await db.get(SysRole, role_id)
        result.append((member, domain, role))  # type: ignore[arg-type]
        # R1-A03 / R2-A08：仅新增成员关系或角色真正变化的域收口在途 ACCESS 审批；
        # 批量保存时未变更的域（如前端回传完整数组）不得误将原域 PENDING 升级单置 STALE。
        if is_new or role_changed:
            approval_ops.append(
                {
                    "domain_id": int(domain_id),
                    "removed": False,
                    "role_id": int(role_id),
                }
            )
    await db.flush()
    after_project_ids = await _accessible_project_ids(db, user_id)
    # R2-A07 / R2-D02：仅权限集合缩减、成员移除或失去可访问项目时递增 token_version；
    # 纯新增 / 升权保持旧会话有效，权限通过实时算权与缓存 epoch 即时生效。
    downgraded = removed_any or permission_reduced or bool(before_project_ids - after_project_ids)
    if downgraded:
        user.token_version += 1
        await db.flush()
    # A1-06：严格按 Token(ORDER BY id) → Invite(ORDER BY id) → Approval(ORDER BY id) 顺序。
    # 任何成员关系变更后都重新收敛令牌（幂等）：失去资格项目的 PAT 立即吊销
    await sync_tokens_after_membership_change(db, user_id, reason="domain_roles_changed")
    for domain_id in sorted(revoke_invite_reasons):
        await revoke_invites_created_by(
            db,
            user_id=user_id,
            domain_id=domain_id,
            reason=revoke_invite_reasons[domain_id],
        )
    completed_approvals: list[ApprovalRequest] = []
    for op in approval_ops:
        if op.get("removed"):
            completed_approvals.extend(
                await complete_pending_access_approvals(
                    db,
                    domain_id=int(op["domain_id"]),
                    user_id=user_id,
                    reviewer=actor,
                    removed=True,
                )
            )
        else:
            completed_approvals.extend(
                await complete_pending_access_approvals(
                    db,
                    domain_id=int(op["domain_id"]),
                    user_id=user_id,
                    reviewer=actor,
                    role_id=int(op["role_id"]),
                )
            )
    add_audit(
        db,
        actor=actor,
        actor_username=actor.username if actor else None,
        action="user.set_domain_roles",
        resource="user",
        resource_id=user_id,
        detail={
            "domains": {str(did): (await db.get(SysRole, rid)).code for did, rid in target.items()},
            "downgraded": downgraded,
        },
        ip=ip,
        user_agent=user_agent,
        method="PUT",
        path=path,
        status_code=200,
    )
    await db.commit()
    if completed_approvals:
        from agent_eval.services.asset_collaboration import (
            notify_completed_asset_approvals,
        )

        await notify_completed_asset_approvals(completed_approvals, actor)
    await read_cache.bump_epoch("u", user_id)
    for domain_id in target:
        await read_cache.bump_epoch("d", domain_id)
    for domain_id in before:
        await read_cache.bump_epoch("d", domain_id)
    await read_cache.bump_epoch("overview", "global")
    return result


async def _active_domain_role(db: AsyncSession, role_id: int) -> SysRole:
    role = await db.get(SysRole, role_id)
    if role is None or role.scope != "DOMAIN" or role.status != "ACTIVE":
        raise ValidationError("业务域角色不存在、已禁用或作用域不正确")
    return role


async def upsert_domain_member_internal(db: AsyncSession, *, domain_id: int, user_id: int, role_id: int) -> DomainMember:
    member = (
        await db.execute(
            select(DomainMember).where(DomainMember.domain_id == domain_id, DomainMember.user_id == user_id)
        )
    ).scalar_one_or_none()
    if member is None:
        member = DomainMember(domain_id=domain_id, user_id=user_id, role_id=role_id)
        db.add(member)
    else:
        member.role_id = role_id
    return member


async def _accessible_project_ids(db: AsyncSession, user_id: int) -> set[int]:
    from agent_eval.services.workspaces.onboarding import accessible_project_ids_for_user

    return await accessible_project_ids_for_user(db, user_id)


def _role_display_sort_key(role: SysRole) -> tuple[int, int]:
    """平台多角色展示排序：SYSTEM_ADMIN 置顶、PLATFORM_MEMBER 置底，避免默认空底座遮蔽高权角色。"""
    if role.code == SYSTEM_ADMIN_CODE:
        return (0, int(role.id))
    if role.code == DEFAULT_PLATFORM_ROLE_CODE:
        return (2, int(role.id))
    return (1, int(role.id))


async def roles_for_users(
    db: AsyncSession, user_ids: list[int]
) -> dict[int, list[SysRole]]:
    if not user_ids:
        return {}
    rows = await db.execute(
        select(sys_user_role.c.user_id, SysRole)
        .join(SysRole, SysRole.id == sys_user_role.c.role_id)
        .where(sys_user_role.c.user_id.in_(user_ids))
        .order_by(SysRole.id)
    )
    mapping: dict[int, list[SysRole]] = defaultdict(list)
    for user_id, role in rows.all():
        mapping[user_id].append(role)
    for roles in mapping.values():
        roles.sort(key=_role_display_sort_key)
    return mapping


async def list_users(
    db: AsyncSession,
    *,
    page: int = 1,
    page_size: int = 20,
    keyword: str | None = None,
    status: str | None = None,
    role_id: int | None = None,
) -> tuple[list[tuple[SysUser, list[SysRole]]], int]:
    filters = []
    keyword_filter = keyword_condition(
        (SysUser.username, SysUser.display_name, SysUser.email), keyword
    )
    if keyword_filter is not None:
        filters.append(keyword_filter)
    if status:
        filters.append(SysUser.status == status)

    stmt = select(SysUser)
    count_stmt = select(func.count(func.distinct(SysUser.id))).select_from(SysUser)
    if role_id is not None:
        stmt = stmt.join(sys_user_role, sys_user_role.c.user_id == SysUser.id).where(
            sys_user_role.c.role_id == role_id
        )
        count_stmt = count_stmt.join(
            sys_user_role, sys_user_role.c.user_id == SysUser.id
        ).where(sys_user_role.c.role_id == role_id)
    for item in filters:
        stmt = stmt.where(item)
        count_stmt = count_stmt.where(item)

    total = (await db.execute(count_stmt)).scalar_one()
    stmt = stmt.order_by(SysUser.id).offset((page - 1) * page_size).limit(page_size)
    users = (await db.execute(stmt)).scalars().all()
    role_map = await roles_for_users(db, [u.id for u in users])
    return [(u, role_map.get(u.id, [])) for u in users], total


async def get_user_detail(
    db: AsyncSession, user_id: int
) -> tuple[SysUser, list[SysRole]]:
    user = await get_user(db, user_id)
    role_map = await roles_for_users(db, [user_id])
    return user, role_map.get(user_id, [])


async def _validate_role_ids(db: AsyncSession, role_ids: list[int]) -> list[SysRole]:
    if not role_ids:
        raise ValidationError("至少需要分配一个角色")
    rows = await db.execute(select(SysRole).where(SysRole.id.in_(role_ids)))
    roles = list(rows.scalars().all())
    if len({r.id for r in roles}) != len(set(role_ids)):
        raise ValidationError("包含不存在的角色")
    disabled = [r.code for r in roles if r.status != "ACTIVE"]
    if disabled:
        raise ValidationError(f"包含已禁用的角色，无法分配: {', '.join(disabled)}")
    non_platform = [r.code for r in roles if r.scope != "PLATFORM"]
    if non_platform:
        raise ValidationError(
            "平台全局角色只能分配 PLATFORM 级角色，项目权限请通过项目成员管理"
        )
    return roles


async def _default_platform_role(db: AsyncSession) -> SysRole:
    role = (
        await db.execute(
            select(SysRole).where(SysRole.code == DEFAULT_PLATFORM_ROLE_CODE)
        )
    ).scalar_one_or_none()
    if role is None:
        raise ValidationError("默认平台成员角色不存在，请先初始化权限数据")
    return role


async def _role_permission_codes(db: AsyncSession, role_ids: list[int]) -> set[str]:
    if not role_ids:
        return set()
    rows = await db.execute(
        select(SysPermission.code)
        .join(sys_role_permission, sys_role_permission.c.permission_id == SysPermission.id)
        .where(sys_role_permission.c.role_id.in_(role_ids))
    )
    return set(rows.scalars().all())


async def _ensure_can_assign_roles(
    db: AsyncSession, actor: CurrentUser | None, roles: list[SysRole]
) -> None:
    """禁止非系统管理员分配 SYSTEM_ADMIN 或超出自身权限集的角色（防水平/垂直提权）。"""
    if actor is None or is_platform_admin(actor):
        return
    if any(role.code == SYSTEM_ADMIN_CODE for role in roles):
        raise ForbiddenError("非系统管理员不能分配系统管理员角色")
    target_perms = await _role_permission_codes(db, [role.id for role in roles])
    # ARCH-007：通知自服务权限属于个人主权能力，授予默认角色不构成越权。
    target_perms = target_perms - PAT_ALLOWED_PLATFORM_PERMISSIONS
    if not target_perms.issubset(actor.permissions):
        raise ForbiddenError("不能分配超出自身权限范围的角色")


def _ensure_can_grant_permissions(
    actor: CurrentUser | None, permission_codes: list[str]
) -> None:
    """禁止非系统管理员向角色授予自身不具备的权限码（防角色提权）。"""
    if actor is None or is_platform_admin(actor):
        return
    if not set(permission_codes).issubset(actor.permissions):
        raise ForbiddenError("不能授予超出自身权限范围的权限")


async def _ensure_can_manage_target_user(
    db: AsyncSession, actor: CurrentUser | None, target_user_id: int
) -> None:
    """非平台超管只能操作平台权限严格低于自身的账号（平级与高权限均拒绝）。"""
    if actor is None or is_platform_admin(actor):
        return
    is_target_admin, target_vec = await user_platform_vector(db, target_user_id)
    if is_target_admin:
        raise ForbiddenError("非系统管理员不能操作系管账号")
    if not is_strictly_lower_than(target_vec, actor_platform_vector(actor)):
        raise ForbiddenError("只能操作平台权限严格低于自身的用户账号")


async def can_actor_manage_user(
    db: AsyncSession, actor: CurrentUser, target_user_id: int
) -> bool:
    """判断操作者是否有权管理指定平台账号（供列表/详情展示收敛）。"""
    if is_platform_admin(actor):
        return True
    is_target_admin, target_vec = await user_platform_vector(db, target_user_id)
    if is_target_admin:
        return False
    return is_strictly_lower_than(target_vec, actor_platform_vector(actor))


async def create_user(
    db: AsyncSession,
    *,
    username: str,
    display_name: str,
    email: str | None,
    phone: str | None,
    password: str,
    role_ids: list[int],
    actor: CurrentUser | None,
    ip: str | None = None,
    user_agent: str | None = None,
    path: str | None = None,
) -> tuple[SysUser, list[SysRole]]:
    normalized = _normalize_username(username)
    if not _USERNAME_RE.match(username.strip()):
        raise ValidationError("用户名只能包含字母、数字、下划线、点和短横线，长度 3–32")
    exists = (
        await db.execute(select(SysUser).where(SysUser.username_lower == normalized))
    ).scalar_one_or_none()
    if exists is not None:
        raise ConflictError("用户名已存在")
    roles = (
        await _validate_role_ids(db, role_ids)
        if role_ids
        else [await _default_platform_role(db)]
    )
    if role_ids:
        await _ensure_can_assign_roles(db, actor, roles)
    user = SysUser(
        username=username.strip(),
        username_lower=normalized,
        display_name=display_name.strip(),
        email=email,
        phone=phone,
        password_hash=await hash_password_async(password),
        status=UserStatus.ACTIVE.value,
        must_change_password=True,
        token_version=1,
        created_by=actor.id if actor and actor.id else None,
    )
    db.add(user)
    await db.flush()
    for role in roles:
        await db.execute(
            sys_user_role.insert().values(user_id=user.id, role_id=role.id)
        )
    add_audit(
        db,
        actor=actor,
        actor_username=actor.username if actor else None,
        action="user.create",
        resource="user",
        resource_id=user.id,
        detail={"username": user.username, "roles": [r.code for r in roles]},
        ip=ip,
        user_agent=user_agent,
        method="POST",
        path=path,
        status_code=201,
    )
    await db.commit()
    await read_cache.bump_epoch("u", user.id)
    await _emit_admin_notification(
        "admin.user_role_changed",
        actor=actor,
        owner_user_id=user.id,
        title="新账号已创建",
        message=(
            f"账号 {user.username} 已由 {actor.username if actor else 'system'} 创建，"
            "平台角色：" + "、".join(role.code for role in roles)
        ),
        payload={"roles": [role.code for role in roles]},
    )
    return user, roles


async def _is_system_admin(db: AsyncSession, user_id: int) -> bool:
    count = (
        await db.execute(
            select(func.count())
            .select_from(sys_user_role)
            .join(SysRole, SysRole.id == sys_user_role.c.role_id)
            .where(
                sys_user_role.c.user_id == user_id,
                SysRole.code == SYSTEM_ADMIN_CODE,
            )
        )
    ).scalar_one()
    return count > 0


async def _lock_user_rows_for_update(
    db: AsyncSession,
    user_ids: list[int],
    *,
    include_active_admins: bool = False,
) -> None:
    """A1-06：按 ``SysUser.id`` 升序统一预锁用户行（可同时锁定活跃管理员集合）。"""
    ids = sorted({int(uid) for uid in user_ids if uid is not None})
    conditions: list[Any] = []
    if ids:
        conditions.append(SysUser.id.in_(ids))
    if include_active_admins:
        admin_ids_subq = (
            select(sys_user_role.c.user_id)
            .join(SysRole, SysRole.id == sys_user_role.c.role_id)
            .where(SysRole.code == SYSTEM_ADMIN_CODE, SysRole.status == "ACTIVE")
        )
        conditions.append(
            and_(
                SysUser.id.in_(admin_ids_subq),
                SysUser.status == UserStatus.ACTIVE.value,
            )
        )
    if not conditions:
        return
    result = await db.execute(
        select(SysUser)
        .where(or_(*conditions))
        .order_by(SysUser.id.asc())
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    # P1-01：必须消费 Result，populate_existing 才会刷新 identity map 中已加载的行。
    if result is not None:
        result.scalars().all()


async def _count_active_admins(db: AsyncSession, exclude_user_id: int | None = None) -> int:
    # 锁定相关启用状态的管理员行，防止并发禁用/降权把最后一个系统管理员锁死。
    admin_ids_subq = (
        select(sys_user_role.c.user_id)
        .join(SysRole, SysRole.id == sys_user_role.c.role_id)
        .where(SysRole.code == SYSTEM_ADMIN_CODE)
    )
    stmt = (
        select(SysUser.id)
        .where(
            SysUser.id.in_(admin_ids_subq),
            SysUser.status == UserStatus.ACTIVE.value,
        )
        .order_by(SysUser.id.asc())
        .with_for_update()
    )
    rows = (await db.execute(stmt)).scalars().all()
    if exclude_user_id is None:
        return len(rows)
    return sum(1 for uid in rows if int(uid) != int(exclude_user_id))


async def _complete_pending_registration_approvals(
    db: AsyncSession, *, user: SysUser, previous_status: str, actor: CurrentUser | None
) -> list[int]:
    """AUDIT-013：账号由 PENDING 被直接改为 ACTIVE / DISABLED 时，同事务完结在途注册审批单。

    ACTIVE → ``APPROVED``；DISABLED → ``REJECTED``（记录直改原因与操作者）。
    仅 ``PENDING`` 的单据会被更新，其余状态一律不动。
    """
    if previous_status != UserStatus.PENDING.value or user.status not in {
        UserStatus.ACTIVE.value,
        UserStatus.DISABLED.value,
    }:
        return []
    final_status = (
        ApprovalStatus.APPROVED.value
        if user.status == UserStatus.ACTIVE.value
        else ApprovalStatus.REJECTED.value
    )
    # R2-A06：真实自助注册审批单的 requested_by_id 是待审批用户本人；管理员请求会话
    # 在 FORCE RLS 下不可见（p_approval_participant），必须走受控短作用域 bypass 收口。
    async with temporary_bypass_rls(db):
        rows = (
            await db.execute(
                select(ApprovalRequest)
                .where(
                    ApprovalRequest.kind == ApprovalKind.USER_REGISTRATION.value,
                    ApprovalRequest.resource_id == user.id,
                    ApprovalRequest.status == ApprovalStatus.PENDING.value,
                )
                .order_by(ApprovalRequest.id.asc())
                .with_for_update()
            )
        ).scalars().all()
        for row in rows:
            row.status = final_status
            row.reviewer_id = actor.id if actor else None
            row.reviewer_name = actor.username if actor else "system"
            row.reviewed_at = _now()
            row.review_comment = (
                f"管理员直接将账号状态改为 {user.status}，在途注册审批单自动完结"
            )
            row.result_resource_id = user.id
            # D3-06：审批时间线完全由 sys_audit_log 构建，自动完结必须留下裁决审计。
            add_audit(
                db,
                actor=actor,
                actor_username=actor.username if actor else "system",
                action=(
                    "approval.approved"
                    if final_status == ApprovalStatus.APPROVED.value
                    else "approval.rejected"
                ),
                resource="approval_request",
                resource_id=str(row.id),
                detail={
                    "kind": row.kind,
                    "approval_id": int(row.id),
                    "auto_completed_by_direct_action": True,
                    "user_status": user.status,
                },
            )
        if rows:
            await db.flush()
    return [int(row.id) for row in rows]


async def _notify_completed_registration_approvals(
    approval_ids: list[int], actor: CurrentUser | None
) -> None:
    """D3-06：直改账号状态完结注册审批后，补发 approval.approved / rejected 通知（非阻塞）。"""
    if not approval_ids:
        return
    try:
        from agent_eval.services.approvals.service import ApprovalService

        async with open_bypass_session() as db:
            rows = (
                await db.execute(
                    select(ApprovalRequest).where(ApprovalRequest.id.in_(approval_ids))
                )
            ).scalars().all()
        service = ApprovalService()
        for row in rows:
            outcome = (
                "approved"
                if str(row.status) == ApprovalStatus.APPROVED.value
                else "rejected"
            )
            await service._notify_decided(row, actor, outcome)
    except Exception:
        logger.exception("注册审批自动完结通知失败（已忽略）")


async def update_user(
    db: AsyncSession,
    *,
    user_id: int,
    display_name: str | None,
    email: str | None,
    phone: str | None,
    status: str | None,
    actor: CurrentUser | None,
    ip: str | None = None,
    user_agent: str | None = None,
    path: str | None = None,
) -> SysUser:
    user = await get_user(db, user_id)
    await _ensure_can_manage_target_user(db, actor, user.id)
    pre_target_is_admin = await _is_system_admin(db, user.id)
    status_requires_guard = status is not None and status != UserStatus.ACTIVE.value
    # A1-06：仅当目标账号已为系统管理员且需停用/锁定时，才在同一有序查询内锁定活跃管理员集合，
    # 避免对普通用户加锁时顺带锁住管理员行（与审批 FK FOR KEY SHARE 死锁）；
    # 锁后复核实时管理员身份，若并发刚晋升为管理员则 fail-closed 返回 409 要求重试。
    await _lock_user_rows_for_update(
        db,
        [int(user.id)],
        include_active_admins=bool(status_requires_guard and pre_target_is_admin),
    )
    target_is_admin = await _is_system_admin(db, user.id)
    if target_is_admin and not pre_target_is_admin:
        raise ConflictError("账号管理员角色已变更，请刷新后重试")
    # A-11：update_user 所有路径（含 profile-only）锁后统一复核平台层级与管理员身份。
    await _ensure_can_manage_target_user(db, actor, user.id)
    before = {
        "display_name": user.display_name,
        "email": user.email,
        "phone": user.phone,
        "status": user.status,
    }
    revoked_credentials: dict[str, int] | None = None
    if status is not None and status not in {s.value for s in UserStatus}:
        raise ValidationError("无效的账号状态")
    if (
        status == UserStatus.LOCKED.value
        and str(before["status"]) == UserStatus.PENDING.value
    ):
        # R3-A02：PENDING 注册账号直接锁定会令 USER_REGISTRATION 审批永久滞留且无法处置。
        raise ConflictError(
            "待审批注册账号不能直接锁定，请通过注册审批拒绝或设为停用"
        )
    # 无论变更为 DISABLED 还是 LOCKED，都必须触发防自锁与最后一位管理员保护
    if status is not None and status != UserStatus.ACTIVE.value:
        if actor and actor.id == user.id:
            raise ConflictError("不能停用或锁定当前登录账号")
        if target_is_admin and await _count_active_admins(db, user.id) == 0:
            raise ConflictError("至少保留一个启用状态的系统管理员")

    if display_name is not None:
        user.display_name = display_name.strip()
    if email is not None:
        user.email = email
    if phone is not None:
        user.phone = phone
    if status is not None:
        user.status = status
        if status != UserStatus.ACTIVE.value:
            # R2-A03 / R2-D03：进入 DISABLED / LOCKED 等非 ACTIVE 状态时，同事务递增
            # token_version 并永久吊销该用户全部 PAT 与其签发的有效邀请码；重新启用不复活。
            user.token_version += 1
            from agent_eval.services.workspaces.onboarding import (
                revoke_all_user_credentials,
            )

            revoked_credentials = await revoke_all_user_credentials(
                db,
                user_id=int(user.id),
                reason=f"user_status_{status}",
                actor=actor,
            )
    if status == UserStatus.ACTIVE.value:
        user.locked_until = None
        user.failed_login_count = 0
    # AUDIT-013：管理员直接变更待审批账号状态时，同事务完结其在途 USER_REGISTRATION 审批单，
    # 避免另一管理员随后再点「拒绝 / 通过」把已激活账号禁用或把已禁用账号重新激活。
    completed_registrations = await _complete_pending_registration_approvals(
        db, user=user, previous_status=str(before["status"]), actor=actor
    )

    add_audit(
        db,
        actor=actor,
        actor_username=actor.username if actor else None,
        action="user.update",
        resource="user",
        resource_id=user.id,
        detail={
            "before": before,
            "after": {
                "display_name": user.display_name,
                "email": user.email,
                "phone": user.phone,
                "status": user.status,
            },
            "completed_registration_approvals": completed_registrations,
            "revoked_credentials": revoked_credentials,
        },
        ip=ip,
        user_agent=user_agent,
        method="PATCH",
        path=path,
        status_code=200,
    )
    await db.commit()
    await read_cache.bump_epoch("u", user.id)
    await _notify_completed_registration_approvals(completed_registrations, actor)
    await _emit_admin_notification(
        "admin.user_role_changed",
        actor=actor,
        owner_user_id=user.id,
        title="账号信息变更",
        message=(
            f"账号 {user.username} 的状态 / 基本信息已被 "
            f"{actor.username if actor else 'system'} 更新"
        ),
        payload={"before": before, "after": {"status": user.status}},
    )
    return user


async def set_user_roles(
    db: AsyncSession,
    *,
    user_id: int,
    role_ids: list[int],
    actor: CurrentUser | None,
    ip: str | None = None,
    user_agent: str | None = None,
    path: str | None = None,
) -> list[SysRole]:
    user = await get_user(db, user_id)
    if actor and actor.id == user.id:
        raise ConflictError("不能修改自己的角色")
    await _ensure_can_manage_target_user(db, actor, user.id)
    roles = await _validate_role_ids(db, role_ids)
    await _ensure_can_assign_roles(db, actor, roles)
    pre_was_admin = await _is_system_admin(db, user.id)
    will_admin = any(role.code == SYSTEM_ADMIN_CODE for role in roles)
    # A1-06：仅当目标账号已为系统管理员且将被降权时锁定全部活跃管理员集合；
    # 锁后复核实时管理员身份，若并发刚晋升为管理员则 fail-closed 返回 409 要求重试。
    await _lock_user_rows_for_update(
        db,
        [int(user.id)],
        include_active_admins=bool(pre_was_admin and not will_admin),
    )
    # A-11：锁后再复核一次操作者层级，防止目标在锁前检查后被并发提升为管理员。
    await _ensure_can_manage_target_user(db, actor, user.id)
    was_admin = await _is_system_admin(db, user.id)
    if was_admin and not will_admin and not pre_was_admin:
        raise ConflictError("账号管理员角色已变更，请刷新后重试")
    if was_admin and not will_admin and await _count_active_admins(db, user.id) == 0:
        raise ConflictError("至少保留一个启用状态的系统管理员")

    await db.execute(delete(sys_user_role).where(sys_user_role.c.user_id == user.id))
    for role in roles:
        await db.execute(
            sys_user_role.insert().values(user_id=user.id, role_id=role.id)
        )
    user.token_version += 1
    add_audit(
        db,
        actor=actor,
        actor_username=actor.username if actor else None,
        action="user.assign_roles",
        resource="user",
        resource_id=user.id,
        detail={"roles": [r.code for r in roles]},
        ip=ip,
        user_agent=user_agent,
        method="PUT",
        path=path,
        status_code=200,
    )
    await db.commit()
    await read_cache.bump_epoch("u", user_id)
    await read_cache.bump_epoch("roles", "global")
    await _emit_admin_notification(
        "admin.user_role_changed",
        actor=actor,
        owner_user_id=user.id,
        title="账号角色变更",
        message=(
            f"账号 {user.username} 的平台角色已被 "
            f"{actor.username if actor else 'system'} 调整为："
            + "、".join(role.code for role in roles)
        ),
        payload={"roles": [role.code for role in roles]},
    )
    return roles


async def reset_password(
    db: AsyncSession,
    *,
    user_id: int,
    actor: CurrentUser | None,
    ip: str | None = None,
    user_agent: str | None = None,
    path: str | None = None,
) -> str:
    user = await get_user(db, user_id)
    await _ensure_can_manage_target_user(db, actor, user.id)
    pre_target_is_admin = await _is_system_admin(db, user.id)
    # A1-06：先锁用户行，再更新密码并吊销 Token（User → Token）。
    await _lock_user_rows_for_update(db, [int(user.id)])
    # A-11：锁后复核平台管理员身份与层级，防止并发晋升管理员后仍被低权限操作者重置密码。
    target_is_admin = await _is_system_admin(db, user.id)
    if target_is_admin and not pre_target_is_admin:
        raise ConflictError("账号管理员角色已变更，请刷新后重试")
    await _ensure_can_manage_target_user(db, actor, user.id)
    temp = _generate_temp_password()
    user.password_hash = await hash_password_async(temp)
    user.must_change_password = True
    user.failed_login_count = 0
    user.locked_until = None
    if user.status == UserStatus.LOCKED.value:
        user.status = UserStatus.ACTIVE.value
    user.token_version += 1
    # AUDIT-004：同事务吊销该账号全部未吊销 PAT / MCP 令牌，与下方「历史令牌已全部吊销」
    # 安全事件保持一致，避免攻击者此前签发的 ae_pat_ 令牌在密码重置后仍然有效。
    revoked_tokens = (
        await db.execute(
            update(SysApiToken)
            .where(SysApiToken.user_id == user.id, SysApiToken.revoked_at.is_(None))
            .values(revoked_at=now())
        )
    ).rowcount
    # A-09：改密同事务吊销该用户签发的全部未失效邀请码（免审批 bearer 授权必须同步收回）。
    from agent_eval.services.workspaces.onboarding import revoke_invites_created_by

    revoked_invites = await revoke_invites_created_by(
        db, user_id=int(user.id), reason="password_changed", all_scopes=True
    )
    add_audit(
        db,
        actor=actor,
        actor_username=actor.username if actor else None,
        action="user.reset_password",
        resource="user",
        resource_id=user.id,
        detail={
            "revoked_tokens": int(revoked_tokens or 0),
            "revoked_invites": int(revoked_invites or 0),
        },
        ip=ip,
        user_agent=user_agent,
        method="POST",
        path=path,
        status_code=200,
    )
    await db.commit()
    await read_cache.bump_epoch("u", user_id)
    await _emit_admin_notification(
        "admin.user_role_changed",
        actor=actor,
        owner_user_id=user.id,
        title="账号密码已重置",
        message=f"账号 {user.username} 的密码已被 {actor.username if actor else 'system'} 重置",
        payload={"reason": "reset_password"},
    )
    await _emit_admin_notification(
        "admin.security_event",
        actor=actor,
        owner_user_id=user.id,
        title="平台安全事件：令牌吊销",
        message=f"账号 {user.username} 密码重置，历史令牌已全部吊销",
        level="warning",
        payload={"reason": "token_revoked_by_reset_password"},
    )
    return temp


async def unlock_user(
    db: AsyncSession,
    *,
    user_id: int,
    actor: CurrentUser | None,
    ip: str | None = None,
    user_agent: str | None = None,
    path: str | None = None,
) -> SysUser:
    user = await get_user(db, user_id)
    await _ensure_can_manage_target_user(db, actor, user.id)
    pre_target_is_admin = await _is_system_admin(db, user.id)
    # 统一先锁并刷新 SysUser 行，避免并发停用（DISABLED）被解锁 TOCTOU 复活。
    await _lock_user_rows_for_update(db, [int(user.id)])
    # A-11：锁后复核平台管理员身份与层级，防止并发晋升后低权限操作者继续解锁。
    target_is_admin = await _is_system_admin(db, user.id)
    if target_is_admin and not pre_target_is_admin:
        raise ConflictError("账号管理员角色已变更，请刷新后重试")
    await _ensure_can_manage_target_user(db, actor, user.id)
    if user.status == UserStatus.DISABLED.value:
        # 解锁只恢复「锁定」语义；禁用是管理员的明确处置，需走「编辑账号
        # 状态」恢复，不能被解锁接口绕过复活。
        raise ConflictError("账号已被禁用，不能通过解锁恢复，请编辑账号状态为启用")
    if user.status == UserStatus.PENDING.value:
        raise ConflictError("待审批注册账号不能通过解锁激活，请通过注册审批处理")
    if user.status == UserStatus.LOCKED.value:
        # 历史遗留：若账号仍存在在途注册审批，禁止解锁绕过注册审批直接激活。
        from agent_eval.db.session import temporary_bypass_rls

        async with temporary_bypass_rls(db):
            pending_registration = await db.scalar(
                select(ApprovalRequest.id).where(
                    ApprovalRequest.kind == ApprovalKind.USER_REGISTRATION.value,
                    ApprovalRequest.resource_id == int(user.id),
                    ApprovalRequest.status == ApprovalStatus.PENDING.value,
                )
            )
        if pending_registration is not None:
            raise ConflictError(
                "该账号存在待审批注册申请，不能通过解锁绕过注册审批，请先处置注册审批"
            )
    user.status = UserStatus.ACTIVE.value
    user.failed_login_count = 0
    user.locked_until = None
    add_audit(
        db,
        actor=actor,
        actor_username=actor.username if actor else None,
        action="user.unlock",
        resource="user",
        resource_id=user.id,
        ip=ip,
        user_agent=user_agent,
        method="POST",
        path=path,
        status_code=200,
    )
    await db.commit()
    await read_cache.bump_epoch("u", user.id)
    await _emit_admin_notification(
        "admin.user_role_changed",
        actor=actor,
        owner_user_id=user.id,
        title="账号已解锁",
        message=f"账号 {user.username} 已被 {actor.username if actor else 'system'} 解锁",
        payload={"reason": "unlock"},
    )
    return user


async def change_password(
    db: AsyncSession,
    *,
    user_id: int,
    old_password: str,
    new_password: str,
    actor: CurrentUser | None,
    ip: str | None = None,
    user_agent: str | None = None,
    path: str | None = None,
) -> SysUser:
    user = await get_user(db, user_id)
    if not await verify_password_async(old_password, user.password_hash):
        raise AppError("原密码错误", code="AUTH_FAILED", status_code=400)
    if len(new_password) < 8:
        raise ValidationError("新密码长度至少为 8 位")
    if new_password == old_password:
        raise ValidationError("新密码不能与原密码相同")
    # A1-06：先锁用户行，再更新密码并吊销 Token（User → Token）。
    await _lock_user_rows_for_update(db, [int(user.id)])
    user.password_hash = await hash_password_async(new_password)
    user.must_change_password = False
    user.token_version += 1
    # MCP-16：与 reset_password 同口径——用户自行改密（常见于怀疑凭据泄露）时，必须在
    # 同一事务内吊销该账号全部未吊销的 PAT / MCP 令牌。令牌校验不依赖 token_version，
    # 仅递增 token_version 只会让登录会话失效，已签发的 ae_pat_ 令牌仍可继续调用 /mcp 与 REST。
    revoked_tokens = (
        await db.execute(
            update(SysApiToken)
            .where(SysApiToken.user_id == user.id, SysApiToken.revoked_at.is_(None))
            .values(revoked_at=now())
        )
    ).rowcount
    # A-09：自行改密与管理员重置同口径，同事务吊销该用户签发的全部未失效邀请码。
    from agent_eval.services.workspaces.onboarding import revoke_invites_created_by

    revoked_invites = await revoke_invites_created_by(
        db, user_id=int(user.id), reason="password_changed", all_scopes=True
    )
    add_audit(
        db,
        actor=actor,
        actor_username=actor.username if actor else None,
        action="auth.change_password",
        resource="auth",
        resource_id=user.id,
        detail={
            "revoked_tokens": int(revoked_tokens or 0),
            "revoked_invites": int(revoked_invites or 0),
        },
        ip=ip,
        user_agent=user_agent,
        method="POST",
        path=path,
        status_code=200,
    )
    await db.commit()
    await read_cache.bump_epoch("u", user.id)
    return user


@dataclass(slots=True)
class RoleUsage:
    """角色真实人数统计（ARCH-001 §3.3）：按作用域分表统计。"""

    user_counts: dict[int, int]
    seat_counts: dict[int, int]
    permission_counts: dict[int, int]

    def of(self, role: SysRole) -> tuple[int, int, int]:
        return (
            self.user_counts.get(role.id, 0),
            self.seat_counts.get(role.id, 0),
            self.permission_counts.get(role.id, 0),
        )


async def role_usage(db: AsyncSession) -> RoleUsage:
    """PLATFORM 查 sys_user_role；DOMAIN 查 domain_member；PROJECT 查 project_member。

    ``user_counts`` 为去重人数，``seat_counts`` 为席位数（同一用户可在多个项目/领域占席）。
    """
    platform_counts = dict(
        (
            await db.execute(
                select(sys_user_role.c.role_id, func.count(func.distinct(sys_user_role.c.user_id)))
                .group_by(sys_user_role.c.role_id)
            )
        ).all()
    )
    domain_rows = (
        await db.execute(
            select(
                DomainMember.role_id,
                func.count(func.distinct(DomainMember.user_id)),
                func.count(DomainMember.id),
            ).group_by(DomainMember.role_id)
        )
    ).all()
    project_rows = (
        await db.execute(
            select(
                ProjectMember.role_id,
                func.count(func.distinct(ProjectMember.user_id)),
                func.count(ProjectMember.id),
            ).group_by(ProjectMember.role_id)
        )
    ).all()
    user_counts: dict[int, int] = dict(platform_counts)
    seat_counts: dict[int, int] = dict(platform_counts)
    for role_id, users, seats in (*domain_rows, *project_rows):
        user_counts[int(role_id)] = int(users)
        seat_counts[int(role_id)] = int(seats)
    permission_counts = dict(
        (
            await db.execute(
                select(sys_role_permission.c.role_id, func.count()).group_by(
                    sys_role_permission.c.role_id
                )
            )
        ).all()
    )
    return RoleUsage(user_counts, seat_counts, permission_counts)


async def role_counts(db: AsyncSession) -> tuple[dict[int, int], dict[int, int]]:
    """兼容旧调用：返回 (真实人数, 权限数)。"""
    usage = await role_usage(db)
    return usage.user_counts, usage.permission_counts


async def list_roles(db: AsyncSession) -> list[tuple[SysRole, int, int, int]]:
    roles = (await db.execute(select(SysRole).order_by(SysRole.id))).scalars().all()
    usage = await role_usage(db)
    return [(role, *usage.of(role)) for role in roles]


async def role_permission_codes(db: AsyncSession, role_id: int) -> list[str]:
    rows = await db.execute(
        select(SysPermission.code)
        .join(sys_role_permission, sys_role_permission.c.permission_id == SysPermission.id)
        .where(sys_role_permission.c.role_id == role_id)
        .order_by(SysPermission.sort)
    )
    return list(rows.scalars().all())


async def get_role_detail(
    db: AsyncSession, role_id: int
) -> tuple[SysRole, int, int, int, list[str]]:
    role = await db.get(SysRole, role_id)
    if role is None:
        raise NotFoundError("角色不存在")
    usage = await role_usage(db)
    codes = await role_permission_codes(db, role.id)
    return role, *usage.of(role), codes


async def _validate_permission_codes(
    db: AsyncSession, codes: list[str], *, scope: str
) -> list[SysPermission]:
    """校验权限码存在且全部属于角色作用域（ARCH-001 §3.1 作用域严格隔离）。"""
    if not codes:
        return []
    rows = await db.execute(select(SysPermission).where(SysPermission.code.in_(codes)))
    permissions = list(rows.scalars().all())
    if len({p.code for p in permissions}) != len(set(codes)):
        raise ValidationError("包含不存在的权限码")
    foreign = sorted(p.code for p in permissions if (p.scope or "PROJECT") != scope)
    if foreign:
        raise ValidationError(
            f"{scope} 作用域的角色不能勾选其他作用域的权限码: {', '.join(foreign)}"
        )
    return permissions


def _normalize_scope(scope: str | None, *, default: str = "PLATFORM") -> str:
    value = (scope or default).strip().upper()
    if value not in {"PLATFORM", "DOMAIN", "PROJECT"}:
        raise ValidationError("角色作用域只能是 PLATFORM / DOMAIN / PROJECT")
    return value


async def _validate_derived_roles(
    db: AsyncSession, *, scope: str, dev_role_id: int | None, qa_role_id: int | None
) -> tuple[int | None, int | None]:
    """仅 DOMAIN 角色可配置派生角色；派生角色必须是活跃的 PROJECT 角色。"""
    if scope != "DOMAIN":
        if dev_role_id is not None or qa_role_id is not None:
            raise ValidationError("仅业务域（DOMAIN）角色可配置 DEV / QA 派生角色")
        return None, None
    for label, role_id in (("DEV", dev_role_id), ("QA", qa_role_id)):
        if role_id is None:
            continue
        role = await db.get(SysRole, role_id)
        if role is None or role.scope != "PROJECT" or role.status != "ACTIVE":
            raise ValidationError(f"{label} 派生角色必须是活跃的项目（PROJECT）角色")
    return dev_role_id, qa_role_id


async def _bump_token_version_for_role_users(db: AsyncSession, role_id: int) -> list[int]:
    """降权 / 禁用角色：同步递增持有该角色的全部用户 token_version（三层成员表）。

    覆盖范围：平台角色持有者、直属 ``DomainMember`` / ``ProjectMember`` 持有者，以及
    通过 ``dev_role_id`` / ``qa_role_id`` 派生引用该 PROJECT 角色的 ``DomainMember`` 用户。
    返回受影响的用户 ID 列表（供令牌同步吊销）。
    """
    direct = select(sys_user_role.c.user_id).where(sys_user_role.c.role_id == role_id)
    affected_ids: set[int] = set((await db.execute(direct)).scalars().all())
    for member_model in (DomainMember, ProjectMember):
        rows = await db.execute(
            select(member_model.user_id).where(member_model.role_id == role_id)
        )
        affected_ids.update(int(item) for item in rows.scalars().all())
    derived_rows = await db.execute(
        select(DomainMember.user_id)
        .join(SysRole, SysRole.id == DomainMember.role_id)
        .where(or_(SysRole.dev_role_id == role_id, SysRole.qa_role_id == role_id))
    )
    affected_ids.update(int(item) for item in derived_rows.scalars().all())
    if not affected_ids:
        return []
    await db.execute(
        SysUser.__table__.update()
        .where(SysUser.id.in_(affected_ids))
        .values(token_version=SysUser.token_version + 1)
    )
    return sorted(affected_ids)


async def _sync_tokens_for_users(db: AsyncSession, user_ids: list[int], *, reason: str) -> None:
    """按用户逐个收敛令牌（失去资格项目的 PAT 立即吊销）。"""
    if not user_ids:
        return
    from agent_eval.services.workspaces.onboarding import sync_tokens_after_membership_change

    for uid in user_ids:
        await sync_tokens_after_membership_change(db, int(uid), reason=reason)


def _actor_role_compare_perms(actor: CurrentUser, *, scope: str) -> frozenset[str]:
    if scope == "PLATFORM":
        return frozenset(actor.permissions) - PAT_ALLOWED_PLATFORM_PERMISSIONS
    return frozenset(actor.permissions)


async def _role_compare_perms(db: AsyncSession, role: SysRole) -> frozenset[str]:
    perms = await role_effective_permissions(db, role)
    if role.scope == "PLATFORM":
        return perms - PAT_ALLOWED_PLATFORM_PERMISSIONS
    return perms


async def is_role_grantable_by_actor(
    db: AsyncSession, actor: CurrentUser, role: SysRole
) -> bool:
    """操作者是否可将指定角色授予他人（权限 <= 自身，且非超管不得授 SYSTEM_ADMIN）。"""
    if is_platform_admin(actor):
        return True
    if role.code == SYSTEM_ADMIN_CODE:
        return False
    target_perms = await _role_compare_perms(db, role)
    actor_perms = _actor_role_compare_perms(actor, scope=role.scope or "PLATFORM")
    return target_perms.issubset(actor_perms)


async def can_actor_manage_role(
    db: AsyncSession, actor: CurrentUser, role: SysRole
) -> bool:
    """操作者是否可编辑/授权/停用/删除指定角色（锁定角色除外且严格低于自身）。"""
    if role.code in {SYSTEM_ADMIN_CODE, DEFAULT_PLATFORM_ROLE_CODE}:
        return False
    if is_platform_admin(actor):
        return True
    target_perms = await _role_compare_perms(db, role)
    actor_perms = _actor_role_compare_perms(actor, scope=role.scope or "PLATFORM")
    return is_strictly_lower_than((target_perms,), (actor_perms,))


async def _ensure_can_manage_role(
    db: AsyncSession, actor: CurrentUser | None, role: SysRole
) -> None:
    """非系统管理员不得修改/停用/启用/删除系统管理员角色或权限不低于自身的角色。"""
    if actor is None or is_platform_admin(actor):
        return
    if role.code == SYSTEM_ADMIN_CODE:
        raise ForbiddenError("非系统管理员不能修改系统管理员角色")
    target_perms = await _role_compare_perms(db, role)
    actor_perms = _actor_role_compare_perms(actor, scope=role.scope or "PLATFORM")
    if not is_strictly_lower_than((target_perms,), (actor_perms,)):
        raise ForbiddenError("只能管理权限严格低于自身的角色")


async def _ensure_can_grant_derived_roles(
    db: AsyncSession,
    actor: CurrentUser | None,
    *,
    dev_role_id: int | None,
    qa_role_id: int | None,
) -> None:
    """非系统管理员创建或调整 DOMAIN 角色时，派生 DEV/QA 角色权限不得超出自身。"""
    if actor is None or is_platform_admin(actor):
        return
    for role_id in (dev_role_id, qa_role_id):
        if role_id is None:
            continue
        derived = await db.get(SysRole, int(role_id))
        if derived is None:
            continue
        derived_perms = await _role_permission_codes(db, [int(derived.id)])
        if not derived_perms.issubset(actor.permissions):
            raise ForbiddenError("不能将派生项目权限超出自身范围的角色绑定到项目角色")


def _ensure_role_not_locked(role: SysRole, *, action: str) -> None:
    """锁定内置角色：SYSTEM_ADMIN 不可修改/禁用/删除；PLATFORM_MEMBER 恒为空权限底座。"""
    if role.code == SYSTEM_ADMIN_CODE and action in {"update", "disable", "delete", "permissions"}:
        raise ConflictError("系统管理员为内置锁定角色，不能修改、禁用或删除")
    if role.code == DEFAULT_PLATFORM_ROLE_CODE and action in {"disable", "delete"}:
        raise ConflictError("普通平台成员为内置锁定角色，不能禁用或删除")


async def create_role(
    db: AsyncSession,
    *,
    code: str,
    name: str,
    description: str | None,
    data_scope: str,
    permission_codes: list[str],
    actor: CurrentUser | None,
    scope: str | None = None,
    dev_role_id: int | None = None,
    qa_role_id: int | None = None,
    ip: str | None = None,
    user_agent: str | None = None,
    path: str | None = None,
) -> SysRole:
    code = code.strip()
    if not _ROLE_CODE_RE.match(code):
        raise ValidationError("角色编码必须为大写字母、数字或下划线，长度 2–64")
    exists = (await db.execute(select(SysRole).where(SysRole.code == code))).scalar_one_or_none()
    if exists is not None:
        raise ConflictError("角色编码已存在")
    if data_scope != "ALL":
        raise ValidationError("当前版本暂仅支持 ALL 数据范围，ENV/OWN 尚未开放")
    if code in {SYSTEM_ADMIN_CODE, DEFAULT_PLATFORM_ROLE_CODE, PLATFORM_AUDITOR_CODE}:
        raise ConflictError("不能创建与内置锁定角色同编码的角色")
    scope_value = _normalize_scope(scope)
    dev_id, qa_id = await _validate_derived_roles(
        db, scope=scope_value, dev_role_id=dev_role_id, qa_role_id=qa_role_id
    )
    _ensure_can_grant_permissions(actor, permission_codes)
    await _ensure_can_grant_derived_roles(db, actor, dev_role_id=dev_id, qa_role_id=qa_id)
    permissions = await _validate_permission_codes(db, permission_codes, scope=scope_value)
    if scope_value == "DOMAIN" and dev_id is None and qa_id is None:
        raise ValidationError("业务域角色至少需要配置一个 DEV 或 QA 派生角色")
    role = SysRole(
        code=code,
        name=name.strip(),
        description=description,
        data_scope=data_scope,
        is_system=False,
        status="ACTIVE",
        scope=scope_value,
        dev_role_id=dev_id,
        qa_role_id=qa_id,
    )
    db.add(role)
    await db.flush()
    for permission in permissions:
        await db.execute(
            sys_role_permission.insert().values(
                role_id=role.id, permission_id=permission.id
            )
        )
    add_audit(
        db,
        actor=actor,
        actor_username=actor.username if actor else None,
        action="role.create",
        resource="role",
        resource_id=role.id,
        detail={
            "code": role.code,
            "scope": scope_value,
            "permissions": permission_codes,
            "dev_role_id": dev_id,
            "qa_role_id": qa_id,
        },
        ip=ip,
        user_agent=user_agent,
        method="POST",
        path=path,
        status_code=201,
    )
    await db.commit()
    await read_cache.bump_epoch("roles", "global")
    return role


async def update_role(
    db: AsyncSession,
    *,
    role_id: int,
    name: str | None,
    description: str | None,
    data_scope: str | None,
    status: str | None,
    actor: CurrentUser | None,
    dev_role_id: int | None = None,
    qa_role_id: int | None = None,
    ip: str | None = None,
    user_agent: str | None = None,
    path: str | None = None,
) -> SysRole:
    role = await db.get(SysRole, role_id)
    if role is None:
        raise NotFoundError("角色不存在")
    await _ensure_can_manage_role(db, actor, role)
    if data_scope is not None and data_scope != "ALL":
        raise ValidationError("当前版本暂仅支持 ALL 数据范围，ENV/OWN 尚未开放")
    if status is not None and status not in {"ACTIVE", "DISABLED"}:
        raise ValidationError("无效的角色状态")
    if role.is_system and status == "DISABLED":
        raise ConflictError("内置角色不能禁用")
    _ensure_role_not_locked(role, action="disable" if status == "DISABLED" else "update")
    if (dev_role_id is not None or qa_role_id is not None) and role.scope != "DOMAIN":
        raise ValidationError("仅业务域（DOMAIN）角色可配置 DEV / QA 派生角色")
    if role.scope == "DOMAIN" and (dev_role_id is not None or qa_role_id is not None):
        old_dev, old_qa = role.dev_role_id, role.qa_role_id
        dev_id, qa_id = await _validate_derived_roles(
            db, scope="DOMAIN", dev_role_id=dev_role_id, qa_role_id=qa_role_id
        )
        await _ensure_can_grant_derived_roles(db, actor, dev_role_id=dev_id, qa_role_id=qa_id)
        role.dev_role_id = dev_id
        role.qa_role_id = qa_id
        if (dev_id, qa_id) != (old_dev, old_qa):
            # 派生关系变化 = 持有者项目权限变化：递增 token_version 并同步吊销令牌
            await db.flush()
            affected = await _bump_token_version_for_role_users(db, role.id)
            await _sync_tokens_for_users(db, affected, reason="domain_role_derivation_changed")
    if name is not None:
        role.name = name.strip()
    if description is not None:
        role.description = description
    if data_scope is not None:
        role.data_scope = data_scope
    if status is not None:
        role.status = status
        if status == "DISABLED":
            # R2-01：先落库角色禁用状态，再按实时 ACTIVE 角色资格同步吊销持有者 PAT。
            await db.flush()
            affected = await _bump_token_version_for_role_users(db, role.id)
            await _sync_tokens_for_users(db, affected, reason="role_disabled")
            # AUDIT-044：角色禁用后，指向该角色的邀请码不得继续兑换。
            from agent_eval.services.workspaces.onboarding import (
                revoke_invites_for_role,
            )

            await revoke_invites_for_role(db, role_id=int(role.id), reason="role_disabled")
    add_audit(
        db,
        actor=actor,
        actor_username=actor.username if actor else None,
        action="role.update",
        resource="role",
        resource_id=role.id,
        detail={
            "name": role.name,
            "data_scope": role.data_scope,
            "status": role.status,
            "dev_role_id": role.dev_role_id,
            "qa_role_id": role.qa_role_id,
        },
        ip=ip,
        user_agent=user_agent,
        method="PATCH",
        path=path,
        status_code=200,
    )
    await db.commit()
    await read_cache.bump_epoch("roles", "global")
    return role


async def set_role_permissions(
    db: AsyncSession,
    *,
    role_id: int,
    permission_codes: list[str],
    actor: CurrentUser | None,
    ip: str | None = None,
    user_agent: str | None = None,
    path: str | None = None,
) -> list[str]:
    role = await db.get(SysRole, role_id)
    if role is None:
        raise NotFoundError("角色不存在")
    _ensure_role_not_locked(role, action="permissions")
    if role.code == DEFAULT_PLATFORM_ROLE_CODE and permission_codes:
        raise ConflictError("普通平台成员为内置空权限底座，不能授予业务权限")
    # AUDIT-007：内置角色（除 PLATFORM_MEMBER 底座）不允许清空全部权限。
    # 运行时算权已改为严格按 sys_role_permission（fail-closed），清空会让持有者瞬间
    # 失去全部能力且与界面语义不符；如需最小权限请保留至少一条权限或改用自定义角色。
    if (
        role.is_system
        and role.code != DEFAULT_PLATFORM_ROLE_CODE
        and role.code != SYSTEM_ADMIN_CODE
        and not permission_codes
    ):
        raise ConflictError("内置角色不允许清空全部权限，请至少保留一项权限或改用自定义角色")
    await _ensure_can_manage_role(db, actor, role)
    _ensure_can_grant_permissions(actor, permission_codes)
    permissions = await _validate_permission_codes(
        db, permission_codes, scope=role.scope or "PLATFORM"
    )
    before = set(await role_permission_codes(db, role.id))
    after = set(permission_codes)
    downgraded = bool(before - after)
    await db.execute(
        delete(sys_role_permission).where(sys_role_permission.c.role_id == role.id)
    )
    for permission in permissions:
        await db.execute(
            sys_role_permission.insert().values(
                role_id=role.id, permission_id=permission.id
            )
        )
    if downgraded:
        await db.flush()
        affected = await _bump_token_version_for_role_users(db, role.id)
        await _sync_tokens_for_users(db, affected, reason="role_permissions_downgraded")
    add_audit(
        db,
        actor=actor,
        actor_username=actor.username if actor else None,
        action="role.update_permissions",
        resource="role",
        resource_id=role.id,
        detail={"permissions": sorted(after), "removed": sorted(before - after)},
        ip=ip,
        user_agent=user_agent,
        method="PUT",
        path=path,
        status_code=200,
    )
    await db.commit()
    await read_cache.bump_epoch("roles", "global")
    return sorted(after)


async def role_reference_summary(db: AsyncSession, role_id: int) -> dict[str, int]:
    """删除自定义角色前的 6 处引用综合校验（ARCH-001 §3.3）。"""
    platform_users = (
        await db.execute(
            select(func.count()).select_from(sys_user_role).where(
                sys_user_role.c.role_id == role_id
            )
        )
    ).scalar_one()
    domain_members = (
        await db.execute(
            select(func.count()).select_from(DomainMember).where(DomainMember.role_id == role_id)
        )
    ).scalar_one()
    project_members = (
        await db.execute(
            select(func.count()).select_from(ProjectMember).where(
                ProjectMember.role_id == role_id
            )
        )
    ).scalar_one()
    derived_by = (
        await db.execute(
            select(func.count())
            .select_from(SysRole)
            .where(
                or_(SysRole.dev_role_id == role_id, SysRole.qa_role_id == role_id)
            )
        )
    ).scalar_one()
    invites = (
        await db.execute(
            select(func.count())
            .select_from(ProjectInvite)
            .where(
                ProjectInvite.role_id == role_id,
                ProjectInvite.revoked_at.is_(None),
                or_(
                    ProjectInvite.expires_at.is_(None),
                    ProjectInvite.expires_at > now(),
                ),
            )
        )
    ).scalar_one()
    # A-06：平台管理员无项目/域上下文时普通 RLS 会隐藏他人的 PENDING 审批单，
    # 必须在受控 bypass 内统计全部待处理 ACCESS 引用，避免误删仍被审批引用的角色。
    async with temporary_bypass_rls(db):
        pending_requests = (
            await db.execute(
                select(func.count()).select_from(ApprovalRequest).where(
                    ApprovalRequest.status == "PENDING",
                    ApprovalRequest.category == "ACCESS",
                    or_(
                        ApprovalRequest.detail_json["requested_role_id"].as_integer()
                        == role_id,
                        ApprovalRequest.detail_json["approved_role_id"].as_integer()
                        == role_id,
                    ),
                )
            )
        ).scalar_one()
    return {
        "platform_users": int(platform_users),
        "domain_members": int(domain_members),
        "project_members": int(project_members),
        "derived_by_roles": int(derived_by),
        "active_invites": int(invites),
        "pending_requests": int(pending_requests),
    }


async def delete_role(
    db: AsyncSession,
    *,
    role_id: int,
    actor: CurrentUser | None,
    ip: str | None = None,
    user_agent: str | None = None,
    path: str | None = None,
) -> None:
    role = await db.get(SysRole, role_id)
    if role is None:
        raise NotFoundError("角色不存在")
    if role.is_system:
        raise ConflictError("内置角色不能删除")
    await _ensure_can_manage_role(db, actor, role)
    references = await role_reference_summary(db, role.id)
    if any(references.values()):
        raise ConflictError(
            "角色仍被引用，不能删除: "
            + ", ".join(f"{key}={value}" for key, value in references.items() if value)
        )
    await db.execute(delete(sys_role_permission).where(sys_role_permission.c.role_id == role.id))
    # A-06：活跃邀请已在引用检查中阻断 409；确认无活跃引用后清理已撤销/已过期的历史邀请，
    # 避免历史 ProjectInvite 的 RESTRICT 外键让自定义角色永远无法删除。
    await db.execute(
        delete(ProjectInvite).where(
            ProjectInvite.role_id == role.id,
            or_(
                ProjectInvite.revoked_at.is_not(None),
                and_(
                    ProjectInvite.expires_at.is_not(None),
                    ProjectInvite.expires_at <= now(),
                ),
            ),
        )
    )
    await db.delete(role)
    try:
        await db.flush()
    except IntegrityError as exc:
        await db.rollback()
        raise ConflictError("角色仍被引用，不能删除") from exc
    add_audit(
        db,
        actor=actor,
        actor_username=actor.username if actor else None,
        action="role.delete",
        resource="role",
        resource_id=role_id,
        ip=ip,
        user_agent=user_agent,
        method="DELETE",
        path=path,
        status_code=204,
    )
    try:
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        raise ConflictError("角色仍被引用，不能删除") from exc
    await read_cache.bump_epoch("roles", "global")


async def list_permissions(db: AsyncSession) -> list[SysPermission]:
    rows = await db.execute(select(SysPermission).order_by(SysPermission.sort, SysPermission.id))
    return list(rows.scalars().all())


async def list_audit_logs(
    db: AsyncSession,
    *,
    page: int = 1,
    page_size: int = 20,
    actor_id: int | None = None,
    action: str | None = None,
    resource: str | None = None,
    success: bool | None = None,
    date_from: datetime | None = None,
    date_to: datetime | None = None,
    project_id: int | None = None,
    domain_id: int | None = None,
) -> tuple[list[SysAuditLog], int]:
    filters = []
    if actor_id is not None:
        filters.append(SysAuditLog.actor_id == actor_id)
    action_filter = keyword_condition((SysAuditLog.action,), action)
    if action_filter is not None:
        filters.append(action_filter)
    if resource:
        filters.append(SysAuditLog.resource == resource)
    if success is not None:
        filters.append(SysAuditLog.success == success)
    if date_from is not None:
        filters.append(SysAuditLog.created_at >= date_from)
    if date_to is not None:
        filters.append(SysAuditLog.created_at <= date_to)
    if project_id is not None or domain_id is not None:
        # ARCH-001 §5.2 第 4 处漏洞：项目审计只返回「当前项目流水 + 同业务域共享事件」，
        # 彻底移除无条件混入平台全局日志（project_id IS NULL AND domain_id IS NULL）的越权逻辑。
        visibility = []
        if project_id is not None:
            visibility.append(SysAuditLog.project_id == project_id)
        if domain_id is not None:
            # 同业务域共享事件（含 QA → DEV 发布等跨阶段治理动作）对同域各阶段可见（P0-4）
            visibility.append(SysAuditLog.domain_id == domain_id)
        filters.append(or_(*visibility))

    count_stmt = select(func.count()).select_from(SysAuditLog)
    stmt = select(SysAuditLog)
    for item in filters:
        count_stmt = count_stmt.where(item)
        stmt = stmt.where(item)
    total = (await db.execute(count_stmt)).scalar_one()
    stmt = (
        stmt.order_by(SysAuditLog.created_at.desc(), SysAuditLog.id.desc())
        .offset((page - 1) * page_size)
        .limit(page_size)
    )
    return list((await db.execute(stmt)).scalars().all()), total


def permission_catalog_rows() -> list[dict[str, Any]]:
    return [
        {
            "code": item.code,
            "name": item.name,
            "module": item.module,
            "action": item.action,
            "description": item.description,
            "sort": item.sort,
            "scope": item.scope,
        }
        for item in PERMISSION_BY_CODE.values()
    ]
