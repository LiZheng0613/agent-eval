"""数据源与取数能力管理，以及取证执行（内部能力，外部 endpoint 由对接方提供）。"""

from __future__ import annotations

import json
from typing import Any

from fastapi import APIRouter, Depends, Query
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from agent_eval.api.v1.asset_collaboration_routes import (
    decorate_collaboration,
    register_collaboration_routes,
)
from agent_eval.api.v1.environments import assert_environment_access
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
from agent_eval.core.crypto import decrypt_value, encrypt_value
from agent_eval.core.exceptions import ConflictError, NotFoundError, ValidationError
from agent_eval.core.permissions import PermissionCode
from agent_eval.core.search import keyword_condition
from agent_eval.core.security import get_current_operator, get_current_user
from agent_eval.db.base import now
from agent_eval.db.session import get_db
from agent_eval.models.capability import Capability, DataSource
from agent_eval.models.environment import Environment
from agent_eval.models.gold_query import GoldQuery
from agent_eval.models.test_case import TestCase
from agent_eval.schemas.common import MessageResponse, Page
from agent_eval.schemas.ops import (
    CapabilityCreate,
    CapabilityExecuteRequest,
    CapabilityExecuteResult,
    CapabilityOut,
    CapabilityUpdate,
    DataSourceCreate,
    DataSourceOut,
    DataSourceProbeRequest,
    DataSourceUpdate,
    GoldQueryOut,
    ProbeResult,
)
from agent_eval.services.adapter.target_api import EnvContext
from agent_eval.services.asset_collaboration import (
    CAPABILITY_SPEC,
    DATASOURCE_SPEC,
    ensure_deletable_or_deprecate,
)
from agent_eval.services.capability.service import execute_capability, probe_data_source
from agent_eval.services.facts import iter_envelope_facts

router = APIRouter(
    tags=["取数资产"],
    dependencies=[
        Depends(get_current_project),
        Depends(
            require_module_access(
                "capability:read",
                ("capability:write", "capability:execute"),
            )
        )
    ],
)


# ---------------------------------------------------------------------- #
# 数据源
# ---------------------------------------------------------------------- #
def _audit_domain_asset(
    db: AsyncSession,
    target: Any,
    user: CurrentUser,
    action: str,
    resource: str,
    resource_id: int | str,
    code: str,
) -> None:
    """DOMAIN 级数据源/能力变更写入域级审计，阶段私有资产不重复记录。"""
    if target.scope != "DOMAIN":
        return
    info = current_project_var.get()
    write_audit(
        db,
        project_id=info.id if info is not None else None,
        domain_id=target.domain_id,
        user=user,
        action=action,
        resource=resource,
        resource_id=resource_id,
        detail={"code": code, "scope": target.scope},
    )


async def _get_source(db: AsyncSession, source_id: int) -> DataSource:
    source = await db.get(DataSource, source_id)
    if source is None:
        raise NotFoundError("数据源不存在")
    return source


def _source_out(source: DataSource, *, reveal: bool = False) -> DataSourceOut:
    # ORM 上的 auth_config 是密文字符串，不能直接交给 dict 字段校验。
    fields = {
        name: getattr(source, name)
        for name in DataSourceOut.model_fields
        if name not in {"has_auth", "auth_config"} and hasattr(source, name)
    }
    data = DataSourceOut(**fields, has_auth=bool(source.auth_config))
    if reveal and source.auth_config:
        try:
            data.auth_config = json.loads(decrypt_value(source.auth_config) or "{}")
        except (json.JSONDecodeError, TypeError):
            data.auth_config = None
    return data


def _can_read_auth(user: CurrentUser) -> bool:
    """数据源鉴权配置属于敏感值，仅对拥有编辑权限的账号回显明文（项目权限层）。"""
    return PermissionCode.CAPABILITY_WRITE.value in user.permissions


async def _reveal_source_auth(db: AsyncSession, user: CurrentUser, source: DataSource) -> bool:
    """作用域感知的数据源凭据解密门禁（ARCH-001 §5.2 第 2 处漏洞根治）。

    ``PLATFORM`` 数据源凭据仅 ``SYSTEM_ADMIN`` 可解密；``DOMAIN`` 数据源凭据仅 ``SYSTEM_ADMIN``
    与具备本域 ``domain:asset_write`` 且持 ``capability:write`` 者可解密；``STAGE`` 按项目权限控制。
    """
    if not _can_read_auth(user):
        return False
    return await can_reveal_asset_secret_async(db, user, source, PermissionCode.CAPABILITY_WRITE.value)


