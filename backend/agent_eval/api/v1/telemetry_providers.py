"""TelemetryProvider L2 治理、CRUD 与探活接口（ARCH-006 §4.1）。"""

from __future__ import annotations

import time
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from agent_eval.api.v1.asset_collaboration_routes import (
    decorate_collaboration,
    register_collaboration_routes,
)
from agent_eval.core.asset_scope import (
    can_reveal_asset_secret_async,
    clear_deprecated_if_reactivated,
    resolve_scope_target,
    scope_unique_conditions,
    scope_write_context,
)
from agent_eval.core.audit import write_audit
from agent_eval.core.authz import get_current_project, require_module_access, require_permission
from agent_eval.core.context import CurrentUser, current_project_var
from agent_eval.core.crypto import encrypt_value
from agent_eval.core.exceptions import ConflictError, ForbiddenError, NotFoundError, ValidationError
from agent_eval.core.net_guard import assert_url_allowed
from agent_eval.core.permissions import PermissionCode
from agent_eval.core.search import keyword_condition
from agent_eval.core.secret_masker import (
    is_sensitive_credential_key,
    mask_nested,
    merge_placeholders,
)
from agent_eval.core.security import get_current_user
from agent_eval.db.session import get_db, temporary_bypass_rls
from agent_eval.models.environment import Environment
from agent_eval.models.telemetry_provider import TelemetryProvider
from agent_eval.schemas.common import MessageResponse, Page
from agent_eval.schemas.telemetry import (
    TelemetryProbeRequest,
    TelemetryProbeResult,
    TelemetryProviderCreate,
    TelemetryProviderOut,
    TelemetryProviderTypeOut,
    TelemetryProviderUpdate,
)
from agent_eval.services.asset_collaboration import (
    TELEMETRY_SPEC,
    ensure_deletable_or_deprecate,
)
from agent_eval.services.telemetry.client import decode_auth_config, managed_client
from agent_eval.services.telemetry.registry import (
    create_telemetry_provider,
    get_provider_class,
    list_provider_schemas,
)
from agent_eval.services.telemetry.slot import build_holder, provider_slot

router = APIRouter(
    prefix="/telemetry-providers",
    tags=["外部运行底座"],
    dependencies=[
        Depends(get_current_project),
        Depends(
            require_module_access(
                "environment:read", ("environment:write",)
            )
        ),
    ],
)

_PEM_FIELDS = {"client_cert", "client_key", "ca_cert", "client_cert_pem", "client_key_pem", "ca_cert_pem"}


def _encrypt_auth_config(node: Any, *, existing: Any = None) -> Any:
    """把鉴权配置中的敏感字面量转为 ``*_encrypted`` Fernet 密文。

    更新场景下若前端回传脱敏占位符 ``"***"``，保留库中原加密值，
    避免修改其他非敏感字段（如 headers）时误删或破坏已保存密钥。
    """
    if isinstance(node, dict):
        prev = existing if isinstance(existing, dict) else {}
        encrypted: dict[str, Any] = {}
        for key, value in node.items():
            key_str = str(key)
            if key_str.endswith("_encrypted"):
                if value == "***":
                    if prev.get(key_str):
                        encrypted[key_str] = prev[key_str]
                elif isinstance(value, str) and value.strip():
                    # P2-08：允许只看到 *_encrypted 占位键的无 secret_read 运维人员直接传入新明文轮换密钥
                    encrypted[key_str] = encrypt_value(value)
                continue
            if isinstance(value, str) and (
                is_sensitive_credential_key(key_str) or key_str in _PEM_FIELDS
            ):
                if value == "***":
                    enc_key = f"{key_str}_encrypted"
                    if prev.get(enc_key):
                        encrypted[enc_key] = prev[enc_key]
                elif value.strip():
                    encrypted[f"{key_str}_encrypted"] = encrypt_value(value)
            elif isinstance(value, (dict, list)):
                encrypted[key_str] = _encrypt_auth_config(value, existing=prev.get(key_str))
            else:
                encrypted[key_str] = value
        return encrypted
    if isinstance(node, list):
        # P2-8：列表元素按位置递归透传 existing，保留嵌套脱敏占位符对应的原密文。
        prev_list = existing if isinstance(existing, list) else []
        return [
            _encrypt_auth_config(
                item, existing=prev_list[idx] if idx < len(prev_list) else None
            )
            for idx, item in enumerate(node)
        ]
    return node


