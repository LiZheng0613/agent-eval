"""模型注册接口。"""

from __future__ import annotations

import copy
import time
from typing import Any
from urllib.parse import urlsplit

from fastapi import APIRouter, Depends, Query
from sqlalchemy import cast, func, select
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncSession

from agent_eval.api.v1.asset_collaboration_routes import (
    decorate_collaboration,
    register_collaboration_routes,
)
from agent_eval.api.v1.serializers import model_to_out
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
from agent_eval.core.crypto import decrypt_value, encrypt_value, mask_value
from agent_eval.core.exceptions import (
    ConflictError,
    ForbiddenError,
    NotFoundError,
    ValidationError,
)
from agent_eval.core.net_guard import assert_url_allowed, assert_url_syntax
from agent_eval.core.permissions import PermissionCode
from agent_eval.core.search import keyword_condition
from agent_eval.core.secret_masker import merge_placeholders
from agent_eval.core.security import get_current_user
from agent_eval.db.session import get_db
from agent_eval.models.enums import ModelConnectionType, ModelRole
from agent_eval.models.model_config import ModelConfig
from agent_eval.models.test_case import TestCase
from agent_eval.schemas.common import MessageResponse, Page
from agent_eval.schemas.model_config import (
    ModelConfigCreate,
    ModelConfigOut,
    ModelConfigUpdate,
    ModelTestResult,
    OpenCodeCatalogAgentOut,
    OpenCodeCatalogModelOut,
    OpenCodeCatalogOut,
    OpenCodeCatalogRequest,
)
from agent_eval.services.asset_collaboration import MODEL_SPEC, ensure_deletable_or_deprecate
from agent_eval.services.llm.client import (
    LLMClient,
    LLMError,
    ModelContext,
    validate_opencode_directory,
)
from agent_eval.services.llm.opencode_catalog import fetch_opencode_catalog
from agent_eval.services.llm.registry import invalidate_model_cache

router = APIRouter(
    prefix="/models",
    tags=["模型注册"],
    dependencies=[
        Depends(get_current_project),
        Depends(
            require_module_access(
                "model:read",
                # 密钥读取（model:secret_read）是读权限，不应放行模块内写方法；
                # 动作级校验由各端点的 require_permission 完成。
                ("model:write", "model:test"),
            )
        )
    ],
)


def _can_read_secret(user: object) -> bool:
    """拥有模型密钥读取权限时才回显明文（项目权限层）。"""
    return isinstance(user, CurrentUser) and (
        PermissionCode.MODEL_SECRET_READ.value in user.permissions
    )


async def _reveal_model_secret(db: AsyncSession, user: CurrentUser, model: ModelConfig) -> bool:
    """作用域感知的模型密钥解密门禁（ARCH-001 §5.2 第 1 处漏洞根治）。

    ``PLATFORM`` 模型密钥仅 ``SYSTEM_ADMIN`` 可解密；``DOMAIN`` 模型密钥仅 ``SYSTEM_ADMIN``
    与具备本域 ``domain:asset_write`` 且持 ``model:secret_read`` 者可解密；``STAGE`` 按项目权限控制。
    """
    if not _can_read_secret(user):
        return False
    return await can_reveal_asset_secret_async(db, user, model, PermissionCode.MODEL_SECRET_READ.value)


def _url_origin(url: str | None) -> tuple[str, str, int | None]:
    parsed = urlsplit((url or "").strip())
    scheme = parsed.scheme.lower()
    host = (parsed.hostname or "").lower()
    port = parsed.port or (443 if scheme == "https" else 80 if scheme == "http" else None)
    return scheme, host, port


async def _get_model(db: AsyncSession, model_id: int) -> ModelConfig:
    model = await db.get(ModelConfig, model_id)
    if model is None:
        raise NotFoundError("模型不存在")
    return model


def _audit_domain_model(
    db: AsyncSession,
    target: Any,
    user: CurrentUser,
    action: str,
    model: ModelConfig,
) -> None:
    """仅对 DOMAIN 级模型配置写域级审计，阶段私有/平台资产不重复记录。"""
    if target.scope != "DOMAIN":
        return
    info = current_project_var.get()
    write_audit(
        db,
        project_id=info.id if info is not None else None,
        domain_id=target.domain_id,
        user=user,
        action=action,
        resource="model_config",
        resource_id=model.id or model.code,
        detail={"code": model.code, "scope": target.scope},
    )