def _encode_auth(auth: dict | None) -> str | None:
    if auth is None:
        return None
    return encrypt_value(json.dumps(auth, ensure_ascii=False))


@router.get("/data-sources", response_model=Page[DataSourceOut], summary="数据源列表")
async def list_data_sources(
    kind: str | None = None,
    is_active: bool | None = None,
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=200),
    db: AsyncSession = Depends(get_db),
    user: CurrentUser = Depends(get_current_user),
) -> Page[DataSourceOut]:
    conditions = []
    if kind:
        conditions.append(DataSource.kind == kind)
    if is_active is not None:
        conditions.append(DataSource.is_active.is_(is_active))
    total = (
        await db.execute(select(func.count()).select_from(DataSource).where(*conditions))
    ).scalar_one()
    rows = (
        await db.execute(
            select(DataSource)
            .where(*conditions)
            .order_by(DataSource.id.desc())
            .offset((page - 1) * page_size)
            .limit(page_size)
        )
    ).scalars().all()
    items = await decorate_collaboration(
        db,
        DATASOURCE_SPEC,
        rows,
        [_source_out(row, reveal=await _reveal_source_auth(db, user, row)).model_dump() for row in rows],
    )
    return Page[DataSourceOut](
        items=[DataSourceOut.model_validate(item) for item in items],
        total=int(total),
        page=page,
        page_size=page_size,
    )


@router.post(
    "/data-sources",
    response_model=DataSourceOut,
    summary="新增数据源",
    dependencies=[Depends(require_permission("capability:write"))],
)
async def create_data_source(
    payload: DataSourceCreate,
    db: AsyncSession = Depends(get_db),
    user: CurrentUser = Depends(get_current_user),
) -> DataSourceOut:
    target = await resolve_scope_target(db, payload.scope, user)
    exists = (
        await db.execute(
            select(DataSource.id).where(
                *scope_unique_conditions(
                    value_column=DataSource.code,
                    value=payload.code,
                    target=target,
                    project_column=DataSource.project_id,
                    domain_column=DataSource.domain_id,
                )
            )
        )
    ).scalar_one_or_none()
    if exists:
        raise ConflictError(f"数据源编码 {payload.code} 在当前作用域已存在")
    data = payload.model_dump(exclude={"scope"})
    auth = data.pop("auth_config", None)
    source = DataSource(**data, auth_config=_encode_auth(auth))
    target.apply(source)
    async with scope_write_context(db, target):
        db.add(source)
        await db.flush()
        _audit_domain_asset(
            db, target, user, "asset:domain_created", "data_source", source.id, source.code
        )
        await db.commit()
        await db.refresh(source)
    return _source_out(source, reveal=await _reveal_source_auth(db, user, source))


@router.get("/data-sources/{source_id}", response_model=DataSourceOut, summary="数据源详情")
async def get_data_source(
    source_id: int,
    db: AsyncSession = Depends(get_db),
    user: CurrentUser = Depends(get_current_user),
) -> DataSourceOut:
    source = await _get_source(db, source_id)
    reveal = await _reveal_source_auth(db, user, source)
    payload = _source_out(source, reveal=reveal).model_dump()
    return DataSourceOut(**(await decorate_collaboration(db, DATASOURCE_SPEC, [source], [payload]))[0])


@router.put(
    "/data-sources/{source_id}",
    response_model=DataSourceOut,
    summary="编辑数据源",
    dependencies=[Depends(require_permission("capability:write"))],
)
async def update_data_source(
    source_id: int,
    payload: DataSourceUpdate,
    db: AsyncSession = Depends(get_db),
    user: CurrentUser = Depends(get_current_user),
) -> DataSourceOut:
    source = await _get_source(db, source_id)
    target = await resolve_scope_target(
        db, payload.scope, user, existing_scope=source.scope_type
    )
    target.apply(source)
    async with scope_write_context(db, target):
        updates = payload.model_dump(exclude_unset=True, exclude={"scope"})
        if "auth_config" in updates:
            updates["auth_config"] = _encode_auth(updates["auth_config"])
        for key, value in updates.items():
            setattr(source, key, value)
        clear_deprecated_if_reactivated(source, is_active=updates.get("is_active"))
        # 内容更新版本递增（共享资产升级不覆写历史，供派生副本做上游遮蔽告警）
        if updates:
            source.version = int(source.version or 1) + 1
        _audit_domain_asset(
            db, target, user, "asset:domain_updated", "data_source", source.id, source.code
        )
        await db.commit()
        await db.refresh(source)
    return _source_out(source, reveal=await _reveal_source_auth(db, user, source))