def _mask_auth_config(node: Any) -> Any:
    """回显脱敏：任何 ``*_encrypted`` 与敏感键名均只返回 ``***``。"""
    if isinstance(node, dict):
        masked: dict[str, Any] = {}
        for key, value in node.items():
            if str(key).endswith("_encrypted") or is_sensitive_credential_key(key):
                masked[str(key)] = "***"
            elif isinstance(value, (dict, list)):
                masked[str(key)] = _mask_auth_config(value)
            else:
                masked[str(key)] = value
        return masked
    if isinstance(node, list):
        return [_mask_auth_config(item) for item in node]
    return node


def _provider_to_out(provider: TelemetryProvider, *, reveal: bool = False) -> TelemetryProviderOut:
    auth = provider.auth_config
    auth = decode_auth_config(auth) if reveal else _mask_auth_config(auth)
    return TelemetryProviderOut(
        id=provider.id,
        project_id=provider.project_id,
        domain_id=provider.domain_id,
        scope_type=provider.scope_type,
        code=provider.code,
        name=provider.name,
        provider_type=provider.provider_type,
        base_url=provider.base_url,
        auth_config=auth,
        sync_timeout_seconds=provider.sync_timeout_seconds,
        max_concurrency=int(getattr(provider, "max_concurrency", 20) or 20),
        async_retry_delays=provider.async_retry_delays,
        collector_config=(
            provider.collector_config
            if reveal
            else mask_nested(provider.collector_config)
        ),
        is_active=provider.is_active,
        version=provider.version,
        forked_from_id=provider.forked_from_id,
        forked_from_version=provider.forked_from_version,
        deprecated_at=provider.deprecated_at,
        created_at=provider.created_at,
        updated_at=provider.updated_at,
    )


def _assert_provider_type(provider_type: str) -> None:
    if get_provider_class(provider_type) is None:
        raise ValidationError(f"未注册的 TelemetryProvider 类型: {provider_type}")


async def _get_provider(db: AsyncSession, provider_id: int) -> TelemetryProvider:
    provider = await db.get(TelemetryProvider, provider_id)
    if provider is None:
        raise NotFoundError("外部运行底座不存在")
    return provider


def _audit_provider(
    db: AsyncSession,
    user: CurrentUser,
    action: str,
    provider: TelemetryProvider,
    target: Any,
) -> None:
    if target.scope != "DOMAIN":
        return
    info = current_project_var.get()
    write_audit(
        db,
        project_id=info.id if info is not None else None,
        domain_id=target.domain_id,
        user=user,
        action=action,
        resource="telemetry_provider",
        resource_id=provider.id or provider.code,
        detail={"code": provider.code, "scope": target.scope},
    )


@router.get("/provider-types", response_model=list[TelemetryProviderTypeOut], summary="已注册底座插件类型")
async def provider_types() -> list[TelemetryProviderTypeOut]:
    return [TelemetryProviderTypeOut(**item) for item in list_provider_schemas()]


@router.get("", response_model=Page[TelemetryProviderOut], summary="外部运行底座列表")
async def list_providers(
    keyword: str | None = None,
    is_active: bool | None = None,
    provider_type: str | None = None,
    include_deprecated: bool = Query(default=False, description="是否包含已下线停用的底座"),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=200),
    db: AsyncSession = Depends(get_db),
    user: CurrentUser = Depends(get_current_user),
) -> Page[TelemetryProviderOut]:
    conditions = [] if include_deprecated else [TelemetryProvider.deprecated_at.is_(None)]
    if is_active is not None:
        conditions.append(TelemetryProvider.is_active.is_(is_active))
    if provider_type:
        conditions.append(TelemetryProvider.provider_type == provider_type)
    keyword_filter = keyword_condition(
        (TelemetryProvider.name, TelemetryProvider.code), keyword
    )
    if keyword_filter is not None:
        conditions.append(keyword_filter)
    total = (
        await db.execute(
            select(func.count()).select_from(TelemetryProvider).where(*conditions)
        )
    ).scalar_one()
    rows = (
        await db.execute(
            select(TelemetryProvider)
            .where(*conditions)
            .order_by(TelemetryProvider.id.desc())
            .offset((page - 1) * page_size)
            .limit(page_size)
        )
    ).scalars().all()
    payloads: list[dict[str, Any]] = []
    for row in rows:
        reveal = await can_reveal_asset_secret_async(
            db, user, row, PermissionCode.ENVIRONMENT_SECRET_READ.value
        )
        payloads.append(_provider_to_out(row, reveal=reveal).model_dump())
    items = await decorate_collaboration(db, TELEMETRY_SPEC, list(rows), payloads)
    return Page[TelemetryProviderOut](
        items=[TelemetryProviderOut.model_validate(item) for item in items],
        total=int(total),
        page=page,
        page_size=page_size,
    )


