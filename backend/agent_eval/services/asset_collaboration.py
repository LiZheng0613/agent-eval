"""L2 资产统一协作流转（ARCH-001 §4.2 / §4.5）。

为 Caliber / ModelConfig / DataSource / Capability（以及 Prompt 的补齐项）提供统一的：
脱敏 Fork、Publish-to-Domain、Request-Publish、影响面预检、上游更新遮蔽与 Diff 吸收、
软废弃防误删、DOMAIN → PLATFORM 提升申请。所有写入均经 ``scope_write_context`` 落库。
"""

from __future__ import annotations

import copy
import hashlib
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import String, cast, func, select, update
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.attributes import set_committed_value

from agent_eval.core.asset_scope import (
    ScopeTarget,
    bump_l2_cache_epochs,
    can_manage_domain_assets,
    clear_deprecated_if_reactivated,
    resolve_scope_target,
    scope_write_context,
)
from agent_eval.core.audit import write_audit
from agent_eval.core.authz import is_platform_admin
from agent_eval.core.context import CurrentUser, current_project_var
from agent_eval.core.exceptions import (
    AppError,
    ConflictError,
    ForbiddenError,
    NotFoundError,
    ValidationError,
)
from agent_eval.core.logging import get_logger
from agent_eval.core.secret_masker import mask_nested
from agent_eval.db.base import now
from agent_eval.models.test_case import TestCase
from agent_eval.models.workspace import Project

logger = get_logger(__name__)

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
TELEMETRY_SPEC = AssetSpec(
    model=None,
    label="外部运行底座",
    code_attr="code",
    write_perm="environment:write",
    resource="telemetry_provider",
    # 底座独立鉴权 (/token/password/mTLS) 在跨阶段派生时一律清空，避免凭据外泄
    secret_fields={"auth_config": None},
)


def _bind_specs() -> None:
    from agent_eval.models.candidate import Caliber
    from agent_eval.models.capability import Capability, DataSource
    from agent_eval.models.model_config import ModelConfig

    CALIBER_SPEC.model = Caliber
    MODEL_SPEC.model = ModelConfig
    DATASOURCE_SPEC.model = DataSource
    CAPABILITY_SPEC.model = Capability
    from agent_eval.models.telemetry_provider import TelemetryProvider

    TELEMETRY_SPEC.model = TelemetryProvider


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
    # 模型 extra_params 可能承载 api_key / authorization 等自定义请求头：递归脱敏（嵌套 dict / list）
    extra = data.get("extra_params")
    if isinstance(extra, dict):
        data["extra_params"] = mask_nested(extra)


def _is_model_spec(spec: AssetSpec) -> bool:
    return spec.resource == "model_config"


#: credential_patch 允许的字段（AUDIT-012：不再把任意键当「任意列补丁」写入目标资产）
CREDENTIAL_PATCH_FIELDS: frozenset[str] = frozenset({"api_key", "serve_password", "auth_config"})


def _credential_fields_for(spec: AssetSpec) -> frozenset[str]:
    if _is_model_spec(spec):
        return frozenset({"api_key", "serve_password"})
    if spec.resource == "telemetry_provider":
        return frozenset({"auth_config"})
    return frozenset()


def _apply_credential_patch(
    data: dict[str, Any], spec: AssetSpec, patch: dict[str, Any] | None
) -> set[str]:
    """审批人可选补密：明文只在本次请求内存中，立即 Fernet 加密后写入目标资产。

    AUDIT-012：
    * 仅允许凭据键（模型：``api_key`` / ``serve_password``；外部底座：``auth_config``），
      任何其他字段（如 ``base_url`` / ``code`` / ``name``）直接 ``ValidationError``；
    * ``"***"`` 占位符不覆盖已有密文，也不视为「新提供了有效凭据」。
    返回实际提供有效凭据的字段集合。
    """
    if not patch:
        return set()
    from agent_eval.core.crypto import encrypt_value
    from agent_eval.core.secret_masker import is_placeholder

    if not isinstance(patch, dict):
        raise ValidationError("credential_patch 必须是对象")
    allowed = _credential_fields_for(spec)
    illegal = sorted(str(key) for key in patch if str(key) not in allowed)
    if illegal:
        raise ValidationError(
            f"credential_patch 仅允许凭据字段 {sorted(allowed)}，拒绝字段: {', '.join(illegal)}"
        )
    provided: set[str] = set()
    if _is_model_spec(spec):
        for field in ("api_key", "serve_password"):
            raw = patch.get(field)
            if raw in (None, "") or is_placeholder(str(raw)):
                continue
            data[f"{field}_encrypted"] = encrypt_value(str(raw))
            provided.add(field)
    if spec.resource == "telemetry_provider":
        auth = patch.get("auth_config")
        if isinstance(auth, dict):
            encrypted = _encrypt_auth_tree(auth)
            if encrypted:
                data["auth_config"] = encrypted
                provided.add("auth_config")
    return provided


def _encrypt_auth_tree(node: Any) -> Any:
    """外部底座鉴权树：敏感字面量统一 Fernet 加密，保留结构。"""
    from agent_eval.core.crypto import encrypt_value
    from agent_eval.core.secret_masker import is_sensitive_credential_key

    if isinstance(node, dict):
        result: dict[str, Any] = {}
        for key, value in node.items():
            key_str = str(key)
            if isinstance(value, (dict, list)):
                result[key_str] = _encrypt_auth_tree(value)
            elif is_sensitive_credential_key(key_str) and value not in (None, "", "***"):
                result[f"{key_str}_encrypted"] = encrypt_value(str(value))
            else:
                result[key_str] = value
        return result
    if isinstance(node, list):
        return [_encrypt_auth_tree(item) for item in node]
    return node


def _has_required_credentials(spec: AssetSpec, data: dict[str, Any]) -> bool:
    if _is_model_spec(spec):
        return bool(
            data.get("api_key_encrypted") or data.get("serve_password_encrypted")
        )
    if spec.resource == "telemetry_provider":
        return bool(data.get("auth_config"))
    return True


def _is_pg_deadlock(exc: BaseException) -> bool:
    orig = getattr(exc, "orig", None)
    sqlstate = getattr(orig, "sqlstate", None) or getattr(orig, "pgcode", None)
    return sqlstate == "40P01" or "deadlock detected" in str(exc).lower()


