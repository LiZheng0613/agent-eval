"""JWT 鉴权与当前用户加载。

新 Token 使用 ``sub=<user_id>``、``ver=<token_version>``；
旧 Token（sub 为用户名）只对引导管理员保留兼容。
"""

from __future__ import annotations

import asyncio
import hashlib
import re
import uuid
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import bcrypt
import jwt
from fastapi import Depends, HTTPException, Query, Request, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy import func, select, update
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from billing_qa.core.config import settings
from billing_qa.core.context import CurrentUser
from billing_qa.core.control_store import ControlStoreError, control_store
from billing_qa.core.exceptions import AppError
from billing_qa.core.permissions import ALL_PERMISSION_CODES, SYSTEM_ADMIN_CODE
from billing_qa.db.base import now as db_now
from billing_qa.db.session import SessionLocal, get_db
from billing_qa.models.enums import UserStatus
from billing_qa.models.user import (
    SysPermission,
    SysRole,
    SysUser,
    sys_role_permission,
    sys_user_role,
)
from billing_qa.models.workspace import (
    AgentDomain,
    Project,
    ProjectMember,
    SysApiToken,
)

_bearer = HTTPBearer(auto_error=False)
PAT_PREFIX = "bqb_pat_"


def hash_api_token(raw_token: str) -> str:
    return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()


#: PAT last_used_at 节流间隔（P3-09）：高频 MCP 请求不应每次都落库
PAT_LAST_USED_THROTTLE_SECONDS = 300


def pat_last_used_due(last_used_at: datetime | None, reference: datetime | None = None) -> bool:
    """判断是否需要更新 PAT 的 last_used_at：从未记录或距上次超过节流间隔。"""
    if last_used_at is None:
        return True
    current = reference or datetime.now(UTC)
    last = last_used_at if last_used_at.tzinfo is not None else last_used_at.replace(tzinfo=UTC)
    return (current - last).total_seconds() >= PAT_LAST_USED_THROTTLE_SECONDS


#: 密码策略：最小长度与 bcrypt 最大字节数（超过 72 字节会被 bcrypt 静默截断，必须显式拒绝）
PASSWORD_MIN_LENGTH = 8
PASSWORD_MAX_BYTES = 72


def validate_password_strength(password: str) -> str:
    """校验密码策略：长度 ≥ 8 且 UTF-8 字节数 ≤ 72；不满足抛 ValueError（Schema 层转 422）。"""
    value = (password or "").strip()
    if len(value) < PASSWORD_MIN_LENGTH:
        raise ValueError(f"密码长度不能少于 {PASSWORD_MIN_LENGTH} 位")
    if len(value.encode("utf-8")) > PASSWORD_MAX_BYTES:
        raise ValueError(
            f"密码过长：UTF-8 编码后不能超过 {PASSWORD_MAX_BYTES} 字节（约 {PASSWORD_MAX_BYTES // 3} 个汉字）"
        )
    return value


def hash_password(password: str) -> str:
    """bcrypt 哈希；超过 72 字节直接拒绝，避免静默截断。"""
    if len(password.encode("utf-8")) > PASSWORD_MAX_BYTES:
        raise ValueError("密码超过 bcrypt 72 字节上限")
    return bcrypt.hashpw(password.encode("utf-8"), bcrypt.gensalt(rounds=12)).decode(
        "utf-8"
    )


def verify_password(password: str, password_hash: str) -> bool:
    try:
        return bcrypt.checkpw(
            password.encode("utf-8")[:72], password_hash.encode("utf-8")
        )
    except (ValueError, TypeError):
        return False


async def hash_password_async(password: str) -> str:
    """将 CPU 密集的 bcrypt 哈希卸载到线程池，避免阻塞事件循环。"""
    return await asyncio.to_thread(hash_password, password)


async def verify_password_async(password: str, password_hash: str) -> bool:
    """将 CPU 密集的 bcrypt 校验卸载到线程池，避免阻塞事件循环。"""
    return await asyncio.to_thread(verify_password, password, password_hash)


