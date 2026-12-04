"""L2 资产统一协作流转（ARCH-001 §4.2 / §4.5）。

为 Caliber / ModelConfig / DataSource / Capability（以及 Prompt 的补齐项）提供统一的：
脱敏 Fork、Publish-to-Domain、Request-Publish、影响面预检、上游更新遮蔽与 Diff 吸收、
软废弃防误删、DOMAIN → PLATFORM 提升申请。所有写入均经 ``scope_write_context`` 落库。
"""

from __future__ import annotations

import copy
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import String, cast, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from billing_qa.core.asset_scope import can_manage_domain_assets, resolve_scope_target, scope_write_context, ScopeTarget
from billing_qa.core.audit import write_audit
from billing_qa.core.authz import is_platform_admin
from billing_qa.core.context import CurrentUser, current_project_var
from billing_qa.core.exceptions import AppError, ConflictError, ForbiddenError, NotFoundError, ValidationError
from billing_qa.db.base import now
from billing_qa.models.test_case import TestCase
from billing_qa.models.workspace import Project

#: 复制时永远剥离的本地 / 谱系字段
_EXCLUDED_COPY_FIELDS: frozenset[str] = frozenset(
    {
        "id",
        "project_id",
        "domain_id",
        "created_at",
        "updated_at",
        "version",
        "forked_from_id",
        "forked_from_version",
        "deprecated_at",
        "is_builtin",
        "ref_count",
        "created_by",
        "updated_by",
        "cert_result",
        "certified_at",
        "certified_by",
        "last_probe_status",
        "last_probe_latency_ms",
        "last_probe_at",
        "last_probe_message",
    }
)


@dataclass(slots=True)
class AssetSpec:
    model: type
    label: str
    code_attr: str
    write_perm: str
    resource: str
    #: Fork / Publish / Promote 时必须清空的敏感字段（字段名 → 清空值）
    secret_fields: dict[str, Any] = field(default_factory=dict)
    version_attr: str = "version"


CALIBER_SPEC = AssetSpec(
    model=None,  # 延迟绑定避免循环导入
    label="业务口径",
    code_attr="key",
    write_perm="caliber:write",
    resource="caliber",
)
MODEL_SPEC = AssetSpec(
    model=None,
    label="模型配置",
    code_attr="code",
    write_perm="model:write",
    resource="model_config",
    secret_fields={
        "api_key_encrypted": None,
        "serve_password_encrypted": None,
    },
)
DATASOURCE_SPEC = AssetSpec(
    model=None,
    label="数据源",
    code_attr="code",
    write_perm="capability:write",
    resource="data_source",
    secret_fields={"endpoint_url": None, "auth_config": None},
)
CAPABILITY_SPEC = AssetSpec(
    model=None,
    label="取数能力",
    code_attr="key",
    write_perm="capability:write",
    resource="capability",
)


def _bind_specs() -> None:
    from billing_qa.models.candidate import Caliber
    from billing_qa.models.capability import Capability, DataSource
    from billing_qa.models.model_config import ModelConfig

    CALIBER_SPEC.model = Caliber
    MODEL_SPEC.model = ModelConfig
    DATASOURCE_SPEC.model = DataSource
    CAPABILITY_SPEC.model = Capability


def _version_of(asset: Any, spec: AssetSpec) -> int:
    return int(getattr(asset, spec.version_attr, 1) or 1)


def _code_of(asset: Any, spec: AssetSpec) -> str:
    return str(getattr(asset, spec.code_attr))


def _copy_columns(asset: Any) -> dict[str, Any]:
    data: dict[str, Any] = {}
    for column in asset.__table__.columns:
        name = column.name
        if name in _EXCLUDED_COPY_FIELDS:
            continue
        value = getattr(asset, name)
        data[name] = copy.deepcopy(value)
    return data


def _apply_secret_strip(data: dict[str, Any], spec: AssetSpec) -> None:
    for key, cleared in spec.secret_fields.items():
        if key in data:
            data[key] = cleared
    # 模型 extra_params 可能承载 api_key / authorization 等自定义请求头
    extra = data.get("extra_params")
    if isinstance(extra, dict):
        data["extra_params"] = {
            k: ("***" if any(tok in str(k).lower() for tok in ("key", "token", "authorization", "secret", "password")) else v)
            for k, v in extra.items()
        }