@router.post(
    "",
    response_model=TelemetryProviderOut,
    status_code=201,
    summary="新建外部运行底座",
    dependencies=[Depends(require_permission("environment:write"))],
)
async def create_provider(
    payload: TelemetryProviderCreate,
    db: AsyncSession = Depends(get_db),
    user: CurrentUser = Depends(get_current_user),
) -> TelemetryProviderOut:
    _assert_provider_type(payload.provider_type)
    target = await resolve_scope_target(db, payload.scope, user)
    exists = (
        await db.execute(
            select(TelemetryProvider.id).where(
                *scope_unique_conditions(
                    value_column=TelemetryProvider.code,
                    value=payload.code,
                    target=target,
                    project_column=TelemetryProvider.project_id,
                    domain_column=TelemetryProvider.domain_id,
                )
            )
        )
    ).scalar_one_or_none()
    if exists:
        raise ConflictError(f"底座编码 {payload.code} 在当前作用域已存在")
    await assert_url_allowed(payload.base_url, field="telemetry_provider.base_url")
    data = payload.model_dump(exclude={"scope", "auth_config"})
    async with scope_write_context(db, target):
        provider = TelemetryProvider(**data)
        target.apply(provider)
        provider.auth_config = _encrypt_auth_config(payload.auth_config)
        db.add(provider)
        await db.flush()
        _audit_provider(db, user, "asset:domain_created", provider, target)
        await db.commit()
    # P0-1（ARCH-006 审查）：创建响应一律脱敏。调用方刚提交过明文，无需回显；
    # 绝不能让仅持 environment:write 的成员或任意 PAT 借创建响应读取底座凭据。
    return _provider_to_out(provider, reveal=False)


@router.get("/{provider_id}", response_model=TelemetryProviderOut, summary="外部运行底座详情")
async def get_provider(
    provider_id: int,
    db: AsyncSession = Depends(get_db),
    user: CurrentUser = Depends(get_current_user),
) -> TelemetryProviderOut:
    provider = await _get_provider(db, provider_id)
    reveal = await can_reveal_asset_secret_async(
        db, user, provider, PermissionCode.ENVIRONMENT_SECRET_READ.value
    )
    return _provider_to_out(provider, reveal=reveal)


@router.put(
    "/{provider_id}",
    response_model=TelemetryProviderOut,
    summary="更新外部运行底座",
    dependencies=[Depends(require_permission("environment:write"))],
)
async def update_provider(
    provider_id: int,
    payload: TelemetryProviderUpdate,
    db: AsyncSession = Depends(get_db),
    user: CurrentUser = Depends(get_current_user),
) -> TelemetryProviderOut:
    provider = await _get_provider(db, provider_id)
    target = await resolve_scope_target(
        db, None, user, existing_scope=provider.scope_type
    )
    data = payload.model_dump(exclude_unset=True)
    if data.get("provider_type"):
        _assert_provider_type(str(data["provider_type"]))
    if data.get("base_url"):
        await assert_url_allowed(str(data["base_url"]), field="telemetry_provider.base_url")
    if "auth_config" in data:
        auth_config = data.pop("auth_config")
        if auth_config is None or auth_config == {}:
            provider.auth_config = None
        else:
            meaningful = any(
                value not in (None, "", "***", {}, [])
                for value in _flatten_auth_values(auth_config)
            )
            if meaningful:
                provider.auth_config = _encrypt_auth_config(
                    auth_config, existing=provider.auth_config
                )
    if "collector_config" in data:
        # P2-17：无 secret_read 用户 GET 到的 collector_config 已被 mask_nested 为
        # ``***``；PUT 原样回传时必须保留库中原敏感值，绝不能被占位符覆盖。
        collector_config = data.pop("collector_config")
        if collector_config is None:
            provider.collector_config = None
        elif isinstance(collector_config, dict):
            provider.collector_config = merge_placeholders(
                collector_config, provider.collector_config
            )
        else:
            provider.collector_config = collector_config
    async with scope_write_context(db, target):
        for key, value in data.items():
            setattr(provider, key, value)
        clear_deprecated_if_reactivated(provider, is_active=data.get("is_active"))
        _audit_provider(db, user, "asset:domain_updated", provider, target)
        await db.commit()
    # P0-1：更新响应与详情/列表同一门禁——仅 environment:secret_read（且非 PAT、
    # 作用域允许）才解密回显，否则敏感字段一律 "***"。
    reveal = await can_reveal_asset_secret_async(
        db, user, provider, PermissionCode.ENVIRONMENT_SECRET_READ.value
    )
    return _provider_to_out(provider, reveal=reveal)


def _flatten_auth_values(node: Any) -> list[Any]:
    if isinstance(node, dict):
        return [item for value in node.values() for item in _flatten_auth_values(value)]
    if isinstance(node, list):
        return [item for value in node for item in _flatten_auth_values(value)]
    return [node]