def create_access_token(
    user_id: int,
    username: str,
    token_version: int,
    expires_minutes: int | None = None,
) -> tuple[str, int]:
    """返回 (token, 过期秒数)。"""
    minutes = expires_minutes or settings.jwt_expire_minutes
    expire = datetime.now(UTC) + timedelta(minutes=minutes)
    payload = {
        "sub": str(user_id),
        "username": username,
        "ver": token_version,
        "jti": uuid.uuid4().hex,
        "iat": datetime.now(UTC),
        "exp": expire,
    }
    token = jwt.encode(payload, settings.secret_key, algorithm=settings.jwt_algorithm)
    return token, minutes * 60


DOWNLOAD_TICKET_SCOPE = "download"
DOWNLOAD_TICKET_SECONDS = 60


def create_download_ticket(
    user_id: int,
    username: str,
    token_version: int,
    *,
    project_id: int,
    expires_seconds: int = DOWNLOAD_TICKET_SECONDS,
) -> tuple[str, int]:
    """创建只能用于导出接口的短时下载凭证。

    浏览器原生下载无法携带 Authorization 头，前端把该凭证拼到下载 URL；
    凭证只允许访问 ``/export`` 路径，60 秒后失效，并**锁定签发时的项目**，
    下载端无需再传 ``X-Project-Id`` 也不会串租户。
    """
    expire = datetime.now(UTC) + timedelta(seconds=expires_seconds)
    payload = {
        "sub": str(user_id),
        "username": username,
        "ver": token_version,
        "scope": DOWNLOAD_TICKET_SCOPE,
        "project_id": int(project_id),
        "jti": uuid.uuid4().hex,
        "iat": datetime.now(UTC),
        "exp": expire,
    }
    token = jwt.encode(payload, settings.secret_key, algorithm=settings.jwt_algorithm)
    return token, expires_seconds


def create_legacy_access_token(
    username: str, expires_minutes: int | None = None
) -> tuple[str, int]:
    """引导管理员 / 无表兼容模式使用的旧格式 Token。"""
    minutes = expires_minutes or settings.jwt_expire_minutes
    expire = datetime.now(UTC) + timedelta(minutes=minutes)
    payload = {
        "sub": username,
        "username": username,
        "jti": uuid.uuid4().hex,
        "iat": datetime.now(UTC),
        "exp": expire,
    }
    token = jwt.encode(payload, settings.secret_key, algorithm=settings.jwt_algorithm)
    return token, minutes * 60


def decode_access_token(token: str) -> dict:
    try:
        return jwt.decode(token, settings.secret_key, algorithms=[settings.jwt_algorithm])
    except jwt.ExpiredSignatureError as exc:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "登录已过期，请重新登录") from exc
    except jwt.PyJWTError as exc:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "无效的访问令牌") from exc


def _unauthorized(message: str) -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail=message,
        headers={"WWW-Authenticate": "Bearer"},
    )


def _synthetic_admin(username: str) -> CurrentUser:
    return CurrentUser(
        id=0,
        username=username,
        display_name="管理员",
        roles=frozenset({SYSTEM_ADMIN_CODE}),
        permissions=ALL_PERMISSION_CODES,
        is_admin=True,
    )


async def load_user_auth(
    db: AsyncSession, user_id: int
) -> tuple[frozenset[str], frozenset[str]]:
    role_rows = await db.execute(
        select(SysRole.code)
        .join(sys_user_role, sys_user_role.c.role_id == SysRole.id)
        .where(
            sys_user_role.c.user_id == user_id,
            SysRole.status == "ACTIVE",
            # 项目级角色只能绑定 ProjectMember，绝不参与平台全局身份计算。
            SysRole.scope == "PLATFORM",
        )
    )
    roles = frozenset(role_rows.scalars().all())

    perm_rows = await db.execute(
        select(SysPermission.code)
        .join(sys_role_permission, sys_role_permission.c.permission_id == SysPermission.id)
        .join(SysRole, SysRole.id == sys_role_permission.c.role_id)
        .join(sys_user_role, sys_user_role.c.role_id == SysRole.id)
        .where(
            sys_user_role.c.user_id == user_id,
            SysRole.status == "ACTIVE",
            SysRole.scope == "PLATFORM",
        )
    )
    permissions = frozenset(perm_rows.scalars().all())
    if SYSTEM_ADMIN_CODE in roles:
        permissions = permissions | ALL_PERMISSION_CODES
    return roles, permissions