async def _load_visible(db: AsyncSession, spec: AssetSpec, asset_id: int) -> Any:
    assert spec.model is not None
    asset = await db.get(spec.model, asset_id)
    if asset is None:
        raise NotFoundError(f"{spec.label}不存在")
    return asset


async def _load_publish_source(db: AsyncSession, spec: AssetSpec, asset_id: int, user: CurrentUser, domain_id: int) -> Any:
    """加载可发布的 STAGE 资产：优先当前项目可见；否则允许本域资产维护者只读同域对端阶段副本。"""
    assert spec.model is not None
    visible = await db.get(spec.model, asset_id)
    if visible is not None:
        return visible
    if not await can_manage_domain_assets(db, user, domain_id):
        raise NotFoundError(f"{spec.label}不存在")
    from billing_qa.db.session import temporary_bypass_rls

    async with temporary_bypass_rls(db):
        source = await db.get(spec.model, asset_id)
        if source is None or source.project_id is None:
            raise NotFoundError(f"{spec.label}不存在")
        owner = await db.get(Project, int(source.project_id))
        if owner is None or owner.domain_id != domain_id:
            raise NotFoundError(f"{spec.label}不属于当前业务域")
    return source


def _require_project_context() -> Project:
    info = current_project_var.get()
    if info is None:
        raise ValidationError("缺少项目上下文，无法确定资产作用域")
    return info  # type: ignore[return-value]


async def fork_asset(
    db: AsyncSession,
    spec: AssetSpec,
    asset_id: int,
    user: CurrentUser,
    *,
    target_code: str | None = None,
    target_name: str | None = None,
) -> Any:
    """把 DOMAIN / PLATFORM 共享资产脱敏派生为当前阶段私有副本（密钥与地址永不随 Fork 复制）。"""
    _bind_specs()
    info = _require_project_context()
    source = await _load_visible(db, spec, asset_id)
    if source.project_id is not None:
        raise AppError(f"当前{spec.label}已是本阶段私有资产，可直接编辑", code="INVALID_FORK_SOURCE", status_code=400)
    code = (target_code or _code_of(source, spec)).strip()
    name = (target_name or f"{source.name}（{info.stage or 'STAGE'}私有）").strip()[:128]
    exists = (
        await db.execute(
            select(spec.model.id).where(  # type: ignore[attr-defined]
                getattr(spec.model, spec.code_attr) == code,
                spec.model.project_id == info.id,  # type: ignore[attr-defined]
            )
        )
    ).scalar_one_or_none()
    if exists is not None:
        raise ConflictError(f"当前阶段已存在同编码的私有{spec.label}，请指定新编码")
    data = _copy_columns(source)
    data[spec.code_attr] = code
    data["name"] = name
    _apply_secret_strip(data, spec)
    forked = spec.model(  # type: ignore[call-arg]
        **data,
        project_id=info.id,
        domain_id=None,
        forked_from_id=source.id,
        forked_from_version=_version_of(source, spec),
    )
    setattr(forked, spec.version_attr, 1)
    db.add(forked)
    write_audit(
        db,
        project_id=info.id,
        domain_id=info.domain_id,
        user=user,
        action=f"asset:fork_{spec.resource}",
        resource=spec.resource,
        resource_id=None,
        detail={
            "source_id": source.id,
            "source_code": _code_of(source, spec),
            "source_version": _version_of(source, spec),
            "target_code": code,
            "cleared": sorted(spec.secret_fields),
        },
    )
    await db.flush()
    await db.commit()
    await db.refresh(forked)
    return forked