@router.delete(
    "/{provider_id}",
    response_model=MessageResponse,
    summary="删除外部运行底座",
    dependencies=[Depends(require_permission("environment:write"))],
)
async def delete_provider(
    provider_id: int,
    db: AsyncSession = Depends(get_db),
    user: CurrentUser = Depends(get_current_user),
) -> MessageResponse:
    provider = await _get_provider(db, provider_id)
    target = await resolve_scope_target(
        db, None, user, existing_scope=provider.scope_type
    )
    async with temporary_bypass_rls(db):
        reference_count = (
            await db.execute(
                select(func.count())
                .select_from(Environment)
                .where(Environment.telemetry_provider_id == provider_id)
            )
        ).scalar_one()
    if reference_count:
        raise ConflictError(
            f"底座 {provider.code} 已被 {int(reference_count)} 个环境绑定，请先解绑或改为停用"
        )
    # P2-24：共享底座仍需通过资产引用影响校验，有活跃用例引用时只允许软废弃。
    await ensure_deletable_or_deprecate(db, TELEMETRY_SPEC, provider, stage="delete")
    async with scope_write_context(db, target):
        await db.delete(provider)
        await db.commit()
    return MessageResponse(message=f"底座 {provider.code} 已删除")


@router.post(
    "/{provider_id}/probe",
    response_model=TelemetryProbeResult,
    summary="探活已保存底座",
    dependencies=[Depends(require_permission("environment:write"))],
)
async def probe_saved_provider(
    provider_id: int,
    payload: TelemetryProbeRequest | None = None,
    db: AsyncSession = Depends(get_db),
    user: CurrentUser = Depends(get_current_user),
) -> TelemetryProbeResult:
    provider = await _get_provider(db, provider_id)
    reveal = await can_reveal_asset_secret_async(
        db, user, provider, PermissionCode.ENVIRONMENT_SECRET_READ.value
    )
    if not reveal:
        raise ForbiddenError("探活需要环境密钥读取权限")
    holder = build_holder(f"telemetry:probe:{user.id}", provider.id, 0)
    async with provider_slot(
        int(provider.id),
        max(1, int(getattr(provider, "max_concurrency", 20) or 20)),
        holder,
        timeout_seconds=10.0,
        wait_seconds=2.0,
    ) as acquired:
        if not acquired:
            raise HTTPException(
                status_code=429,
                detail="外部底座并发已满，请稍后重试探活",
            )
        return await _run_probe(
            provider_type=provider.provider_type,
            base_url=provider.base_url,
            auth_config=provider.auth_config,
            collector_config=provider.collector_config,
            health_path=(payload.health_path if payload else "/") or "/",
        )


@router.post(
    "/probe",
    response_model=TelemetryProbeResult,
    summary="用临时配置探活底座",
    dependencies=[Depends(require_permission("environment:write"))],
)
async def probe_inline(payload: TelemetryProbeRequest) -> TelemetryProbeResult:
    if not payload.base_url:
        raise ValidationError("探活需要 base_url")
    _assert_provider_type(payload.provider_type or "GENERIC_HTTP")
    auth_config = _encrypt_auth_config(payload.auth_config) if payload.auth_config else None
    return await _run_probe(
        provider_type=payload.provider_type or "GENERIC_HTTP",
        base_url=payload.base_url,
        auth_config=auth_config,
        collector_config=payload.collector_config,
        health_path=payload.health_path or "/",
    )


async def _run_probe(
    *,
    provider_type: str,
    base_url: str,
    auth_config: dict[str, Any] | None,
    collector_config: dict[str, Any] | None,
    health_path: str,
) -> TelemetryProbeResult:
    provider = create_telemetry_provider(provider_type, collector_config or {})
    started = time.perf_counter()
    ok = False
    message = ""
    try:
        async with managed_client(
            base_url=base_url,
            auth_config=auth_config,
            timeout_seconds=10.0,
        ) as client:
            config = dict(collector_config or {})
            config.setdefault("health_path", health_path)
            ok, message = await provider.health_check(client, config)
    except Exception as exc:
        ok = False
        message = f"{type(exc).__name__}: {exc}"
    latency = round((time.perf_counter() - started) * 1000, 2)
    return TelemetryProbeResult(
        ok=ok,
        message=message,
        provider_type=provider_type,
        latency_ms=latency,
    )


register_collaboration_routes(
    router,
    TELEMETRY_SPEC,
    serialize=lambda row: _provider_to_out(row, reveal=False).model_dump(),
    include=frozenset(
        {"impact", "fork", "publish", "sync", "promote", "deprecate"}
    ),
)