async def _load_user_from_db(db: AsyncSession, user_id: int, token_version: int | None) -> CurrentUser:
    user = await db.get(SysUser, user_id)
    if user is None:
        raise _unauthorized("账号不存在或已被移除")
    if user.status != UserStatus.ACTIVE.value:
        raise _unauthorized("账号不可用，请联系系统管理员")
    if token_version is None or user.token_version != token_version:
        raise _unauthorized("登录状态已失效，请重新登录")

    roles, permissions = await load_user_auth(db, user.id)
    return CurrentUser(
        id=user.id,
        username=user.username,
        display_name=user.display_name,
        roles=roles,
        permissions=permissions,
        is_admin=SYSTEM_ADMIN_CODE in roles,
    )


_EXPORT_TICKET_PATH_RE = re.compile(
    r"^/api/v1/(?:tasks/\d+/export(?:/rounds)?|cases/export|cases/\d+/export/executions)$"
)


async def _load_pat_user(db: AsyncSession, raw_token: str) -> CurrentUser:
    token_hash = hash_api_token(raw_token)
    row = (
        await db.execute(select(SysApiToken).where(SysApiToken.token_hash == token_hash))
    ).scalar_one_or_none()
    if row is None or row.revoked_at is not None:
        raise _unauthorized("无效或已吊销的项目令牌")
    if row.expires_at is not None and row.expires_at <= db_now():
        raise _unauthorized("项目令牌已过期")
    user = await db.get(SysUser, row.user_id)
    if user is None or user.status != UserStatus.ACTIVE.value:
        raise _unauthorized("令牌所属账号不可用")

    # 实时核验项目/业务域活跃态与成员关系：人走或域停用立即失效。
    project = await db.get(Project, row.project_id)
    if project is None or not project.is_active:
        raise _unauthorized("令牌所属项目不存在或已停用")
    domain = await db.get(AgentDomain, project.domain_id)
    if domain is None or not domain.is_active:
        raise _unauthorized("令牌所属业务域不存在或已停用")
    member_role = (
        await db.execute(
            select(SysRole.id)
            .join(ProjectMember, ProjectMember.role_id == SysRole.id)
            .where(
                ProjectMember.project_id == row.project_id,
                ProjectMember.user_id == row.user_id,
                SysRole.status == "ACTIVE",
                SysRole.scope == "PROJECT",
            )
        )
    ).scalar_one_or_none()
    if member_role is None:
        raise _unauthorized("令牌所属成员已移出项目，令牌已失效")

    roles, permissions = await load_user_auth(db, user.id)
    # P3-09：last_used_at 节流更新——距上次落库超过 5 分钟才写，避免高频 MCP 请求放大写事务
    if pat_last_used_due(row.last_used_at):
        async with SessionLocal() as audit_db:
            await audit_db.execute(
                update(SysApiToken)
                .where(SysApiToken.id == row.id)
                .values(last_used_at=db_now())
            )
            await audit_db.commit()
    scopes = frozenset(str(s) for s in (row.scopes or ()))
    return CurrentUser(
        id=user.id,
        username=user.username,
        display_name=user.display_name,
        roles=roles,
        permissions=permissions,
        # 彻底剥离管理员身份：PAT 永远不能触碰任何平台管理接口或 L1/L2 写权。
        is_admin=False,
        project_id=row.project_id,
        token_scopes=scopes,
        is_pat=True,
    )