@router.delete(
    "/data-sources/{source_id}",
    response_model=MessageResponse,
    summary="停用数据源",
    dependencies=[Depends(require_permission("capability:write"))],
)
async def delete_data_source(
    source_id: int,
    db: AsyncSession = Depends(get_db),
    user: CurrentUser = Depends(get_current_user),
) -> MessageResponse:
    source = await _get_source(db, source_id)
    # ARCH-001 §4.5 场景 5：共享资产存在活跃引用时禁止下线，仅允许软废弃
    await ensure_deletable_or_deprecate(db, DATASOURCE_SPEC, source, stage="delete")
    # 非对称 DOMAIN 治理：阶段用户不能停用业务域共享数据源。
    target = await resolve_scope_target(
        db, source.scope_type, user, existing_scope=source.scope_type
    )
    referenced = await db.scalar(
        select(Capability.key)
        .where(
            Capability.source_id == source_id,
            Capability.is_active.is_(True),
        )
        .limit(1)
    )
    if referenced is not None:
        raise ConflictError(
            f"数据源仍被启用能力 {referenced} 引用，请先停用能力后再停用数据源"
        )
    async with scope_write_context(db, target):
        source.is_active = False
        _audit_domain_asset(
            db, target, user, "asset:domain_deleted", "data_source", source.id, source.code
        )
        await db.commit()
    return MessageResponse(message=f"数据源 {source.code} 已停用")


@router.post(
    "/data-sources/{source_id}/probe",
    response_model=ProbeResult,
    summary="探活数据源",
    dependencies=[Depends(require_permission("capability:execute"))],
)
async def probe_source(
    source_id: int,
    payload: DataSourceProbeRequest | None = None,
    db: AsyncSession = Depends(get_db),
    user: CurrentUser = Depends(get_current_user),
) -> ProbeResult:
    source = await _get_source(db, source_id)
    target = await resolve_scope_target(
        db, source.scope_type, user, existing_scope=source.scope_type
    )
    env_vars: dict[str, str] = {}
    if payload and payload.environment_id is not None:
        env = await db.get(Environment, int(payload.environment_id))
        if env is None or not env.is_active:
            raise NotFoundError("试跑环境不存在或已停用")
        assert_environment_access(env, user)
        env_vars = EnvContext.from_orm(env).variables
    # 先在会话内读取/解密配置并构造执行器，再释放 DB 事务执行外部网络探活
    db.expunge(source)
    await db.rollback()
    result = await probe_data_source(source, env_vars=env_vars)
    source = await _get_source(db, source_id)
    async with scope_write_context(db, target):
        source.last_probe_status = result["status"]
        source.last_probe_latency_ms = result["latency_ms"]
        source.last_probe_message = result["message"][:2000]
        source.last_probe_at = now()
        await db.commit()
    return ProbeResult(**result)


# ---------------------------------------------------------------------- #
# 取数能力
# ---------------------------------------------------------------------- #
async def _get_capability(db: AsyncSession, capability_id: int) -> Capability:
    capability = await db.get(Capability, capability_id)
    if capability is None:
        raise NotFoundError("取数能力不存在")
    return capability


@router.get("/capabilities", response_model=Page[CapabilityOut], summary="能力列表")
async def list_capabilities(
    status: str | None = None,
    is_active: bool | None = None,
    keyword: str | None = None,
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=200),
    db: AsyncSession = Depends(get_db),
) -> Page[CapabilityOut]:
    conditions = []
    if status:
        conditions.append(Capability.status == status)
    if is_active is not None:
        conditions.append(Capability.is_active.is_(is_active))
    keyword_filter = keyword_condition((Capability.name, Capability.key), keyword)
    if keyword_filter is not None:
        conditions.append(keyword_filter)
    total = (
        await db.execute(select(func.count()).select_from(Capability).where(*conditions))
    ).scalar_one()
    rows = (
        await db.execute(
            select(Capability)
            .where(*conditions)
            .order_by(Capability.id.desc())
            .offset((page - 1) * page_size)
            .limit(page_size)
        )
    ).scalars().all()
    items = await decorate_collaboration(
        db,
        CAPABILITY_SPEC,
        rows,
        [CapabilityOut.model_validate(row).model_dump() for row in rows],
    )
    return Page[CapabilityOut](
        items=[CapabilityOut(**item) for item in items],
        total=int(total),
        page=page,
        page_size=page_size,
    )