# 只允许一个启用项的角色：用例编写与动态模拟器由系统配置统一决定，
# 裁判支持多模型 AVG / VETO，不在此列。
_SINGLE_ACTIVE_ROLES = {ModelRole.CASE_AUTHOR.value, ModelRole.SIMULATOR.value}


async def _ensure_single_active(
    db: AsyncSession,
    *,
    role: str,
    is_active: bool,
    exclude_id: int | None = None,
    project_id: int | None = None,
    domain_id: int | None = None,
) -> None:
    """同一作用域内同一角色只允许一个启用项，避免「配了多个、实际用哪个不确定」。"""
    if not is_active or role not in _SINGLE_ACTIVE_ROLES:
        return
    query = select(ModelConfig).where(
        ModelConfig.role == role, ModelConfig.is_active.is_(True)
    )
    if project_id is not None:
        query = query.where(ModelConfig.project_id == project_id)
    elif domain_id is not None:
        query = query.where(
            ModelConfig.project_id.is_(None), ModelConfig.domain_id == domain_id
        )
    else:
        query = query.where(
            ModelConfig.project_id.is_(None), ModelConfig.domain_id.is_(None)
        )
    if exclude_id is not None:
        query = query.where(ModelConfig.id != exclude_id)
    existing = (
        await db.execute(query.order_by(ModelConfig.id.asc()).limit(1))
    ).scalar_one_or_none()
    if existing is None:
        return
    label = "用例编写模型" if role == ModelRole.CASE_AUTHOR.value else "模拟器模型"
    raise ConflictError(
        f"{label}只允许一个启用项：{existing.name}（id={existing.id}）已启用，"
        "请先停用它再启用新模型"
    )


def _compose_serve_base(serve_url: str, serve_port: int | None) -> str:
    """把 serve 地址与端口拼成根地址；地址里已带端口时不重复拼接。"""
    base = serve_url.rstrip("/")
    if not serve_port:
        return base
    netloc = urlsplit(base).netloc
    if ":" in netloc.rsplit("]", 1)[-1]:
        return base
    return f"{base}:{serve_port}"


def _apply_connection_defaults(model: ModelConfig) -> None:
    """OpenCode 模式下同步 base_url / model_name，并校验必填项。"""
    if model.connection_type == ModelConnectionType.OPENCODE_SERVE.value:
        if not model.serve_url:
            raise ValidationError("OpenCode Serve 接入需填写 serve_url")
        model.base_url = _compose_serve_base(model.serve_url, model.serve_port)
        if not model.model_name:
            model.model_name = model.opencode_model or model.opencode_agent or "opencode-default"
        if not model.provider or model.provider == "openai-compatible":
            model.provider = "opencode-serve"
    else:
        if not model.base_url:
            raise ValidationError("OpenAI 兼容接入需填写 base_url")
        if not model.model_name:
            raise ValidationError("OpenAI 兼容接入需填写 model_name")


def _assert_model_targets_allowed(model: ModelConfig) -> None:
    """P0-04：模型服务地址保存前的同步快速校验（完整 DNS 校验在真正发起请求前）。"""
    if model.serve_url:
        assert_url_syntax(
            _compose_serve_base(model.serve_url, model.serve_port or 4096), field="serve_url"
        )
    if model.base_url:
        assert_url_syntax(model.base_url, field="base_url")


@router.get("", response_model=Page[ModelConfigOut], summary="模型列表")
async def list_models(
    role: ModelRole | None = None,
    connection_type: ModelConnectionType | None = None,
    is_active: bool | None = None,
    keyword: str | None = None,
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=200),
    db: AsyncSession = Depends(get_db),
    user: CurrentUser = Depends(get_current_user),
) -> Page[ModelConfigOut]:
    conditions = []
    if role:
        conditions.append(ModelConfig.role == role)
    if connection_type:
        conditions.append(ModelConfig.connection_type == connection_type)
    if is_active is not None:
        conditions.append(ModelConfig.is_active.is_(is_active))
    keyword_filter = keyword_condition((ModelConfig.name, ModelConfig.code), keyword)
    if keyword_filter is not None:
        conditions.append(keyword_filter)
    total = (
        await db.execute(select(func.count()).select_from(ModelConfig).where(*conditions))
    ).scalar_one()
    rows = (
        await db.execute(
            select(ModelConfig)
            .where(*conditions)
            .order_by(ModelConfig.id.desc())
            .offset((page - 1) * page_size)
            .limit(page_size)
        )
    ).scalars().all()
    items = await decorate_collaboration(
        db,
        MODEL_SPEC,
        rows,
        [model_to_out(item, reveal=await _reveal_model_secret(db, user, item)).model_dump() for item in rows],
    )
    return Page[ModelConfigOut](
        items=[ModelConfigOut.model_validate(item) for item in items],
        total=int(total),
        page=page,
        page_size=page_size,
    )