async def _bind_request_project(
    request: Request, user: CurrentUser, db: AsyncSession
) -> CurrentUser:
    from billing_qa.core.project_scope import resolve_project_for_user

    project_id_header = request.headers.get("X-Project-Id")
    project_code_header = request.headers.get("X-Project-Code")
    if not (
        project_id_header
        or project_code_header
        or user.is_pat
        or settings.default_project_code
    ):
        return user
    resolution = await resolve_project_for_user(
        db,
        user,
        project_id_header=project_id_header,
        project_code_header=project_code_header,
    )
    return replace(
        user,
        project_id=resolution.project.id,
        project_stage=resolution.project.stage,
        permissions=resolution.permissions,
    )


async def _bind_ticket_project(
    request: Request,
    payload: dict,
    user: CurrentUser,
    db: AsyncSession,
) -> CurrentUser:
    """下载票据项目锁定：票据自带 project_id，Header 只能一致不能覆盖。"""
    from billing_qa.core.project_scope import resolve_project_for_user

    ticket_project_id = payload.get("project_id")
    if ticket_project_id is None:
        # 兼容上线前已签发且尚未过期的旧票据；新票据必须携带 project_id。
        return await _bind_request_project(request, user, db)

    project_id_header = (request.headers.get("X-Project-Id") or "").strip()
    project_code_header = (request.headers.get("X-Project-Code") or "").strip()
    ticket_project_id = int(ticket_project_id)
    if project_id_header and project_id_header != str(ticket_project_id):
        raise HTTPException(
            status.HTTP_403_FORBIDDEN, "下载凭证已锁定其他项目，禁止跨项目下载"
        )
    if project_code_header:
        code_project_id = await db.scalar(
            select(Project.id).where(Project.code == project_code_header)
        )
        if code_project_id != ticket_project_id:
            raise HTTPException(
                status.HTTP_403_FORBIDDEN, "下载凭证已锁定其他项目，禁止跨项目下载"
            )
    resolution = await resolve_project_for_user(
        db,
        user,
        project_id_header=str(ticket_project_id),
        allow_default=False,
    )
    return replace(
        user,
        project_id=resolution.project.id,
        project_stage=resolution.project.stage,
        permissions=resolution.permissions,
    )


async def get_current_user(
    request: Request,
    credentials: HTTPAuthorizationCredentials | None = Depends(_bearer),
    ticket: str | None = Query(default=None),
    db: AsyncSession = Depends(get_db),
) -> CurrentUser:
    if credentials is not None and credentials.credentials:
        raw = credentials.credentials
        if raw.startswith(PAT_PREFIX):
            return await _bind_request_project(request, await _load_pat_user(db, raw), db)
        payload = decode_access_token(raw)
        # 下载票据仅允许作为 GET 导出接口的 query ticket，严禁当作普通 Bearer 令牌使用
        if payload.get("scope") == DOWNLOAD_TICKET_SCOPE:
            raise _unauthorized("下载凭证不能作为普通访问令牌使用")
        return await _bind_request_project(
            request, await resolve_token_user(payload, db=db), db
        )

    if ticket:
        # 浏览器原生下载无法设置 Authorization 头：仅允许 GET 访问白名单导出接口。
        if request.method != "GET" or not _EXPORT_TICKET_PATH_RE.match(request.url.path):
            raise _unauthorized("下载凭证仅用于 GET 导出接口")
        payload = decode_access_token(ticket)
        if payload.get("scope") != DOWNLOAD_TICKET_SCOPE:
            raise _unauthorized("无效的下载凭证")
        user = await resolve_token_user(payload, db=db, allow_download_scope=True)
        return await _bind_ticket_project(request, payload, user, db)

    raise _unauthorized("未登录或缺少访问令牌")