@router.post(
    "/capabilities",
    response_model=CapabilityOut,
    summary="新增能力",
    dependencies=[Depends(require_permission("capability:write"))],
)
async def create_capability(
    payload: CapabilityCreate,
    db: AsyncSession = Depends(get_db),
    user: CurrentUser = Depends(get_current_user),
) -> CapabilityOut:
    target = await resolve_scope_target(db, payload.scope, user)
    exists = (
        await db.execute(
            select(Capability.id).where(
                *scope_unique_conditions(
                    value_column=Capability.key,
                    value=payload.key,
                    target=target,
                    project_column=Capability.project_id,
                    domain_column=Capability.domain_id,
                )
            )
        )
    ).scalar_one_or_none()
    if exists:
        raise ConflictError(f"能力键 {payload.key} 在当前作用域已存在")
    await _ensure_source(db, payload.source_id)
    capability = Capability(**payload.model_dump(exclude={"scope"}))
    target.apply(capability)
    async with scope_write_context(db, target):
        db.add(capability)
        await db.flush()
        _audit_domain_asset(
            db,
            target,
            user,
            "asset:domain_created",
            "capability",
            capability.id,
            capability.key,
        )
        await db.commit()
        await db.refresh(capability)
    return CapabilityOut.model_validate(capability)


@router.get("/capabilities/{capability_id}", response_model=CapabilityOut, summary="能力详情")
async def get_capability(
    capability_id: int, db: AsyncSession = Depends(get_db)
) -> CapabilityOut:
    row = await _get_capability(db, capability_id)
    decorated = await decorate_collaboration(db, CAPABILITY_SPEC, [row], [CapabilityOut.model_validate(row).model_dump()])
    return CapabilityOut(**decorated[0])


@router.put(
    "/capabilities/{capability_id}",
    response_model=CapabilityOut,
    summary="编辑能力",
    dependencies=[Depends(require_permission("capability:write"))],
)
async def update_capability(
    capability_id: int,
    payload: CapabilityUpdate,
    db: AsyncSession = Depends(get_db),
    operator: str = Depends(get_current_operator),
    user: CurrentUser = Depends(get_current_user),
) -> CapabilityOut:
    capability = await _get_capability(db, capability_id)
    target = await resolve_scope_target(
        db, payload.scope, user, existing_scope=capability.scope_type
    )
    target.apply(capability)
    async with scope_write_context(db, target):
        updates = payload.model_dump(exclude_unset=True, exclude={"scope"})
        await _ensure_source(db, updates.get("source_id"))
        versioned_fields = {
            "query_text",
            "params_schema",
            "param_binding",
            "source_id",
            "source_code",
            "kind",
        }
        versioned_changed = any(
            getattr(capability, key) != updates[key]
            for key in (versioned_fields & set(updates))
        )
        if versioned_changed:
            capability.version += 1
            # 已认证能力变更查询逻辑/数据源/参数绑定后，若未显式重认证则自动退回草稿。
            if (
                str(capability.status).upper() == "CERTIFIED"
                and updates.get("status") in (None, "CERTIFIED")
            ):
                updates["status"] = "DRAFT"
                capability.certified_at = None
                capability.certified_by = None
        if (
            updates.get("status") == "CERTIFIED"
            and str(capability.status).upper() != "CERTIFIED"
        ):
            capability.certified_at = now()
            capability.certified_by = operator
        for key, value in updates.items():
            setattr(capability, key, value)
        if updates.get("status") != "DEPRECATED":
            clear_deprecated_if_reactivated(capability, is_active=updates.get("is_active"))
        _audit_domain_asset(
            db,
            target,
            user,
            "asset:domain_updated",
            "capability",
            capability.id,
            capability.key,
        )
        await db.commit()
        await db.refresh(capability)
    return CapabilityOut.model_validate(capability)


@router.delete(
    "/capabilities/{capability_id}",
    response_model=MessageResponse,
    summary="停用能力",
    dependencies=[Depends(require_permission("capability:write"))],
)
async def delete_capability(
    capability_id: int,
    db: AsyncSession = Depends(get_db),
    user: CurrentUser = Depends(get_current_user),
) -> MessageResponse:
    capability = await _get_capability(db, capability_id)
    # ARCH-001 §4.5 场景 5：共享资产存在活跃引用时禁止下线，仅允许软废弃
    await ensure_deletable_or_deprecate(db, CAPABILITY_SPEC, capability, stage="delete")
    # 非对称 DOMAIN 治理：阶段用户不能停用业务域共享能力。
    target = await resolve_scope_target(
        db, capability.scope_type, user, existing_scope=capability.scope_type
    )
    async with scope_write_context(db, target):
        capability.is_active = False
        _audit_domain_asset(
            db,
            target,
            user,
            "asset:domain_deleted",
            "capability",
            capability.id,
            capability.key,
        )
        await db.commit()
    return MessageResponse(message=f"能力 {capability.key} 已停用")