async def asset_impact(db: AsyncSession, spec: AssetSpec, asset_id: int) -> dict[str, Any]:
    """跨阶段影响面预检：统计同业务域 DEV / QA 活跃用例中对资产的引用数（含 QA_GOLDEN）。"""
    _bind_specs()
    asset = await _load_visible(db, spec, asset_id)
    code = _code_of(asset, spec)
    domain_id = asset.domain_id
    if domain_id is None and asset.project_id is not None:
        domain_id = await db.scalar(select(Project.domain_id).where(Project.id == asset.project_id))
    if domain_id is None:
        # PLATFORM 资产：影响全部业务域
        project_rows = (await db.execute(select(Project.id, Project.stage).where(Project.is_active.is_(True)))).all()
    else:
        project_rows = (
            await db.execute(select(Project.id, Project.stage).where(Project.domain_id == domain_id, Project.is_active.is_(True)))
        ).all()
    if not project_rows:
        return {"total": 0, "dev_cases": 0, "qa_cases": 0, "qa_golden_cases": 0}
    pid_by_stage: dict[str, list[int]] = {"DEV": [], "QA": []}
    for pid, stage in project_rows:
        pid_by_stage.setdefault(str(stage), []).append(int(pid))
    conditions = [
        TestCase.deleted_at.is_(None),
        TestCase.status != "DRAFT",
        or_text(code),
    ]

    async def _count(stage: str, golden_only: bool = False) -> int:
        stmt = select(func.count()).select_from(TestCase).where(*conditions, TestCase.project_id.in_(pid_by_stage.get(stage, [])))
        if golden_only:
            stmt = stmt.where(TestCase.case_tier == "QA_GOLDEN")
        return int((await db.execute(stmt)).scalar_one() or 0)

    # 跨全阶段统计必须在受控 bypass 中进行（当前项目 RLS 看不到对端阶段用例）
    from billing_qa.db.session import temporary_bypass_rls

    async with temporary_bypass_rls(db):
        dev = await _count("DEV")
        qa = await _count("QA")
        golden = await _count("QA", golden_only=True)
    return {"total": dev + qa, "dev_cases": dev, "qa_cases": qa, "qa_golden_cases": golden}


def or_text(code: str):
    """用例对资产的引用条件：取数计划 / 答案契约 / 规则 / Prompt 引用的 JSON 文本包含资产编码。"""
    from sqlalchemy import or_

    return or_(
        cast(TestCase.plan_spec, String).like(f'%"{code}"%'),
        cast(TestCase.answer_envelope, String).like(f'%"{code}"%'),
        cast(TestCase.expected_rules, String).like(f'%"{code}"%'),
        cast(TestCase.prompt_overrides, String).like(f'%"{code}"%'),
    )


async def publish_asset_to_domain(
    db: AsyncSession,
    spec: AssetSpec,
    asset_id: int,
    user: CurrentUser,
    *,
    overwrite: bool = False,
) -> Any:
    """把本阶段私有资产发布为业务域共享标准（版本递增，不覆写历史；含密钥字段一律清空）。"""
    _bind_specs()
    info = _require_project_context()
    source = await _load_publish_source(db, spec, asset_id, user, int(info.domain_id))
    if source.project_id is None:
        raise AppError(f"仅本阶段私有{spec.label}可发布至业务域共享", code="INVALID_PUBLISH_SOURCE", status_code=400)
    target_scope = await resolve_scope_target(db, "DOMAIN", user)
    code = _code_of(source, spec)
    existing = (
        await db.execute(
            select(spec.model).where(
                spec.model.project_id.is_(None),  # type: ignore[attr-defined]
                spec.model.domain_id == info.domain_id,  # type: ignore[attr-defined]
                getattr(spec.model, spec.code_attr) == code,
            )
        )
    ).scalar_one_or_none()
    if existing is not None and not overwrite:
        raise ConflictError(f"业务域已存在同编码共享{spec.label}，请显式 overwrite_existing=true 后发布新版本")
    data = _copy_columns(source)
    _apply_secret_strip(data, spec)
    async with scope_write_context(db, target_scope):
        if existing is None:
            target = spec.model(**data, project_id=None, domain_id=info.domain_id)  # type: ignore[call-arg]
            setattr(target, spec.version_attr, 1)
            target.forked_from_id = source.forked_from_id or source.id  # type: ignore[attr-defined]
            db.add(target)
            action = "created"
        else:
            target = existing
            for key, value in data.items():
                setattr(target, key, value)
            setattr(target, spec.version_attr, _version_of(target, spec) + 1)
            action = "version_added"
        # 本地派生基线对齐到最新域版本，消除「上游已更新」遮蔽（源副本可能在对端阶段，需受控 bypass）
        from billing_qa.db.session import temporary_bypass_rls

        async with temporary_bypass_rls(db):
            local_row = await db.get(spec.model, int(source.id))  # type: ignore[arg-type]
            if local_row is not None:
                local_row.forked_from_id = target.id  # type: ignore[attr-defined]
                local_row.forked_from_version = _version_of(target, spec)  # type: ignore[attr-defined]
                await db.flush()
        write_audit(
            db,
            project_id=info.id,
            domain_id=info.domain_id,
            user=user,
            action=f"asset:publish_domain_{spec.resource}",
            resource=spec.resource,
            resource_id=target.id,
            detail={"source_id": source.id, "source_code": code, "target_version": _version_of(target, spec), "action": action},
        )
        await db.flush()
        await db.commit()
        await db.refresh(target)
    return target