@router.post(
    "",
    response_model=ModelConfigOut,
    summary="注册模型",
    dependencies=[Depends(require_permission("model:write"))],
)
async def create_model(
    payload: ModelConfigCreate,
    db: AsyncSession = Depends(get_db),
    user: CurrentUser = Depends(get_current_user),
) -> ModelConfigOut:
    target = await resolve_scope_target(db, payload.scope, user)
    exists = (
        await db.execute(
            select(ModelConfig.id).where(
                *scope_unique_conditions(
                    value_column=ModelConfig.code,
                    value=payload.code,
                    target=target,
                    project_column=ModelConfig.project_id,
                    domain_column=ModelConfig.domain_id,
                )
            )
        )
    ).scalar_one_or_none()
    if exists:
        raise ConflictError(f"模型编码 {payload.code} 在当前作用域已存在")
    await _ensure_single_active(
        db,
        role=payload.role.value,
        is_active=payload.is_active,
        project_id=target.project_id,
        domain_id=target.domain_id,
    )
    data = payload.model_dump(exclude={"api_key", "serve_password", "scope"})
    async with scope_write_context(db, target):
        model = ModelConfig(**data)
        target.apply(model)
        _apply_connection_defaults(model)
        _assert_model_targets_allowed(model)
        model.api_key_encrypted = encrypt_value(payload.api_key)
        model.serve_password_encrypted = encrypt_value(payload.serve_password)
        db.add(model)
        await db.flush()
        _audit_domain_model(db, target, user, "asset:domain_created", model)
        await db.commit()
        await db.refresh(model)
    invalidate_model_cache()
    return model_to_out(model, reveal=await _reveal_model_secret(db, user, model))


@router.post(
    "/opencode/catalog",
    response_model=OpenCodeCatalogOut,
    summary="拉取 OpenCode 可用模型与 Agent",
    dependencies=[Depends(require_permission("model:write"))],
)
async def opencode_catalog(
    payload: OpenCodeCatalogRequest,
    db: AsyncSession = Depends(get_db),
    user: CurrentUser = Depends(get_current_user),
) -> OpenCodeCatalogOut:
    serve_url = payload.serve_url
    serve_port = payload.serve_port
    username = payload.serve_username
    password = payload.serve_password
    directory = payload.opencode_directory

    # 编辑既有模型时允许留空密码，仅在目标地址源一致或具备密钥读权限时复用库中加密凭据，
    # 防止无 secret_read 权限者通过替换 serve_url 将库内密码发送到受控主机。
    if payload.model_id is not None:
        stored = await db.get(ModelConfig, payload.model_id)
        if stored is not None and stored.connection_type == ModelConnectionType.OPENCODE_SERVE.value:
            stored_base = _compose_serve_base(stored.serve_url or "", stored.serve_port or 4096)
            serve_url = serve_url or stored.serve_url
            serve_port = serve_port or stored.serve_port
            username = username or stored.serve_username
            directory = directory or stored.opencode_directory
            target_base = _compose_serve_base(serve_url or "", serve_port or 4096)
            if not password:
                if (await _reveal_model_secret(db, user, stored)) or _url_origin(
                    target_base
                ) == _url_origin(stored_base):
                    password = decrypt_value(stored.serve_password_encrypted)
                elif stored.serve_password_encrypted:
                    raise ForbiddenError(
                        "无模型密钥读取权限时变更 OpenCode 地址须重新填写访问密码"
                    )

    if not serve_url:
        raise ValidationError("请先填写 OpenCode Serve 地址")
    # R2 FINAL-30：工作目录必须为规范化绝对路径且落在允许范围内
    try:
        directory = validate_opencode_directory(directory)
    except LLMError as exc:
        raise ValidationError(str(exc)) from exc

    # 外部 HTTP 请求前释放 DB 连接
    if hasattr(db, "rollback"):
        await db.rollback()
    base_url = _compose_serve_base(serve_url, serve_port or 4096)
    # P0-04：拉取 OpenCode 目录前完整校验目标（含 DNS 解析出的全部 IP）
    await assert_url_allowed(base_url, field="serve_url")
    catalog = await fetch_opencode_catalog(
        base_url,
        username=username,
        password=password,
        directory=directory,
        timeout_seconds=payload.timeout_seconds,
    )
    return OpenCodeCatalogOut(
        serve_url=catalog.serve_url,
        models=[
            OpenCodeCatalogModelOut(
                value=item.value,
                provider_id=item.provider_id,
                model_id=item.model_id,
                name=item.name,
                status=item.status,
                enabled=item.enabled,
                context_limit=item.context_limit,
                output_limit=item.output_limit,
            )
            for item in catalog.models
        ],
        agents=[
            OpenCodeCatalogAgentOut(
                id=item.id,
                name=item.name,
                mode=item.mode,
                hidden=item.hidden,
            )
            for item in catalog.agents
        ],
    )