async def resolve_token_user(
    payload: dict,
    *,
    db: AsyncSession | None = None,
    allow_download_scope: bool = False,
) -> CurrentUser:
    """按解码后的 Token 载荷解析当前用户。

    与 :func:`get_current_user` 同一套校验（账号状态、``token_version``、
    旧 Token 兼容规则、scope 边界），供 WebSocket 等非 HTTP 依赖场景复用——避免 WS
    只解码 JWT 而不校验账号已被禁用 / 角色已回收 / 下载票据越权。
    """
    if not allow_download_scope and payload.get("scope") == DOWNLOAD_TICKET_SCOPE:
        raise _unauthorized("下载凭证不能用于当前访问通道")
    if db is not None:
        return await _resolve_token_user(db, payload)
    from billing_qa.db.session import SessionLocal

    async with SessionLocal() as session:
        return await _resolve_token_user(session, payload)


def _is_missing_user_table_error(exc: SQLAlchemyError) -> bool:
    """仅当 sys_user 表尚未建表（空库迁移前）时允许引导兼容；其余 DB 异常一律 fail-closed。"""
    text = str(exc).lower()
    return "sys_user" in text and (
        "does not exist" in text or "no such table" in text or "undefinedtable" in text
    )


async def _resolve_token_user(db: AsyncSession, payload: dict) -> CurrentUser:
    # 周期复验（如 WebSocket 心跳）复用已解码 payload，此处必须复核 exp 防止过期长连接永不回收
    exp = payload.get("exp")
    if exp is not None:
        try:
            exp_ts = float(exp)
        except (TypeError, ValueError) as exc:
            raise _unauthorized("访问令牌过期时间无效") from exc
        if exp_ts <= datetime.now(UTC).timestamp():
            raise _unauthorized("访问令牌已过期，请重新登录")

    jti = payload.get("jti")
    if isinstance(jti, str) and jti:
        try:
            revoked = await control_store.is_jti_revoked(jti)
        except ControlStoreError as exc:
            # P2-09：生产环境 Redis 不可用时 fail-closed（503），不得放行已吊销 Token
            raise AppError(
                "认证服务暂不可用，请稍后重试", code="AUTH_STORE_UNAVAILABLE", status_code=503
            ) from exc
        if revoked:
            raise _unauthorized("登录状态已失效，请重新登录")

    subject = str(payload.get("sub") or "")
    if not subject:
        raise _unauthorized("访问令牌缺少主体信息")

    # 新 Token：sub 为 ASCII 数字 user_id（避免 Unicode 数字导致 int() 异常）
    if subject.isascii() and subject.isdigit():
        version = payload.get("ver")
        try:
            ver_int = int(version) if version is not None else None
        except (TypeError, ValueError) as exc:
            raise _unauthorized("访问令牌版本信息无效") from exc
        return await _load_user_from_db(db, int(subject), ver_int)

    # 旧 Token / 引导管理员兼容（仅限 sys_user 尚未初始化时生效，严禁在 DB 故障时 fail-open）
    username = str(payload.get("username") or subject)
    try:
        row = (
            await db.execute(
                select(SysUser).where(SysUser.username_lower == username.lower())
            )
        ).scalar_one_or_none()
        user_total = (
            await db.execute(select(func.count()).select_from(SysUser))
        ).scalar_one()
    except SQLAlchemyError as exc:
        if _is_missing_user_table_error(exc) and username == settings.admin_username:
            return _synthetic_admin(username)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="认证服务暂时不可用，请稍后重试",
        ) from exc

    if row is not None or int(user_total) > 0:
        # 数据库已启用用户表与新 Token；旧格式 Token 不允许继续访问，强制重新登录。
        raise _unauthorized("登录状态已失效，请重新登录")

    if username == settings.admin_username:
        return _synthetic_admin(username)

    raise _unauthorized("无效的访问令牌")


async def get_current_operator(
    user: CurrentUser = Depends(get_current_user),
) -> str:
    """兼容壳：现有业务接口继续拿用户名。"""
    return user.username