async def request_publish_asset(db: AsyncSession, spec: AssetSpec, asset_id: int, user: CurrentUser) -> None:
    """非域写权者提申请：仅落审计 + 通知，由域负责人采纳发布。"""
    _bind_specs()
    info = _require_project_context()
    source = await _load_visible(db, spec, asset_id)
    if source.project_id is None or source.project_id != info.id:
        raise AppError(f"仅本阶段私有{spec.label}可以发起业务域发布申请", code="INVALID_PUBLISH_REQUEST", status_code=400)
    write_audit(
        db,
        project_id=info.id,
        domain_id=info.domain_id,
        user=user,
        action=f"asset:publish_requested_{spec.resource}",
        resource=spec.resource,
        resource_id=source.id,
        detail={"code": _code_of(source, spec), "name": source.name},
    )
    await db.commit()


async def sync_upstream_asset(db: AsyncSession, spec: AssetSpec, asset_id: int, user: CurrentUser) -> dict[str, Any]:
    """吸收上游 DOMAIN 最新版：覆写本地内容字段，保留本地作用域 / 版本递增 / 密钥不复制。"""
    _bind_specs()
    info = _require_project_context()
    asset = await _load_visible(db, spec, asset_id)
    if asset.project_id is None or asset.forked_from_id is None:  # type: ignore[attr-defined]
        raise AppError("仅派生自业务域标准的阶段私有资产可以吸收上游更新", code="INVALID_SYNC_SOURCE", status_code=400)
    upstream = await db.get(spec.model, int(asset.forked_from_id))  # type: ignore[attr-defined]
    if upstream is None:
        raise NotFoundError("上游资产已不存在")
    if _version_of(upstream, spec) <= int(asset.forked_from_version or 0):  # type: ignore[attr-defined]
        raise ConflictError("本地已是上游最新版本，无需吸收")
    data = _copy_columns(upstream)
    _apply_secret_strip(data, spec)
    changed: list[str] = []
    for key, value in data.items():
        if key in (spec.code_attr, "is_active"):
            continue
        if getattr(asset, key, None) != value:
            setattr(asset, key, value)
            changed.append(key)
    setattr(asset, spec.version_attr, _version_of(asset, spec) + 1)
    asset.forked_from_version = _version_of(upstream, spec)  # type: ignore[attr-defined]
    write_audit(
        db,
        project_id=info.id,
        domain_id=info.domain_id,
        user=user,
        action=f"asset:sync_upstream_{spec.resource}",
        resource=spec.resource,
        resource_id=asset.id,
        detail={"upstream_id": upstream.id, "upstream_version": _version_of(upstream, spec), "changed_fields": changed},
    )
    await db.commit()
    await db.refresh(asset)
    return {"asset": asset, "changed_fields": changed, "upstream_version": _version_of(upstream, spec)}


async def upstream_status(db: AsyncSession, spec: AssetSpec, rows: list[Any]) -> dict[int, dict[str, Any]]:
    """批量计算遮蔽状态：``upstream_updated`` / ``upstream_version``。"""
    _bind_specs()
    parent_ids = {int(r.forked_from_id) for r in rows if getattr(r, "forked_from_id", None)}
    parents: dict[int, Any] = {}
    if parent_ids:
        for parent in (await db.execute(select(spec.model).where(spec.model.id.in_(list(parent_ids))))).scalars().all():  # type: ignore[attr-defined]
            parents[int(parent.id)] = parent
    result: dict[int, dict[str, Any]] = {}
    for row in rows:
        parent = parents.get(int(row.forked_from_id)) if getattr(row, "forked_from_id", None) else None  # type: ignore[arg-type]
        if parent is None:
            result[int(row.id)] = {"upstream_updated": False, "upstream_version": None}
            continue
        parent_version = _version_of(parent, spec)
        result[int(row.id)] = {
            "upstream_updated": parent_version > int(getattr(row, "forked_from_version", 0) or 0),
            "upstream_version": parent_version,
        }
    return result