@router.get("/{model_id}", response_model=ModelConfigOut, summary="模型详情")
async def get_model(
    model_id: int,
    db: AsyncSession = Depends(get_db),
    user: CurrentUser = Depends(get_current_user),
) -> ModelConfigOut:
    model = await _get_model(db, model_id)
    payload = model_to_out(model, reveal=await _reveal_model_secret(db, user, model)).model_dump()
    return ModelConfigOut(**(await decorate_collaboration(db, MODEL_SPEC, [model], [payload]))[0])


@router.put(
    "/{model_id}",
    response_model=ModelConfigOut,
    summary="更新模型",
    dependencies=[Depends(require_permission("model:write"))],
)
async def update_model(
    model_id: int,
    payload: ModelConfigUpdate,
    db: AsyncSession = Depends(get_db),
    user: CurrentUser = Depends(get_current_user),
) -> ModelConfigOut:
    model = await _get_model(db, model_id)
    target = await resolve_scope_target(
        db,
        payload.scope,
        user,
        existing_scope=model.scope_type,
    )
    target.apply(model)
    async with scope_write_context(db, target):
        old_base_url = model.base_url
        old_serve_base = (
            _compose_serve_base(model.serve_url, model.serve_port or 4096)
            if model.serve_url
            else None
        )
        data = payload.model_dump(
            exclude_unset=True, exclude={"api_key", "serve_password", "scope"}
        )
        final_role = data.get("role", model.role)
        if isinstance(final_role, ModelRole):
            final_role = final_role.value
        final_active = data.get("is_active", model.is_active)
        await _ensure_single_active(
            db,
            role=str(final_role),
            is_active=bool(final_active),
            exclude_id=model.id,
            project_id=target.project_id,
            domain_id=target.domain_id,
        )
        old_extra_params = copy.deepcopy(model.extra_params)
        for key, value in data.items():
            setattr(model, key, value)
        clear_deprecated_if_reactivated(model, is_active=data.get("is_active"))
        _apply_connection_defaults(model)
        _assert_model_targets_allowed(model)
        # P2-12：extra_params 中的 *** 占位符保留库中原值
        if "extra_params" in data:
            model.extra_params = merge_placeholders(payload.extra_params, old_extra_params)

        api_key_replaced = False
        if payload.api_key is not None:
            current_key = decrypt_value(model.api_key_encrypted) or ""
            if not (
                payload.api_key == mask_value(current_key)
                and payload.api_key != current_key
            ):
                model.api_key_encrypted = encrypt_value(payload.api_key)
                api_key_replaced = True
        serve_password_replaced = False
        if payload.serve_password is not None:
            current_password = decrypt_value(model.serve_password_encrypted) or ""
            if not (
                payload.serve_password == mask_value(current_password)
                and payload.serve_password != current_password
            ):
                model.serve_password_encrypted = encrypt_value(payload.serve_password)
                serve_password_replaced = True

        if not await _reveal_model_secret(db, user, model):
            new_serve_base = (
                _compose_serve_base(model.serve_url, model.serve_port or 4096)
                if model.serve_url
                else None
            )
            base_changed = old_base_url and _url_origin(model.base_url) != _url_origin(
                old_base_url
            )
            serve_changed = (
                old_serve_base
                and new_serve_base
                and _url_origin(new_serve_base) != _url_origin(old_serve_base)
            )
            if base_changed and model.api_key_encrypted and not api_key_replaced:
                raise ForbiddenError("无模型密钥读取权限时修改服务地址须重新填写 API Key")
            if (
                serve_changed
                and model.serve_password_encrypted
                and not serve_password_replaced
            ):
                raise ForbiddenError(
                    "无模型密钥读取权限时修改 OpenCode 地址须重新填写访问密码"
                )
        _audit_domain_model(db, target, user, "asset:domain_updated", model)
        # 内容更新版本递增：共享资产升级不覆写历史，派生副本据此判断「上游已更新」遮蔽
        if data:
            model.version = int(model.version or 1) + 1
        await db.commit()
        await db.refresh(model)
    invalidate_model_cache()
    return model_to_out(model, reveal=await _reveal_model_secret(db, user, model))