def _sqlstate(exc: BaseException) -> str | None:
    orig = getattr(exc, "orig", None)
    return getattr(orig, "sqlstate", None) or getattr(orig, "pgcode", None)


async def _commit_with_deadlock_guard(
    db: AsyncSession,
    *,
    message: str = "并发写入冲突，请刷新后重试",
) -> None:
    """R2-P2-04 / R2-A16：并发直办 / 发布检测到死锁或唯一冲突时返回明确 409。"""
    try:
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        raise ConflictError(message) from exc
    except DBAPIError as exc:
        await db.rollback()
        if _is_pg_deadlock(exc) or _sqlstate(exc) == "23505":
            raise ConflictError(message) from exc
        raise


async def _flush_or_conflict(
    db: AsyncSession,
    *,
    message: str = "并发写入冲突，请刷新后重试",
) -> None:
    try:
        await db.flush()
    except IntegrityError as exc:
        await db.rollback()
        raise ConflictError(message) from exc


async def lock_asset_row(
    db: AsyncSession,
    spec: AssetSpec,
    asset_id: int,
    *,
    allow_bypass: bool = True,
    required: bool = True,
) -> Any | None:
    """R2-A16：单次 ``SELECT ... FOR UPDATE`` + ``populate_existing=True`` 读取最新资产行。

    先锁行再读取版本号，避免 identity map 复用旧属性导致并发发布版本号重复 / 唯一冲突。
    跨阶段源资产在当前项目 RLS 下不可见时，按需使用受控 bypass 重试锁行。
    """
    assert spec.model is not None
    stmt = (
        select(spec.model)
        .where(spec.model.id == int(asset_id))
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    row = (await db.execute(stmt)).scalar_one_or_none()
    if row is None and allow_bypass:
        from agent_eval.db.session import temporary_bypass_rls

        async with temporary_bypass_rls(db):
            row = (await db.execute(stmt)).scalar_one_or_none()
    if row is None and required:
        raise NotFoundError(f"{spec.label}不存在")
    return row


async def bump_asset_version_atomic(
    db: AsyncSession,
    spec: AssetSpec,
    asset: Any,
    *,
    extra_values: dict[str, Any] | None = None,
) -> int:
    """R2-A16：在已持行锁的资产行上执行 ``version = version + 1 RETURNING`` 原子取号。"""
    assert spec.model is not None
    version_col = getattr(spec.model, spec.version_attr)
    values: dict[str, Any] = {spec.version_attr: version_col + 1}
    if hasattr(spec.model, "updated_at"):
        values["updated_at"] = now()
    for key, value in (extra_values or {}).items():
        if hasattr(spec.model, key):
            values[key] = value
    stmt = (
        update(spec.model)
        .where(spec.model.id == int(asset.id))
        .values(**values)
        .returning(version_col)
        .execution_options(synchronize_session=False)
    )
    try:
        new_version = int((await db.execute(stmt)).scalar_one())
    except IntegrityError as exc:
        await db.rollback()
        raise ConflictError("资产并发版本冲突，请刷新后重试") from exc
    set_committed_value(asset, spec.version_attr, new_version)
    for key, value in values.items():
        if key == spec.version_attr:
            continue
        set_committed_value(asset, key, value)
    return new_version


async def _lock_pending_asset_approvals(
    db: AsyncSession,
    *,
    kind: str,
    resource_type: str,
    resource_id: int,
    target_domain_id: int | None = None,
    exclude_approval_id: int | None = None,
) -> list[Any]:
    """R2-P2-04：统一加锁顺序——先按 id 锁定同资源 PENDING 审批行，再写目标资产。

    审批执行路径也是“审批行 → 目标资产”，直办路径提前调用本函数即可保持同一
    顺序，避免 PostgreSQL 40P01。
    """
    from agent_eval.db.session import temporary_bypass_rls
    from agent_eval.models.approval import ApprovalRequest
    from agent_eval.models.enums import ApprovalStatus

    conditions = [
        ApprovalRequest.kind == kind,
        ApprovalRequest.status == ApprovalStatus.PENDING.value,
        ApprovalRequest.resource_type == resource_type,
        ApprovalRequest.resource_id == int(resource_id),
    ]
    if target_domain_id is not None:
        conditions.append(ApprovalRequest.target_domain_id == int(target_domain_id))
    if exclude_approval_id is not None:
        conditions.append(ApprovalRequest.id != int(exclude_approval_id))
    # 跨阶段直办（如 QA 域管理员发布 DEV 资产）调用前尚未设置 app.can_write_domain，
    # 审批表受 FORCE RLS（p_approval_participant）保护，预锁需在受控短作用域 bypass 内执行。
    async with temporary_bypass_rls(db):
        return list(
            (
                await db.execute(
                    select(ApprovalRequest)
                    .where(*conditions)
                    .order_by(ApprovalRequest.id)
                    .with_for_update()
                )
            ).scalars().all()
        )


async def complete_pending_asset_approvals(
    db: AsyncSession,
    *,
    kind: str,
    resource_type: str,
    resource_id: int,
    reviewer: CurrentUser,
    result_resource_id: int | None,
    target_domain_id: int | None = None,
    exclude_approval_id: int | None = None,
) -> list[Any]:
    """持权者直办后自动完结同资源在途审批单（ARCH-009 §2.2 / P1-07）。

    必须与直办写入处于同一事务：调用方负责 ``commit``。通知在事务提交后由
    :func:`notify_completed_asset_approvals` 统一发射，避免脏读。
    """
    from agent_eval.db.session import temporary_bypass_rls
    from agent_eval.models.enums import ApprovalStatus

    async with temporary_bypass_rls(db):
        rows = await _lock_pending_asset_approvals(
            db,
            kind=kind,
            resource_type=resource_type,
            resource_id=resource_id,
            target_domain_id=target_domain_id,
            exclude_approval_id=exclude_approval_id,
        )
        for row in rows:
            row.status = ApprovalStatus.APPROVED.value
            row.reviewer_id = reviewer.id
            row.reviewer_name = reviewer.username
            row.review_comment = "持权者已直接执行，审批单自动完结"
            row.reviewed_at = now()
            row.last_error = None
            if result_resource_id is not None:
                row.result_resource_id = int(result_resource_id)
            write_audit(
                db,
                project_id=row.target_project_id or row.source_project_id,
                domain_id=row.target_domain_id or row.source_domain_id,
                user=reviewer,
                action="approval.approved",
                resource="approval_request",
                resource_id=int(row.id),
                detail={
                    "kind": row.kind,
                    "approval_id": int(row.id),
                    "auto_completed_by_direct_action": True,
                    "result_resource_id": result_resource_id,
                },
            )
        if rows:
            await db.flush()
    return list(rows)


async def notify_completed_asset_approvals(
    rows: list[Any], reviewer: CurrentUser
) -> None:
    """直办自动完结审批单后发送统一 ``approval.approved`` / ``approval.stale`` 通知（非阻塞）。"""
    if not rows:
        return
    from agent_eval.services.approvals.service import ApprovalService

    service = ApprovalService()
    for row in rows:
        outcome = (
            "stale" if str(row.status) == "STALE" else "approved"
        )
        await service._notify_decided(row, reviewer, outcome)


def _is_loopback_url(value: Any) -> bool:
    if not isinstance(value, str) or not value.strip():
        return False
    from urllib.parse import urlparse

    host = (urlparse(value).hostname or "").strip().lower()
    return host in {"127.0.0.1", "localhost", "::1", "0.0.0.0"}


def _is_prompt_spec(spec: AssetSpec) -> bool:
    return spec.resource == "prompt_template"


async def resolve_prompt_domain_publish_target(
    db: AsyncSession,
    source: Any,
    domain_id: int,
) -> tuple[Any | None, Any | None]:
    """解析 Prompt 发布至业务域的现有目标模板，并与直办路径统一 ``forked_from_id`` 血缘。

    与 ``api/v1/prompts.py`` 发布口径一致：
    1. 先按 ``source.forked_from_id`` 解析同域 DOMAIN 父模板（忽略跨项目或跨域父模板）；
    2. 未命中血缘时再回退按同域同 ``code`` 查找。

    返回 ``(existing, lineage_parent)``：命中血缘时 ``existing`` 与 ``lineage_parent`` 为
    同一父模板，此时发布按血缘更新版本，无需 ``overwrite_existing``；否则 ``lineage_parent``
    为 ``None``，仍按同编码冲突规则决定是否需要显式覆盖。
    """
    from agent_eval.models.prompt_template import PromptTemplate

    lineage_parent: Any | None = None
    forked_from_id = getattr(source, "forked_from_id", None)
    if forked_from_id is not None:
        parent = await db.get(PromptTemplate, int(forked_from_id))
        if (
            parent is not None
            and parent.project_id is None
            and parent.domain_id is not None
            and int(parent.domain_id) == int(domain_id)
        ):
            lineage_parent = parent
    if lineage_parent is not None:
        return lineage_parent, lineage_parent
    existing = (
        await db.execute(
            select(PromptTemplate).where(
                PromptTemplate.project_id.is_(None),
                PromptTemplate.domain_id == int(domain_id),
                PromptTemplate.code == str(getattr(source, "code", "")),
            )
        )
    ).scalar_one_or_none()
    return existing, None


async def _latest_prompt_version_row(db: AsyncSession, template: Any) -> Any | None:
    """读取模板 ``current_version`` 对应的 PromptTemplateVersion（跨阶段副本需受控 bypass）。"""
    from agent_eval.db.session import temporary_bypass_rls
    from agent_eval.models.prompt_template import PromptTemplateVersion

    version_no = int(getattr(template, "current_version", 1) or 1)
    stmt = select(PromptTemplateVersion).where(
        PromptTemplateVersion.template_id == int(template.id),
        PromptTemplateVersion.version == version_no,
    )
    row = (await db.execute(stmt)).scalars().first()
    if row is None:
        async with temporary_bypass_rls(db):
            row = (await db.execute(stmt)).scalars().first()
    return row


async def _materialize_prompt_version(
    db: AsyncSession,
    *,
    template: Any,
    version_no: int,
    source_template: Any,
    changelog: str,
    username: str | None,
    project_id: int | None,
    domain_id: int | None,
) -> None:
    """为 ``template`` 写入第 ``version_no`` 版 PromptTemplateVersion（内容取自 ``source_template`` 最新版）。

    P0-10：sync-upstream / promote-platform / publish 产生的 PromptTemplate 必须拥有完整的版本行，
    否则模板 ``current_version`` 与 ``prompt_template_version`` 表脱节，前端与回滚均不可用。
    """
    from agent_eval.models.prompt_template import PromptTemplateVersion

    source_ver = await _latest_prompt_version_row(db, source_template)
    db.add(
        PromptTemplateVersion(
            template_id=int(template.id),
            version=int(version_no),
            content=source_ver.content if source_ver is not None else "",
            variables=copy.deepcopy(source_ver.variables) if source_ver is not None else None,
            changelog=(changelog or "")[:512],
            created_by=username,
            project_id=project_id,
            domain_id=domain_id,
        )
    )


async def _target_has_live_model(
    db: AsyncSession,
    spec: AssetSpec,
    data: dict[str, Any],
    *,
    project_id: int | None,
    domain_id: int | None,
    exclude_id: int | None = None,
) -> bool:
    """目标作用域是否已有同「单活角色」（SIMULATOR / CASE_AUTHOR）的活跃模型。

    与 ``api/v1/models._ensure_single_active`` 口径一致：同一作用域内同一单活角色仅允许一个启用项，
    因此派生 / 发布副本在目标作用域已有同角色活跃模型时默认 ``is_active=False``。
    """
    assert spec.model is not None
    role = data.get("role")
    if role not in _SINGLE_ACTIVE_MODEL_ROLES:
        return False
    stmt = select(spec.model.id).where(  # type: ignore[attr-defined]
        spec.model.role == role,  # type: ignore[attr-defined]
        spec.model.is_active.is_(True),  # type: ignore[attr-defined]
    )
    stmt = stmt.where(spec.model.project_id.is_(None) if project_id is None else spec.model.project_id == project_id)  # type: ignore[attr-defined]
    stmt = stmt.where(spec.model.domain_id.is_(None) if domain_id is None else spec.model.domain_id == domain_id)  # type: ignore[attr-defined]
    if exclude_id is not None:
        stmt = stmt.where(spec.model.id != int(exclude_id))  # type: ignore[attr-defined]
    return (await db.execute(stmt)).scalars().first() is not None


#: 与 api/v1/models._SINGLE_ACTIVE_ROLES 保持一致（避免循环导入，静态副本）
_SINGLE_ACTIVE_MODEL_ROLES: frozenset[str] = frozenset({"CASE_AUTHOR", "SIMULATOR"})


def _invalidate_model_cache_if_needed(spec: AssetSpec) -> None:
    if _is_model_spec(spec):
        from agent_eval.services.llm.registry import invalidate_model_cache

        invalidate_model_cache()


async def _invalidate_asset_cache(
    spec: AssetSpec,
    *,
    project_id: int | None = None,
    domain_id: int | None = None,
    platform: bool = False,
) -> None:
    """协作变更落库后同步清理模型内存快照与 Redis L2 资产缓存。"""
    _invalidate_model_cache_if_needed(spec)
    try:
        await bump_l2_cache_epochs(
            project_id=project_id,
            domain_id=domain_id,
            platform=platform,
        )
    except Exception:
        logger.warning(
            "协作变更后刷新 L2 缓存失败 resource=%s project=%s domain=%s platform=%s",
            spec.resource,
            project_id,
            domain_id,
            platform,
            exc_info=True,
        )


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
    from agent_eval.db.session import temporary_bypass_rls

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
    # P2-01 / ARCH-009 SEC-03：Fork 必须复制源启用状态，但缺密副本不得保持启用；
    # 目标作用域已有同角色活跃模型时再强制停用。
    if hasattr(spec.model, "is_active"):
        data["is_active"] = bool(getattr(source, "is_active", True)) and _has_required_credentials(
            spec, data
        )
    # 目标作用域已有同角色活跃模型时，派生副本默认停用，避免同作用域出现重复活跃注册
    if _is_model_spec(spec) and await _target_has_live_model(db, spec, data, project_id=info.id, domain_id=None):
        data["is_active"] = False
    forked = spec.model(  # type: ignore[call-arg]
        **data,
        project_id=info.id,
        domain_id=None,
        forked_from_id=source.id,
        forked_from_version=_version_of(source, spec),
    )
    setattr(forked, spec.version_attr, 1)
    db.add(forked)
    await db.flush()
    if _is_prompt_spec(spec):
        await _materialize_prompt_version(
            db,
            template=forked,
            version_no=1,
            source_template=source,
            changelog=f"派生自 {_code_of(source, spec)} v{_version_of(source, spec)}",
            username=user.username,
            project_id=info.id,
            domain_id=None,
        )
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
    await _invalidate_asset_cache(spec, project_id=info.id, platform=False)
    return forked


async def asset_impact(db: AsyncSession, spec: AssetSpec, asset_id: int) -> dict[str, Any]:
    """跨阶段影响面预检：统计同业务域 DEV / QA 活跃用例中对资产的引用数（含 QA_GOLDEN）。

    按资源类型补齐真实引用：``model_config`` 扫 ``TestCase.judge_model_ids``；
    ``prompt_template`` 扫 ``simulator_template_id`` / ``judge_template_id``；
    ``data_source`` 扫引用它的 ``Capability``（``source_id`` / ``source_code``）再映射到用例取数计划。
    """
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
    reference_conditions = [or_text(code)]
    reference_conditions.extend(await _typed_reference_conditions(db, spec, asset, code))
    from sqlalchemy import or_

    conditions = [
        TestCase.deleted_at.is_(None),
        TestCase.status != "DRAFT",
        or_(*reference_conditions),
    ]

    async def _count(stage: str, golden_only: bool = False) -> int:
        stmt = select(func.count()).select_from(TestCase).where(*conditions, TestCase.project_id.in_(pid_by_stage.get(stage, [])))
        if golden_only:
            stmt = stmt.where(TestCase.case_tier == "QA_GOLDEN")
        return int((await db.execute(stmt)).scalar_one() or 0)

    # 跨全阶段统计必须在受控 bypass 中进行（当前项目 RLS 看不到对端阶段用例）
    from agent_eval.db.session import temporary_bypass_rls

    async with temporary_bypass_rls(db):
        dev = await _count("DEV")
        qa = await _count("QA")
        golden = await _count("QA", golden_only=True)
        env_count = 0
        if spec.resource == "telemetry_provider":
            from agent_eval.models.environment import Environment

            env_stmt = select(func.count()).select_from(Environment).where(
                Environment.telemetry_provider_id == int(asset.id)
            )
            if hasattr(Environment, "is_archived"):
                env_stmt = env_stmt.where(Environment.is_archived.is_(False))
            env_count = int((await db.execute(env_stmt)).scalar_one() or 0)
    return {
        "total": dev + qa,
        "dev_cases": dev,
        "qa_cases": qa,
        "qa_golden_cases": golden,
        "env_count": env_count,
    }


def or_text(code: str):
    """用例对资产的引用条件：取数计划 / 答案契约 / 规则 / Prompt 引用的 JSON 文本包含资产编码。"""
    from sqlalchemy import or_

    return or_(
        cast(TestCase.plan_spec, String).like(f'%"{code}"%'),
        cast(TestCase.answer_envelope, String).like(f'%"{code}"%'),
        cast(TestCase.expected_rules, String).like(f'%"{code}"%'),
        cast(TestCase.prompt_overrides, String).like(f'%"{code}"%'),
    )


async def _typed_reference_conditions(db: AsyncSession, spec: AssetSpec, asset: Any, code: str) -> list[Any]:
    """按资源类型补齐的真实引用条件（与 ``or_text`` 取并集）。"""
    from sqlalchemy import false, or_

    resource = spec.resource
    asset_id = int(asset.id)
    if resource == "model_config":
        # ANTI-P2-01：judge_model_ids 在 PG 中为 JSON，先转 JSONB 再用 @> 精确匹配整数 ID，
        # 避免 like('%"1"%') 误把 10/21 当作 1。
        from sqlalchemy.dialects.postgresql import JSONB

        return [cast(TestCase.judge_model_ids, JSONB).contains([asset_id])]
    if resource == "prompt_template":
        return [
            or_(
                TestCase.simulator_template_id == asset_id,
                TestCase.judge_template_id == asset_id,
            )
        ]
    if resource == "telemetry_provider":
        from agent_eval.db.session import temporary_bypass_rls
        from agent_eval.models.environment import Environment

        async with temporary_bypass_rls(db):
            env_ids = (
                await db.execute(
                    select(Environment.id).where(
                        Environment.telemetry_provider_id == asset_id
                    )
                )
            ).scalars().all()
        if not env_ids:
            return [false()]
        return [TestCase.environment_id.in_([int(item) for item in env_ids])]
    if resource == "data_source":
        from agent_eval.models.capability import Capability

        cap_keys = (
            await db.execute(
                select(Capability.key).where(
                    or_(Capability.source_id == asset_id, Capability.source_code == code)
                )
            )
        ).scalars().all()
        if not cap_keys:
            return [false()]
        return [or_text(str(key)) for key in cap_keys]
    if resource == "capability":
        # 用例取数计划以 capability key 引用；补充 lookup_queries 文本匹配
        return [cast(TestCase.plan_spec, String).like(f"%{code}%")]
    return []


async def _resolve_bound_data_source_code(db: AsyncSession, source: Any) -> str | None:
    """解析 Capability 当前绑定的 DataSource.code（跨阶段副本需受控 bypass 才可见）。"""
    from agent_eval.db.session import temporary_bypass_rls
    from agent_eval.models.capability import DataSource

    bound_id = getattr(source, "source_id", None)
    if not bound_id:
        return None
    ds = await db.get(DataSource, int(bound_id))
    if ds is None:
        async with temporary_bypass_rls(db):
            ds = await db.get(DataSource, int(bound_id))
    return str(ds.code) if ds is not None else None


async def publish_asset_to_domain(
    db: AsyncSession,
    spec: AssetSpec,
    asset_id: int,
    user: CurrentUser,
    *,
    overwrite: bool = False,
    credential_patch: dict[str, Any] | None = None,
    confirm_no_auth: bool = False,
    complete_pending: bool = True,
    current_approval_id: int | None = None,
    commit: bool = True,
) -> Any:
    """把本阶段私有资产发布为业务域共享标准（版本递增，不覆写历史）。

    ARCH-009 SEC-03：覆盖更新已有域共享资产时**必须保留目标既有密文**，
    仅当调用方显式传入 ``credential_patch`` 时才覆盖；首次新建缺密模型 /
    外部底座默认 ``is_active=False``，避免把不可用配置暴露进任务下拉框。

    AUDIT-011：``commit=False`` 时仅 ``flush`` 不提前提交，供审批路径把资产写入与
    ``approval_request.status = APPROVED`` 放在 ``ApprovalService.approve`` 的同一事务内。
    """
    _bind_specs()
    info = _require_project_context()
    source = await _load_publish_source(db, spec, asset_id, user, int(info.domain_id))
    if source.project_id is None:
        raise AppError(f"仅本阶段私有{spec.label}可发布至业务域共享", code="INVALID_PUBLISH_SOURCE", status_code=400)
    target_scope = await resolve_scope_target(db, "DOMAIN", user)
    if complete_pending:
        # R2-P2-04：先锁审批行，再写目标资产，统一与审批执行路径的加锁顺序。
        await _lock_pending_asset_approvals(
            db,
            kind="ASSET_PUBLISH",
            resource_type=spec.resource,
            resource_id=int(source.id),
            target_domain_id=int(info.domain_id),
            exclude_approval_id=current_approval_id,
        )
    # R2-A16：源资产与目标资产均使用 FOR UPDATE + populate_existing 读取最新版本，
    # 并在目标行上原子递增版本号；并发唯一冲突统一映射为 409。
    source = await lock_asset_row(db, spec, int(source.id), allow_bypass=True)
    assert source is not None
    if source.project_id is None:
        raise AppError(f"仅本阶段私有{spec.label}可发布至业务域共享", code="INVALID_PUBLISH_SOURCE", status_code=400)
    code = _code_of(source, spec)
    prompt_lineage_parent: Any | None = None
    if _is_prompt_spec(spec):
        existing, prompt_lineage_parent = await resolve_prompt_domain_publish_target(
            db, source, int(info.domain_id)
        )
    else:
        existing = (
            await db.execute(
                select(spec.model).where(
                    spec.model.project_id.is_(None),  # type: ignore[attr-defined]
                    spec.model.domain_id == info.domain_id,  # type: ignore[attr-defined]
                    getattr(spec.model, spec.code_attr) == code,
                )
            )
        ).scalar_one_or_none()
    if existing is not None:
        existing = await lock_asset_row(
            db, spec, int(existing.id), allow_bypass=True, required=False
        )
        if existing is None:
            raise ConflictError(f"业务域共享{spec.label}并发变更，请刷新后重试")
    prompt_no_change = False
    if existing is not None and _is_prompt_spec(spec):
        # P2-10：同编码已有业务域 Prompt 的 template_type 不可被覆盖发布静默改写，
        # 否则既有引用方解析到错误类型；类型不一致必须显式 Fork 新编码。
        source_template_type = str(getattr(source, "template_type", "") or "").upper()
        existing_template_type = str(getattr(existing, "template_type", "") or "").upper()
        if (
            source_template_type
            and existing_template_type
            and source_template_type != existing_template_type
        ):
            raise ConflictError(
                "业务域已存在同编码但模板类型不同的共享 Prompt"
                f"（目标类型 {existing_template_type}，源类型 {source_template_type}），"
                "请 Fork 新编码后发布"
            )
    if existing is not None and _is_prompt_spec(spec):
        # R3-A07：Prompt 审批发布与直发统一口径——最新版本内容一致时幂等跳过，
        # 不递增版本 / 不复制 name/description / 不写冗余审计与事件。
        source_ver = await _latest_prompt_version_row(db, source)
        target_ver = await _latest_prompt_version_row(db, existing)
        prompt_no_change = (
            source_ver is not None
            and target_ver is not None
            and source_ver.content == target_ver.content
            and getattr(existing, "deprecated_at", None) is None
            and bool(getattr(existing, "is_active", True))
        )
    # A2-01：与 api/v1/prompts.py 直办发布同口径——目标为同域血缘父模板时不要求
    # overwrite_existing（改名/内容变更 fork 回写父模板版本）；非血缘同编码目标仍需显式覆盖。
    if (
        existing is not None
        and not overwrite
        and not (_is_prompt_spec(spec) and prompt_lineage_parent is not None)
    ):
        raise ConflictError(f"业务域已存在同编码共享{spec.label}，请显式 overwrite_existing=true 后发布新版本")
    data = _copy_columns(source)
    # R2-P2-01：is_active 由目标作用域凭据状态决定，复制源后再显式剔除。
    data.pop("is_active", None)
    _apply_secret_strip(data, spec)
    if existing is not None and _is_prompt_spec(spec):
        # 已有共享 Prompt 不覆盖目标名称/描述/编码/模板类型，版本号由原子递增维护；
        # 改名 fork 按血缘回写父模板时也不得把父模板改名为 fork 编码。
        for field in (
            "code",
            "name",
            "description",
            "current_version",
            "template_type",
        ):
            data.pop(field, None)
    # ARCH-009 SEC-03：覆盖更新保留目标既有密文（密文字节级不变）
    if existing is not None:
        for field in spec.secret_fields:
            existing_value = getattr(existing, field, None)
            if existing_value not in (None, "", {}, []):
                data[field] = existing_value
    provided_credentials = _apply_credential_patch(data, spec, credential_patch)
    if spec.resource == "capability" and not data.get("source_code") and getattr(source, "source_id", None):
        # P0-09：发布入域的 Capability 仅凭 source_code 跨阶段路由，清空私有 STAGE source_id
        bound_code = await _resolve_bound_data_source_code(db, source)
        if bound_code:
            data["source_code"] = bound_code
            data["source_id"] = None
    async with scope_write_context(db, target_scope):
        try:
            if existing is None:
                # ARCH-009 §5.1：首次新建缺密模型 / 底座默认停用，待补密后启用。
                # source_active 仅作为“源本身可用”的前提，绝不直接复制源 is_active。
                source_active = bool(getattr(source, "is_active", True))
                if not _has_required_credentials(spec, data):
                    source_active = bool(
                        spec.resource == "telemetry_provider" and confirm_no_auth
                    )
                if _is_model_spec(spec) and await _target_has_live_model(
                    db, spec, data, project_id=None, domain_id=info.domain_id
                ):
                    source_active = False
                if hasattr(spec.model, "is_active"):
                    data["is_active"] = source_active
                target = spec.model(**data, project_id=None, domain_id=info.domain_id)  # type: ignore[call-arg]
                setattr(target, spec.version_attr, 1)
                target.forked_from_id = source.forked_from_id or source.id  # type: ignore[attr-defined]
                db.add(target)
                # 先 flush 拿到 target.id，再写本地派生基线与审计（避免引用未生成的标识符）
                await _flush_or_conflict(db, message=f"业务域共享{spec.label}并发创建冲突，请刷新后重试")
                action = "created"
            elif prompt_no_change:
                target = existing
                action = "skipped"
            else:
                target = existing
                # 覆盖更新必须保留目标既有 is_active / 密文；data 已不含 is_active。
                # AUDIT-012：仅审批人实际补入有效凭据（或底座显式 confirm_no_auth）且目标最终
                # 满足所需凭据时才允许重新启用；占位符 / 无关 patch 不得绕过「缺密强制停用」。
                for key, value in data.items():
                    setattr(target, key, value)
                no_auth_confirmed = spec.resource == "telemetry_provider" and confirm_no_auth
                if (
                    (provided_credentials or no_auth_confirmed)
                    and _has_required_credentials(spec, data)
                    and hasattr(target, "is_active")
                ):
                    target.is_active = True
                if getattr(source, "deprecated_at", None) is None:
                    # 覆盖发布未废弃的新版本时解除目标原有的下线停用标记，避免后续补密启用后仍无法解析
                    clear_deprecated_if_reactivated(target, is_active=True)
                await bump_asset_version_atomic(
                    db, spec, target, extra_values={"updated_by": user.username}
                )
                action = "version_added"
            if _is_prompt_spec(spec) and action != "skipped":
                await _materialize_prompt_version(
                    db,
                    template=target,
                    version_no=_version_of(target, spec),
                    source_template=source,
                    changelog=f"发布自 {_code_of(source, spec)} v{_version_of(source, spec)}",
                    username=user.username,
                    project_id=None,
                    domain_id=info.domain_id,
                )
            # 本地派生基线对齐到最新域版本，消除「上游已更新」遮蔽（源副本可能在对端阶段，需受控 bypass）
            from agent_eval.db.session import temporary_bypass_rls

            async with temporary_bypass_rls(db):
                local_row = await db.get(spec.model, int(source.id))  # type: ignore[arg-type]
                if local_row is not None:
                    local_row.forked_from_id = target.id  # type: ignore[attr-defined]
                    local_row.forked_from_version = _version_of(target, spec)  # type: ignore[attr-defined]
                    await _flush_or_conflict(db)
            if action != "skipped":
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
            completed: list[Any] = []
            if complete_pending:
                completed = await complete_pending_asset_approvals(
                    db,
                    kind="ASSET_PUBLISH",
                    resource_type=spec.resource,
                    resource_id=int(source.id),
                    reviewer=user,
                    result_resource_id=int(target.id),
                    target_domain_id=int(info.domain_id),
                    exclude_approval_id=current_approval_id,
                )
            await _flush_or_conflict(db)
            event_info = _domain_publish_event_info(
                spec,
                action=action,
                target=target,
                source=source,
                info=info,
                code=_code_of(target, spec),
            )
            if commit:
                await _commit_with_deadlock_guard(
                    db, message=f"业务域共享{spec.label}发布冲突，请刷新后重试"
                )
                await db.refresh(target)
        except IntegrityError as exc:
            await db.rollback()
            raise ConflictError(
                f"业务域共享{spec.label}发布冲突，请刷新后重试"
            ) from exc
    await notify_completed_asset_approvals(completed, user)
    if not commit:
        # 审批路径：资产变更随审批单终态在同一事务提交，由 ApprovalService 在提交后
        # 统一发通知并刷新缓存；把事件元信息挂到目标对象交给 Handler 转交。
        if action != "skipped":
            target._domain_publish_event_info = event_info  # type: ignore[attr-defined]
        _invalidate_model_cache_if_needed(spec)
        return target
    await _invalidate_asset_cache(spec, domain_id=int(info.domain_id), platform=False)
    if action != "skipped":
        try:
            await emit_domain_publish_event(event_info, actor=user)
        except Exception:
            logger.exception("L2 资产发布通知埋点异常（已忽略）")
    return target


def _domain_publish_event_info(
    spec: AssetSpec,
    *,
    action: str,
    target: Any,
    source: Any,
    info: Any,
    code: str,
) -> dict[str, Any]:
    """构造 L2 共享资产发布通知的幂等元信息（直发与审批路径共用）。"""
    event_type = (
        "prompt.publish_domain"
        if spec.resource == "prompt_template"
        else (
            "asset.domain_created"
            if action == "created"
            else "asset.domain_updated"
        )
    )
    target_version = _version_of(target, spec)
    domain_id = int(info.domain_id)
    uid_seed = (
        f"{event_type}:{domain_id}:{spec.resource}:{int(target.id)}:v{target_version}"
    )
    event_uid = "evt_ap_" + hashlib.sha256(uid_seed.encode("utf-8")).hexdigest()[:48]
    return {
        "event_type": event_type,
        "action": action,
        "resource_type": spec.resource,
        "label": spec.label,
        "project_id": int(info.id),
        "domain_id": domain_id,
        "target_id": int(target.id),
        "target_version": target_version,
        "source_id": int(source.id),
        "code": code,
        "event_uid": event_uid,
    }


async def emit_domain_publish_event(
    event_info: dict[str, Any], *, actor: Any | None = None
) -> int | None:
    """发射 L2 共享资产发布通知（确定性 event_uid 幂等，直发 / 审批不重复）。"""
    from agent_eval.services.notifications.emitter import emit_notification_event

    event_type = str(event_info.get("event_type") or "")
    action = str(event_info.get("action") or "")
    if event_type == "prompt.publish_domain":
        title = "业务域共享 Prompt 已更新"
    elif action == "created":
        title = "业务域共享资产新建"
    else:
        title = "业务域共享资产变更"
    actor_name = getattr(actor, "username", None) or "system"
    return await emit_notification_event(
        event_type,
        project_id=event_info.get("project_id"),
        domain_id=event_info.get("domain_id"),
        actor=actor,
        resource_type=event_info.get("resource_type"),
        resource_id=event_info.get("target_id"),
        title=title,
        message=(
            f"{actor_name} 发布了业务域共享 {event_info.get('label')} "
            f"{event_info.get('code')}"
        ),
        payload={
            "action": action,
            "source_id": event_info.get("source_id"),
            "target_version": event_info.get("target_version"),
        },
        event_uid=str(event_info.get("event_uid") or "") or None,
    )


def _strip_mask_placeholders(value: Any) -> Any:
    """B-05：剔除 ``***`` 脱敏占位符，仅保留可安全合并的上游业务参数。"""
    if isinstance(value, dict):
        cleaned: dict[str, Any] = {}
        for key, item in value.items():
            if item == "***":
                continue
            cleaned[str(key)] = _strip_mask_placeholders(item)
        return cleaned
    if isinstance(value, list):
        return [
            _strip_mask_placeholders(item)
            for item in value
            if item != "***"
        ]
    if isinstance(value, str) and value == "***":
        return None
    return copy.deepcopy(value)


async def sync_upstream_asset(db: AsyncSession, spec: AssetSpec, asset_id: int, user: CurrentUser) -> dict[str, Any]:
    """吸收上游 DOMAIN 最新版：覆写本地内容字段，保留本地作用域 / 版本递增 / 密钥不复制。"""
    _bind_specs()
    info = _require_project_context()
    asset = await _load_visible(db, spec, asset_id)
    if asset.project_id is None or asset.forked_from_id is None:  # type: ignore[attr-defined]
        raise AppError("仅派生自业务域标准的阶段私有资产可以吸收上游更新", code="INVALID_SYNC_SOURCE", status_code=400)
    # R2-A16：本地派生副本与上游均按 FOR UPDATE + populate_existing 读取最新状态，
    # 本地版本号用原子递增避免并发 sync/publish 丢版本。
    asset = await lock_asset_row(db, spec, int(asset.id), allow_bypass=False)
    assert asset is not None
    if asset.project_id is None or asset.forked_from_id is None:  # type: ignore[attr-defined]
        raise AppError("仅派生自业务域标准的阶段私有资产可以吸收上游更新", code="INVALID_SYNC_SOURCE", status_code=400)
    upstream = await lock_asset_row(
        db, spec, int(asset.forked_from_id), allow_bypass=True, required=False  # type: ignore[attr-defined]
    )
    if upstream is None:
        raise NotFoundError("上游资产已不存在")
    if _version_of(upstream, spec) <= int(asset.forked_from_version or 0):  # type: ignore[attr-defined]
        raise ConflictError("本地已是上游最新版本，无需吸收")
    data = _copy_columns(upstream)
    _apply_secret_strip(data, spec)
    changed: list[str] = []
    secret_fields = set(spec.secret_fields)
    local_extra = getattr(asset, "extra_params", None)
    for key, value in data.items():
        if key in (spec.code_attr, "is_active", spec.version_attr):
            # 版本号由下方显式递增，绝不被上游版本号覆盖
            continue
        if key in secret_fields:
            # B-05：所有 secret_fields（api_key_encrypted / auth_config / endpoint_url 等）
            # 一律跳过，绝不覆盖或清空本地已配置的密钥与数据源端点。
            continue
        if key == "extra_params":
            upstream_extra = _strip_mask_placeholders(value)
            if isinstance(local_extra, dict):
                merged_extra = copy.deepcopy(local_extra)
                if isinstance(upstream_extra, dict):
                    for extra_key, extra_value in upstream_extra.items():
                        existing_value = merged_extra.get(extra_key)
                        if existing_value not in (None, "", {}, []):
                            # 本地已有非空配置键保留，仅补充本地缺失 / 空值键。
                            continue
                        merged_extra[extra_key] = extra_value
                value = merged_extra
            elif local_extra not in (None, "", {}, []):
                # 本地 extra_params 为非 dict 非空配置时保留本地原值。
                continue
            elif isinstance(upstream_extra, dict):
                value = upstream_extra
            else:
                continue
        if getattr(asset, key, None) != value:
            setattr(asset, key, value)
            changed.append(key)
    new_version = await bump_asset_version_atomic(
        db, spec, asset, extra_values={"updated_by": user.username}
    )
    asset.forked_from_version = _version_of(upstream, spec)  # type: ignore[attr-defined]
    if _is_prompt_spec(spec):
        # P0-10：吸收上游必须读取上游最新 PromptTemplateVersion 并为本地模板写入新版本行
        await _materialize_prompt_version(
            db,
            template=asset,
            version_no=new_version,
            source_template=upstream,
            changelog=f"吸收上游 {_code_of(upstream, spec)} v{_version_of(upstream, spec)}",
            username=user.username,
            project_id=info.id,
            domain_id=None,
        )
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
    await _commit_with_deadlock_guard(
        db, message=f"{spec.label}同步上游并发冲突，请刷新后重试"
    )
    await db.refresh(asset)
    await _invalidate_asset_cache(spec, project_id=info.id, platform=False)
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
        if hasattr(asset, "is_active"):
            # Caliber 等无 is_active 列的资产仅以 deprecated_at 表达软废弃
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
    await _invalidate_asset_cache(
        spec,
        project_id=getattr(asset, "project_id", None),
        domain_id=getattr(asset, "domain_id", None),
        platform=(getattr(asset, "project_id", None) is None and getattr(asset, "domain_id", None) is None),
    )
    return asset


async def promote_to_platform(
    db: AsyncSession,
    spec: AssetSpec,
    asset_id: int,
    user: CurrentUser,
    *,
    credential_patch: dict[str, Any] | None = None,
    confirm_no_auth: bool = False,
    complete_pending: bool = True,
    current_approval_id: int | None = None,
    commit: bool = True,
) -> dict[str, Any]:
    """DOMAIN → PLATFORM 跨域提升：仅 ``SYSTEM_ADMIN`` 可直办（非管理员 403）。

    其他域维护者应通过 ``/api/v1/approvals`` 提交 ``ASSET_PROMOTE_PLATFORM``。
    AUDIT-011：``commit=False`` 时仅 ``flush``，供审批路径与审批单终态同事务提交。
    """
    _bind_specs()
    asset = await _load_visible(db, spec, asset_id)
    if asset.domain_id is None:
        raise AppError("仅业务域共享资产可以提升为平台共享资产", code="INVALID_PROMOTE_SOURCE", status_code=400)
    if not is_platform_admin(user):
        raise ForbiddenError(
            "仅系统管理员可以直接提升至平台；域维护者请通过审批中心提交 ASSET_PROMOTE_PLATFORM"
        )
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
    # R2-P2-01：平台提升同样不复制源 is_active，由目标作用域凭据状态决定。
    data.pop("is_active", None)
    _apply_secret_strip(data, spec)
    _apply_credential_patch(data, spec, credential_patch)
    source_active = bool(getattr(asset, "is_active", True))
    if not _has_required_credentials(spec, data):
        source_active = bool(
            spec.resource == "telemetry_provider" and confirm_no_auth
        )
    if _is_model_spec(spec) and await _target_has_live_model(
        db, spec, data, project_id=None, domain_id=None
    ):
        source_active = False
    if hasattr(spec.model, "is_active"):
        data["is_active"] = source_active
    if complete_pending:
        # R2-P2-04 / R3-A05：先锁审批行，再写平台资产；ASSET_PROMOTE_PLATFORM 审批行
        # 在常规会话 RLS 下不可见（target_scope=PLATFORM / source_domain_id 分支），
        # 预锁必须置于受控 bypass 内，确保与 ApprovalService.approve 统一锁序。
        from agent_eval.db.session import temporary_bypass_rls

        async with temporary_bypass_rls(db):
            await _lock_pending_asset_approvals(
                db,
                kind="ASSET_PROMOTE_PLATFORM",
                resource_type=spec.resource,
                resource_id=int(asset.id),
                exclude_approval_id=current_approval_id,
            )
    async with scope_write_context(db, ScopeTarget(scope="PLATFORM", project_id=None, domain_id=None, requires_bypass=True)):
        target = spec.model(**data, project_id=None, domain_id=None)  # type: ignore[call-arg]
        setattr(target, spec.version_attr, 1)
        target.forked_from_id = asset.id  # type: ignore[attr-defined]
        target.forked_from_version = _version_of(asset, spec)  # type: ignore[attr-defined]
        db.add(target)
        await db.flush()
        if _is_prompt_spec(spec):
            # P0-10：提升为 PLATFORM 的模板同步写入 v1 PromptTemplateVersion
            await _materialize_prompt_version(
                db,
                template=target,
                version_no=1,
                source_template=asset,
                changelog=f"提升自 {_code_of(asset, spec)} v{_version_of(asset, spec)}",
                username=user.username,
                project_id=None,
                domain_id=None,
            )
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
        completed: list[Any] = []
        if complete_pending:
            completed = await complete_pending_asset_approvals(
                db,
                kind="ASSET_PROMOTE_PLATFORM",
                resource_type=spec.resource,
                resource_id=int(asset.id),
                reviewer=user,
                result_resource_id=int(target.id),
                exclude_approval_id=current_approval_id,
            )
        await db.flush()
        if commit:
            await _commit_with_deadlock_guard(db)
        await db.refresh(target)
    await notify_completed_asset_approvals(completed, user)
    if commit:
        await _invalidate_asset_cache(spec, platform=True)
    else:
        _invalidate_model_cache_if_needed(spec)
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