@router.post(
    "/capabilities/{capability_id}/evidence",
    response_model=CapabilityExecuteResult,
    summary="执行能力取证并生成 GoldQuery",
    dependencies=[Depends(require_permission("capability:execute"))],
)
async def execute_evidence(
    capability_id: int,
    payload: CapabilityExecuteRequest,
    db: AsyncSession = Depends(get_db),
    user: CurrentUser = Depends(get_current_user),
) -> CapabilityExecuteResult:
    capability = await _get_capability(db, capability_id)
    cap_id = capability.id
    cap_key = capability.key
    case = await db.get(TestCase, payload.case_id)
    if case is None or case.deleted_at is not None:
        raise NotFoundError("用例不存在")
    fact_ids = list(payload.fact_ids)
    if not fact_ids and case.answer_envelope:
        fact_ids = [
            str(fact.get("id"))
            for section, fact in iter_envelope_facts(case.answer_envelope)
            if section == "must" and fact.get("id")
        ]
    env_vars: dict[str, str] = {}
    secret_values: set[str] = set()
    environment_id = payload.environment_id or case.environment_id
    if environment_id is not None:
        env = await db.get(Environment, int(environment_id))
        if env is not None:
            assert_environment_access(env, user)
            env_ctx = EnvContext.from_orm(env)
            env_vars = env_ctx.variables
            secret_values = env_ctx.secret_values
    result, gold = await execute_capability(
        db,
        capability,
        case_id=case.id,
        params=payload.params,
        context=payload.context,
        fact_ids=fact_ids,
        session_id=payload.session_id,
        max_rows=payload.max_rows,
        timeout_seconds=payload.timeout_seconds,
        env_vars=env_vars,
        secret_values=secret_values,
    )
    await db.commit()
    await db.refresh(gold)
    return CapabilityExecuteResult(
        capability_id=cap_id,
        capability_key=cap_key,
        execution=result.to_dict(),
        gold_query=GoldQueryOut.model_validate(gold),
    )


@router.get(
    "/gold-queries", response_model=Page[GoldQueryOut], summary="取证记录（GoldQuery）"
)
async def list_gold_queries(
    case_id: int | None = None,
    capability_id: int | None = None,
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=200),
    db: AsyncSession = Depends(get_db),
) -> Page[GoldQueryOut]:
    conditions = []
    if case_id:
        conditions.append(GoldQuery.case_id == case_id)
    if capability_id:
        conditions.append(GoldQuery.capability_id == capability_id)
    total = (
        await db.execute(select(func.count()).select_from(GoldQuery).where(*conditions))
    ).scalar_one()
    rows = (
        await db.execute(
            select(GoldQuery)
            .where(*conditions)
            .order_by(GoldQuery.executed_at.desc(), GoldQuery.id.desc())
            .offset((page - 1) * page_size)
            .limit(page_size)
        )
    ).scalars().all()
    return Page[GoldQueryOut](
        items=[GoldQueryOut.model_validate(row) for row in rows],
        total=int(total),
        page=page,
        page_size=page_size,
    )


async def _ensure_source(db: AsyncSession, source_id: int | None) -> None:
    if source_id is None:
        return
    source = await db.get(DataSource, source_id)
    if source is None:
        raise ValidationError(f"数据源 {source_id} 不存在")


# ARCH-001 §4.2：数据源 / 取数能力统一协作流转（数据源 Fork 强制清空 endpoint_url 与 auth_config）
register_collaboration_routes(
    router,
    DATASOURCE_SPEC,
    serialize=lambda asset: _source_out(asset, reveal=False).model_dump(),
    path_prefix="/data-sources",
    include=frozenset({"impact", "fork", "deprecate"}),
)
register_collaboration_routes(
    router,
    CAPABILITY_SPEC,
    serialize=lambda asset: CapabilityOut.model_validate(asset).model_dump(),
    path_prefix="/capabilities",
    include=frozenset({"impact", "fork", "publish", "sync", "promote", "deprecate"}),
)