@router.delete(
    "/{model_id}",
    response_model=MessageResponse,
    summary="删除模型",
    dependencies=[Depends(require_permission("model:write"))],
)
async def delete_model(
    model_id: int,
    db: AsyncSession = Depends(get_db),
    user: CurrentUser = Depends(get_current_user),
) -> MessageResponse:
    model = await _get_model(db, model_id)
    # ARCH-001 §4.5 场景 5：共享资产存在活跃引用时禁止下线，仅允许软废弃
    await ensure_deletable_or_deprecate(db, MODEL_SPEC, model, stage="delete")
    # 非对称 DOMAIN 治理：阶段用户即使具备 model:write 也不能停用/删除业务域共享模型。
    target = await resolve_scope_target(
        db, model.scope_type, user, existing_scope=model.scope_type
    )
    # 引用保护 1：启用的模拟器 / 用例编写模型是执行引擎的全局默认配置，
    # 删除会让后续执行直接失败；请先停用或切换到其他模型。
    if model.is_active and model.role in {
        ModelRole.SIMULATOR.value,
        ModelRole.CASE_AUTHOR.value,
    }:
        raise ConflictError(
            f"模型 {model.code} 是当前启用的 {model.role} 模型，请先停用后再删除"
        )
    # 引用保护 2：被用例的多裁判列表引用的模型不能删除。
    referencing = (
        await db.execute(
            select(TestCase.id)
            .where(
                TestCase.deleted_at.is_(None),
                cast(TestCase.judge_model_ids, JSONB).contains([model_id]),
            )
            .limit(1)
        )
    ).scalar_one_or_none()
    if referencing is not None:
        raise ConflictError(
            f"模型 {model.code} 已被用例（id={referencing}）的裁判模型列表引用，无法删除"
        )
    code = model.code
    async with scope_write_context(db, target):
        _audit_domain_model(db, target, user, "asset:domain_deleted", model)
        await db.delete(model)
        await db.commit()
    invalidate_model_cache()
    return MessageResponse(message=f"模型 {code} 已删除")


@router.post(
    "/{model_id}/test",
    response_model=ModelTestResult,
    summary="模型连通性测试",
    dependencies=[Depends(require_permission("model:test"))],
)
async def test_model(model_id: int, db: AsyncSession = Depends(get_db)) -> ModelTestResult:
    model = await _get_model(db, model_id)
    connection_type = model.connection_type
    context = ModelContext.from_orm(model)
    # 发起外部 LLM 连通性测试前释放 DB 连接
    if hasattr(db, "rollback"):
        await db.rollback()
    # P0-04：连通性测试前完整校验模型服务地址（含 DNS 解析出的全部 IP）
    if context.serve_url:
        await assert_url_allowed(
            _compose_serve_base(context.serve_url, context.serve_port or 4096),
            field="serve_url",
        )
    await assert_url_allowed(context.base_url, field="base_url")
    started = time.perf_counter()
    try:
        async with LLMClient(context) as client:
            result = await client.ping()
        return ModelTestResult(
            ok=True,
            connection_type=connection_type,
            latency_ms=round((time.perf_counter() - started) * 1000, 2),
            content=result.content[:500],
            prompt_tokens=result.prompt_tokens,
            completion_tokens=result.completion_tokens,
            message="连接成功",
        )
    except Exception as exc:
        return ModelTestResult(
            ok=False,
            connection_type=connection_type,
            latency_ms=round((time.perf_counter() - started) * 1000, 2),
            message=f"{type(exc).__name__}: {exc}",
        )


# ARCH-001 §4.2：模型配置统一协作流转（Fork 强制清空 api_key / serve_password）
register_collaboration_routes(
    router,
    MODEL_SPEC,
    serialize=lambda asset: model_to_out(asset, reveal=False).model_dump(),
    include=frozenset({"impact", "fork", "publish", "sync", "promote", "deprecate"}),
)
