"""认证接口。"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from agent_eval.core.authz import effective_permissions, get_current_project, is_platform_admin
from agent_eval.core.client_ip import resolve_client_ip
from agent_eval.core.config import settings
from agent_eval.core.context import CurrentUser, ProjectInfo, current_project_id_var
from agent_eval.core.control_store import control_store
from agent_eval.core.exceptions import AppError, NotFoundError
from agent_eval.core.logging import get_logger
from agent_eval.core.permissions import DEFAULT_PLATFORM_ROLE_CODE, SYSTEM_ADMIN_CODE
from agent_eval.core.security import (
    create_access_token,
    create_download_ticket,
    create_legacy_access_token,
    decode_access_token,
    get_current_user,
    load_user_auth,
)
from agent_eval.db.session import get_db
from agent_eval.models.task import BatchTask
from agent_eval.models.test_case import TestCase
from agent_eval.models.user import SysUser
from agent_eval.schemas.auth import (
    ChangePasswordRequest,
    LoginRequest,
    RegisterRequest,
    RegisterResponse,
    RegistrationConfigOut,
    TokenCreateRequest,
    TokenResponse,
    UserInfo,
    UserProfile,
)
from agent_eval.schemas.common import MessageResponse
from agent_eval.services.auth.service import add_audit, authenticate, change_password

logger = get_logger(__name__)

router = APIRouter(prefix="/auth", tags=["认证"])


def _request_meta(request: Request) -> tuple[str | None, str | None, str]:
    ip = resolve_client_ip(request)
    return ip, request.headers.get("user-agent"), request.url.path


__all__ = ["resolve_client_ip", "router"]


def _profile(
    user_id: int,
    username: str,
    display_name: str,
    roles: frozenset[str] | list[str] | set[str],
    permissions: frozenset[str] | list[str] | set[str],
    must_change_password: bool,
) -> UserProfile:
    role_list = sorted(roles)
    return UserProfile(
        id=user_id,
        username=username,
        display_name=display_name,
        roles=role_list,
        permissions=sorted(permissions),
        must_change_password=must_change_password,
    )


@router.post("/login", response_model=TokenResponse, summary="登录")
async def login(
    payload: LoginRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
) -> TokenResponse:
    ip, user_agent, path = _request_meta(request)
    # P2-14：IP 维度限频 + IP+username 失败计数，阻断密码喷洒与恶意锁号
    allowed, limited_by = await control_store.login_attempt_allowed(ip, payload.username)
    if not allowed:
        add_audit(
            db,
            actor=None,
            actor_username=payload.username,
            action="auth.login_rate_limited",
            resource="auth",
            detail={"limited_by": limited_by, "ip": ip},
            success=False,
            ip=ip,
            user_agent=user_agent,
            method="POST",
            path=path,
            status_code=429,
        )
        await db.commit()
        raise AppError("登录尝试过于频繁，请稍后再试", code="LOGIN_RATE_LIMITED", status_code=429)
    try:
        result = await authenticate(
            db,
            payload.username,
            payload.password,
            ip=ip,
            user_agent=user_agent,
            path=path,
        )
    except AppError as exc:
        if exc.status_code in {401, 403}:
            await control_store.record_login_failure(ip, payload.username)
        raise
    await control_store.clear_login_failures(ip, payload.username)
    if result.legacy:
        token, expires_in = create_legacy_access_token(result.username)
    else:
        token, expires_in = create_access_token(
            result.id, result.username, result.token_version
        )
    return TokenResponse(
        access_token=token,
        expires_in=expires_in,
        username=result.username,
        user=_profile(
            result.id,
            result.username,
            result.display_name,
            result.roles,
            result.permissions,
            result.must_change_password,
        ),
    )


@router.get("/registration-config", response_model=RegistrationConfigOut, summary="自助注册配置（公开）")
async def registration_config() -> RegistrationConfigOut:
    """ARCH-001 §6.1：仅返回注册模式与密码规则，绝不暴露敏感配置。"""
    from agent_eval.core.security import PASSWORD_MAX_BYTES, PASSWORD_MIN_LENGTH
    from agent_eval.services.auth.service import normalized_registration_mode

    mode = normalized_registration_mode()
    return RegistrationConfigOut(
        mode=mode,
        password_min_length=PASSWORD_MIN_LENGTH,
        password_max_bytes=PASSWORD_MAX_BYTES,
        invite_required=mode == "INVITE_ONLY",
    )


@router.post("/register", response_model=RegisterResponse, summary="自助注册（IP 限流）")
async def register(
    payload: RegisterRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
) -> RegisterResponse:
    """自助注册：强绑 PLATFORM_MEMBER；支持携带邀请码同事务原子入组；审计不落明文密码 / 邀请码。"""
    from agent_eval.services.auth.service import register_user

    ip, user_agent, path = _request_meta(request)
    if not await control_store.consume_rate_limit(
        "register",
        ip,
        limit=settings.register_ip_rate_limit,
        window_seconds=settings.register_ip_window_seconds,
    ):
        add_audit(
            db,
            actor=None,
            actor_username=payload.username,
            action="auth.register_rate_limited",
            resource="auth",
            detail={"ip": ip},
            success=False,
            ip=ip,
            user_agent=user_agent,
            method="POST",
            path=path,
            status_code=429,
        )
        await db.commit()
        raise AppError("注册请求过于频繁，请稍后再试", code="REGISTER_RATE_LIMITED", status_code=429)
    user, roles, pending = await register_user(
        db,
        username=payload.username,
        display_name=payload.display_name,
        email=payload.email,
        phone=payload.phone,
        password=payload.password,
        invite_code=payload.invite_code,
        ip=ip,
        user_agent=user_agent,
        path=path,
    )
    if pending:
        return RegisterResponse(
            status="PENDING",
            username=user.username,
            message="账号已创建，等待管理员审批后方可登录",
        )
    role_codes = frozenset(role.code for role in roles)
    # AUDIT-036：注册响应返回 PLATFORM_MEMBER 的真实权限画像（与 /auth/me 同口径），
    # 不再把 permissions 硬编码为空集——否则前端首会话会按空权限运行。
    _, permissions = await load_user_auth(db, user.id)
    token, expires_in = create_access_token(user.id, user.username, user.token_version)
    return RegisterResponse(
        status="ACTIVE",
        access_token=token,
        expires_in=expires_in,
        username=user.username,
        user=_profile(
            user.id, user.username, user.display_name, role_codes, permissions, False
        ),
        message="注册成功",
    )


@router.get("/tokens", summary="我的 MCP / API 令牌（仅前缀）")
async def list_my_tokens(
    user: CurrentUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> list[dict]:
    """ARCH-001 §9.1：查询本人全部 PROJECT / USER / GLOBAL 令牌（数据库仅存哈希，仅回显前缀）。"""
    from agent_eval.services.auth.tokens import list_tokens_for_user

    return await list_tokens_for_user(db, user)


@router.post("/tokens", status_code=201, summary="签发个人令牌（明文仅返回一次）")
async def create_my_token(
    payload: TokenCreateRequest,
    request: Request,
    user: CurrentUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """签发 ``PROJECT`` / ``USER``（``ae_pat_``）或 ``GLOBAL``（``ae_adm_``，仅 SYSTEM_ADMIN）令牌。"""
    from agent_eval.services.auth.tokens import issue_token, token_out

    ip, _ua, path = _request_meta(request)
    token, raw = await issue_token(
        db,
        user=user,
        name=payload.name,
        scopes=payload.scopes,
        scope_type=payload.scope_type,
        project_id=payload.project_id,
        allowed_project_ids=payload.allowed_project_ids,
        expires_in_days=payload.expires_in_days,
    )
    logger.info("签发 MCP 令牌 user_id=%s scope_type=%s ip=%s path=%s", user.id, token.scope_type, ip, path)
    return {**token_out(token), "token": raw, "note": "令牌明文可随时在令牌列表中再次查看，请妥善保管"}


@router.get("/tokens/{token_id}/secret", summary="再次查看本人令牌明文")
async def reveal_my_token(
    token_id: int,
    user: CurrentUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """仅令牌持有人本人可再次查看完整令牌；每次查看写入审计日志（不含明文）。"""
    from agent_eval.services.auth.tokens import reveal_token

    raw = await reveal_token(db, token_id=token_id, user=user)
    return {"token": raw, "note": "请勿在公共场合展示令牌；怀疑泄露请立即吊销并重新签发"}


@router.get("/tokens/scopes", summary="令牌可签发权限目录")
async def token_scope_catalog_api(
    scope_type: str = "PROJECT",
    project_id: int | None = None,
    user: CurrentUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> list[dict]:
    """签发 MCP / API 令牌时渲染权限勾选框：按类型与项目实时裁剪可授予范围。"""
    from agent_eval.services.auth.tokens import token_scope_catalog

    return await token_scope_catalog(
        db,
        user=user,
        scope_type=scope_type,
        project_id=project_id,
    )


@router.delete("/tokens/{token_id}", summary="吊销本人令牌")
async def revoke_my_token(
    token_id: int,
    user: CurrentUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict:
    from agent_eval.services.auth.tokens import revoke_token

    await revoke_token(db, token_id=token_id, user=user)
    return {"revoked": True}


@router.get("/me", response_model=UserInfo, summary="当前登录用户")
async def me(
    user: CurrentUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> UserInfo:
    # 必须改密标记以数据库为准，而非固定 False，避免初始化/重置密码后
    # 前端一直不弹改密提醒。
    row = await db.get(SysUser, user.id)
    must_change = bool(row.must_change_password) if row is not None else False
    non_default_roles = sorted(r for r in user.roles if r != DEFAULT_PLATFORM_ROLE_CODE)
    if user.is_pat:
        # R1-A04：所有个人令牌（含 PROJECT / USER / ae_adm_）不回显真实平台角色，
        # 仅返回受限令牌标识，前端不得据此判定为系统管理员。
        primary_role = "PAT"
    else:
        primary_role = (
            SYSTEM_ADMIN_CODE
            if is_platform_admin(user)
            else (non_default_roles[0] if non_default_roles else (min(user.roles) if user.roles else ""))
        )
    return UserInfo(
        id=user.id,
        username=user.username,
        display_name=user.display_name,
        roles=sorted(user.roles),
        permissions=sorted(user.permissions),
        must_change_password=must_change,
        # 仅真实超管（非令牌）回显 SYSTEM_ADMIN；受限 ae_adm_ 不得被识别为管理员身份
        role=primary_role,
    )


@router.get("/export-preflight", summary="导出权限与目标存在性预检")
async def export_preflight(
    target: Literal["task_results", "task_rounds", "case_executions"] = Query(...),
    target_id: int = Query(..., gt=0),
    user: CurrentUser = Depends(get_current_user),
    _project: ProjectInfo = Depends(get_current_project),
    db: AsyncSession = Depends(get_db),
) -> dict[str, object]:
    """R4-A08：MCP 工具签发短时下载票据前的权限与目标存在性预检。

    与真实导出接口保持同一权限口径并在当前项目 RLS 上下文内校验目标存在性：
    无导出权限返回 403，目标不存在 / 跨项目返回 404，绝不先签发带票链接。
    """
    permissions = effective_permissions(user)
    if target in {"task_results", "task_rounds"}:
        # R5-A09：与任务路由/导出路由权限完全一致，必须同时具备 task:read 与 task:export。
        if "task:export" not in permissions or "task:read" not in permissions:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="没有执行该操作的权限",
            )
        exists = await db.scalar(
            select(BatchTask.id).where(BatchTask.id == int(target_id))
        )
        if exists is None:
            raise NotFoundError("批量任务不存在")
    else:
        # 与 /cases/{id}/export/executions 真实路由一致：模块读权限 case:read +
        # 任一导出权限（execution:export / case:export）。
        if "case:read" not in permissions or not permissions.intersection(
            {"execution:export", "case:export"}
        ):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="没有执行该操作的权限",
            )
        # A1-07：与真实导出接口完全一致，软删除用例仍允许导出历史执行记录，
        # 不追加 deleted_at IS NULL 存在性过滤（仍受当前项目 RLS 与权限约束）。
        exists = await db.scalar(
            select(TestCase.id).where(TestCase.id == int(target_id))
        )
        if exists is None:
            raise NotFoundError("测试用例不存在")
    return {"ok": True, "target": target, "target_id": int(target_id)}


@router.post("/download-ticket", summary="创建导出下载凭证")
async def download_ticket(
    user: CurrentUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict[str, object]:
    """给浏览器原生下载签发 60 秒短时凭证，避免把访问令牌放进 URL。"""
    # R3-D02：恢复 PAT 签名下载票据，但票据只记录受限 PAT 身份（is_pat/token_id/scopes/
    # 项目锁与白名单），兑换时实时复核吊销/过期并按原 scopes 构造受限身份（零提权）。
    row = await db.get(SysUser, user.id)
    if row is None:
        raise NotFoundError("账号不存在")
    project_id = current_project_id_var.get()
    if project_id is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="签发下载凭证必须指定项目上下文（X-Project-Id）",
        )
    if bool(getattr(user, "is_pat", False)):
        # A1-03：严格以 token_scope_type 为主；仅历史缺少类型的 PAT 按字段回退推断，
        # 避免把请求头绑定后的 USER 令牌误判为 PROJECT 单项目锁定。
        scope_type = str(getattr(user, "token_scope_type", "") or "").strip().upper()
        if scope_type not in {"GLOBAL", "USER", "PROJECT"}:
            if user.is_global_admin_token:
                scope_type = "GLOBAL"
            elif user.allowed_project_ids is not None:
                scope_type = "USER"
            elif user.project_id is not None:
                scope_type = "PROJECT"
            else:
                scope_type = "USER"
        ticket, expires_in = create_download_ticket(
            row.id,
            row.username,
            row.token_version,
            project_id=project_id,
            is_pat=True,
            token_id=user.token_id,
            token_scope_type=scope_type,
            allowed_project_ids=user.allowed_project_ids,
            scopes=user.token_scopes,
        )
    else:
        ticket, expires_in = create_download_ticket(
            row.id, row.username, row.token_version, project_id=project_id
        )
    return {"ticket": ticket, "expires_in": expires_in, "project_id": project_id}


@router.post("/change-password", response_model=TokenResponse, summary="修改密码")
async def update_password(
    payload: ChangePasswordRequest,
    request: Request,
    user: CurrentUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> TokenResponse:
    ip, user_agent, path = _request_meta(request)
    updated = await change_password(
        db,
        user_id=user.id,
        old_password=payload.old_password,
        new_password=payload.new_password,
        actor=user,
        ip=ip,
        user_agent=user_agent,
        path=path,
    )
    roles, permissions = await load_user_auth(db, updated.id)
    token, expires_in = create_access_token(
        updated.id, updated.username, updated.token_version
    )
    return TokenResponse(
        access_token=token,
        expires_in=expires_in,
        username=updated.username,
        user=_profile(
            updated.id,
            updated.username,
            updated.display_name,
            roles,
            permissions,
            updated.must_change_password,
        ),
    )


@router.post("/logout", response_model=MessageResponse, summary="退出登录")
async def logout(
    request: Request,
    user: CurrentUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> MessageResponse:
    ip, user_agent, path = _request_meta(request)
    auth_header = request.headers.get("authorization") or ""
    if auth_header.lower().startswith("bearer "):
        raw_token = auth_header[7:].strip()
        if raw_token:
            token_payload = decode_access_token(raw_token)
            jti = token_payload.get("jti")
            exp = token_payload.get("exp")
            if isinstance(jti, str) and jti:
                now_ts = datetime.now(UTC).timestamp()
                ttl = (float(exp) - now_ts) if isinstance(exp, (int, float)) else 3600.0
                await control_store.revoke_jti(jti, max(60.0, ttl))
    add_audit(
        db,
        actor=user,
        actor_username=user.username,
        action="auth.logout",
        resource="auth",
        ip=ip,
        user_agent=user_agent,
        method="POST",
        path=path,
        status_code=200,
    )
    await db.commit()
    return MessageResponse(message="已退出登录")


@router.post("/ws-ticket", summary="签发 WebSocket 一次性短期票据")
async def ws_ticket(
    request: Request,
    user: CurrentUser = Depends(get_current_user),
) -> dict:
    """P2-11：WS 握手改用 60s 一次性票据，避免 JWT 经 URL Query String 泄露到访问日志。

    票据消费即失效并绑定当前用户；握手时由服务端兑换回 JWT，后续仍按原 20s 周期复验。
    """
    auth_header = request.headers.get("authorization") or ""
    if not auth_header.lower().startswith("bearer "):
        raise AppError("缺少访问令牌", code="UNAUTHORIZED", status_code=401)
    raw_token = auth_header[7:].strip()
    # R1-A39：PAT（ae_pat_ / ae_adm_）无法通过 JWT 解码兑换 WS 票据，明确拒绝并
    # 引导客户端直接使用 Authorization 请求头连接 WebSocket。
    if raw_token.startswith(("ae_pat_", "ae_adm_")) or bool(
        getattr(user, "is_pat", False)
    ):
        raise AppError(
            "个人访问令牌（PAT）不支持签发 WebSocket 临时票据，请直接在 WebSocket 连接请求头使用 Authorization: Bearer <令牌> 鉴权",
            code="PAT_WS_TICKET_UNSUPPORTED",
            status_code=403,
        )
    ttl = 60
    ticket = await control_store.issue_ws_ticket(raw_token, ttl_seconds=ttl)
    return {"ticket": ticket, "expires_in": ttl, "user_id": user.id}