async def ensure_deletable_or_deprecate(db: AsyncSession, spec: AssetSpec, asset: Any, *, stage: str | None) -> None:
    """停用 / 删除 PLATFORM / DOMAIN 资产前跨全阶段校验活跃引用；有引用只允许软废弃。"""
    if asset.project_id is not None:
        return
    impact = await asset_impact(db, spec, int(asset.id))
    if impact["total"] > 0 and stage != "deprecate":
        raise ConflictError(
            f"该共享{spec.label}仍被 {impact['total']} 条活跃用例引用（DEV {impact['dev_cases']} / QA {impact['qa_cases']}，"
            f"其中 QA_GOLDEN {impact['qa_golden_cases']}），禁止物理删除，仅允许软废弃（deprecate）"
        )


async def deprecate_asset(db: AsyncSession, spec: AssetSpec, asset_id: int, user: CurrentUser) -> Any:
    _bind_specs()
    asset = await _load_visible(db, spec, asset_id)
    target = await resolve_scope_target(db, asset.scope_type, user, existing_scope=asset.scope_type)
    async with scope_write_context(db, target):
        asset.deprecated_at = now()  # type: ignore[attr-defined]
        asset.is_active = False  # type: ignore[attr-defined]
        write_audit(
            db,
            project_id=current_project_var.get().id if current_project_var.get() else None,
            domain_id=asset.domain_id,
            user=user,
            action=f"asset:deprecated_{spec.resource}",
            resource=spec.resource,
            resource_id=asset.id,
        )
        await db.commit()
    return asset


async def promote_to_platform(db: AsyncSession, spec: AssetSpec, asset_id: int, user: CurrentUser) -> dict[str, Any]:
    """DOMAIN → PLATFORM 跨域提升：多域主管发起申请，仅 SYSTEM_ADMIN 可执行沉淀（密钥一律剥离）。"""
    _bind_specs()
    asset = await _load_visible(db, spec, asset_id)
    if asset.domain_id is None:
        raise AppError("仅业务域共享资产可以提升为平台共享资产", code="INVALID_PROMOTE_SOURCE", status_code=400)
    if not await can_manage_domain_assets(db, user, int(asset.domain_id)) and not is_platform_admin(user):
        raise ForbiddenError("仅本域资产维护者或平台管理员可以发起提升申请")
    if not is_platform_admin(user):
        write_audit(
            db,
            project_id=current_project_var.get().id if current_project_var.get() else None,
            domain_id=asset.domain_id,
            user=user,
            action=f"asset:promote_platform_requested_{spec.resource}",
            resource=spec.resource,
            resource_id=asset.id,
            detail={"code": _code_of(asset, spec)},
        )
        await db.commit()
        return {"status": "REQUESTED", "message": "已向系统管理员提交 DOMAIN → PLATFORM 提升申请"}
    code = _code_of(asset, spec)
    exists = (
        await db.execute(
            select(spec.model.id).where(  # type: ignore[attr-defined]
                getattr(spec.model, spec.code_attr) == code,
                spec.model.project_id.is_(None),  # type: ignore[attr-defined]
                spec.model.domain_id.is_(None),  # type: ignore[attr-defined]
            )
        )
    ).scalar_one_or_none()
    if exists is not None:
        raise ConflictError(f"平台已存在同编码共享{spec.label}")
    data = _copy_columns(asset)
    _apply_secret_strip(data, spec)
    async with scope_write_context(db, ScopeTarget(scope="PLATFORM", project_id=None, domain_id=None, requires_bypass=True)):
        target = spec.model(**data, project_id=None, domain_id=None)  # type: ignore[call-arg]
        setattr(target, spec.version_attr, 1)
        target.forked_from_id = asset.id  # type: ignore[attr-defined]
        db.add(target)
        write_audit(
            db,
            project_id=None,
            domain_id=None,
            user=user,
            action=f"asset:promote_platform_{spec.resource}",
            resource=spec.resource,
            resource_id=None,
            detail={"source_id": asset.id, "source_code": code, "cleared": sorted(spec.secret_fields)},
        )
        await db.flush()
        await db.commit()
        await db.refresh(target)
    return {"status": "PROMOTED", "id": target.id, "code": code}


def collaboration_fields(asset: Any, spec: AssetSpec, upstream: dict[str, Any] | None = None) -> dict[str, Any]:
    return {
        "version": _version_of(asset, spec),
        "forked_from_id": getattr(asset, "forked_from_id", None),
        "forked_from_version": getattr(asset, "forked_from_version", None),
        "deprecated_at": getattr(asset, "deprecated_at", None),
        "upstream_updated": bool(upstream and upstream.get("upstream_updated")),
        "upstream_version": upstream.get("upstream_version") if upstream else None,
    }
