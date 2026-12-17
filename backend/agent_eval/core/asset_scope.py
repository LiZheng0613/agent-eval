"""L2 三级共享资产作用域解析与应用。

作用域语义（三者互斥）：

- ``PLATFORM``：``project_id``/``domain_id`` 均为空，全平台共享；
- ``DOMAIN``：``project_id`` 为空、``domain_id`` 非空，同一业务域内共享；
- ``STAGE``：``project_id`` 非空、``domain_id`` 为空，仅当前阶段空间可见。

写入权限：

- ``PLATFORM``：仅平台管理员（进入 bypass 上下文以绕过 L2 写策略）；
- ``DOMAIN``：平台管理员或同业务域 QA 项目的 ``PROJECT_OWNER`` /
  ``PROJECT_MAINTAINER``；
- ``STAGE``：沿用模块写权限（由路由依赖 ``require_module_access`` 保证）。
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import date, datetime
from datetime import time as dt_time
from typing import Any, Literal

from sqlalchemy import ColumnElement, Date, DateTime, Time, and_, case, false, func, or_, select
from sqlalchemy import inspect as sa_inspect
from sqlalchemy.ext.asyncio import AsyncSession

from agent_eval.core.cache import read_cache
from agent_eval.core.config import settings
from agent_eval.core.context import CurrentUser, current_project_var
from agent_eval.core.exceptions import AppError, ForbiddenError, ValidationError
from agent_eval.db.session import temporary_bypass_rls
from agent_eval.models.user import SysPermission, SysRole, sys_role_permission
from agent_eval.models.workspace import AgentDomain, DomainMember, Project, ProjectMember

AssetScope = Literal["STAGE", "DOMAIN", "PLATFORM"]
VALID_SCOPES: frozenset[str] = frozenset({"STAGE", "DOMAIN", "PLATFORM"})

#: 严禁写入缓存的明文字段（加密字段以 ``_encrypted`` 后缀保留密文）。
_FORBIDDEN_CACHE_FIELDS: frozenset[str] = frozenset(
    {"api_key", "password", "secret", "private_key", "basic_auth", "mtls"}
)


def _asset_kind(model: type) -> str:
    name = getattr(model, "__name__", "asset")
    return {
        "ModelConfig": "model_config",
        "PromptTemplate": "prompt_template",
        "Caliber": "caliber",
        "Capability": "capability",
        "DataSource": "data_source",
        "TelemetryProvider": "telemetry_provider",
    }.get(name, name.lower())


def _asset_to_dict(asset: Any) -> dict[str, Any]:
    """把 ORM 资产序列化为纯标量/密文 JSON（不含关联关系与明文字段）。"""
    mapper = sa_inspect(type(asset))
    data: dict[str, Any] = {}
    for column in mapper.columns:
        key = str(column.key)
        if key in _FORBIDDEN_CACHE_FIELDS:
            continue
        try:
            value = getattr(asset, key)
        except Exception:
            continue
        if value is None or isinstance(value, (str, int, float, bool)):
            data[key] = value
        elif isinstance(value, (datetime, date, dt_time)):
            data[key] = value.isoformat()
        elif isinstance(value, (dict, list)):
            data[key] = value
    return data


def _asset_from_dict[T](
    model: type[T],
    data: Any,
    *,
    project_id: int | None,
    domain_id: int | None,
) -> T | None:
    """由缓存标量字典重构只读 ORM 实体（保持类型契约，不触发懒加载）。"""
    if not isinstance(data, dict):
        return None
    mapper = sa_inspect(model)
    columns = {str(column.key): column for column in mapper.columns}
    # SEC-01 二次防线：缓存载荷作用域必须与本次解析目标一致，防止 Key 污染串租户。
    # PLATFORM 资产（project_id/domain_id 均为空）对任意租户可见，允许从租户 Key 命中。
    cached_pid = data.get("project_id")
    cached_did = data.get("domain_id")
    if "project_id" in columns and cached_pid is not None and cached_pid != project_id:
        return None
    if "domain_id" in columns and cached_did is not None and cached_did != domain_id:
        return None
    values: dict[str, Any] = {}
    for key, column in columns.items():
        if key not in data:
            continue
        value = data[key]
        if isinstance(value, str) and isinstance(column.type, (DateTime, Date, Time)):
            try:
                value = datetime.fromisoformat(value)
            except ValueError:
                continue
        values[key] = value
    try:
        return model(**values)  # type: ignore[call-arg]
    except Exception:
        return None


def _l2_cacheable(project_id: int | None, domain_id: int | None) -> bool:
    """业务缓存 Key 必须带租户维度（p_ 或 d_），平台裸查询不缓存。"""
    return bool(settings.cache_enabled) and (
        project_id is not None or domain_id is not None
    )


async def _l2_epoch_token(project_id: int | None, domain_id: int | None) -> str:
    ea_plat = await read_cache.get_epoch("l2", "platform")
    ea_dom = await read_cache.get_epoch("l2_d", domain_id or 0)
    ea_prj = await read_cache.get_epoch("l2_p", project_id or 0)
    return f"{ea_plat}.{ea_dom}.{ea_prj}"


def _l2_cache_key(
    model: type,
    *,
    project_id: int | None,
    domain_id: int | None,
    active_only: bool,
    epochs: str,
    tail: str,
) -> str:
    return (
        f"cache:l2:{_asset_kind(model)}:p{project_id or 0}:d{domain_id or 0}"
        f":a{int(active_only)}:v{epochs}:{tail}"
    )


async def bump_l2_cache_epochs(
    *,
    project_id: int | None = None,
    domain_id: int | None = None,
    platform: bool = True,
) -> None:
    """L2 资产写后精确失效：项目/域 Epoch + 平台 Epoch（保证跨项目平台资产一致）。"""
    if project_id is not None:
        await read_cache.bump_epoch("l2_p", project_id)
    if domain_id is not None:
        await read_cache.bump_epoch("l2_d", domain_id)
    if platform:
        await read_cache.bump_epoch("l2", "platform")


async def invalidate_current_l2_cache() -> None:
    """按当前请求上下文（项目 + 域 + 平台）做 O(1) 失效。"""
    info = current_project_var.get()
    await bump_l2_cache_epochs(
        project_id=info.id if info is not None else None,
        domain_id=info.domain_id if info is not None else None,
        platform=True,
    )


@dataclass(frozen=True, slots=True)
class ScopeTarget:
    """一次写入要落到的具体作用域。"""

    scope: str
    project_id: int | None
    domain_id: int | None
    requires_bypass: bool = False

    def apply[T](self, asset: T) -> T:
        asset.project_id = self.project_id  # type: ignore[attr-defined]
        asset.domain_id = self.domain_id  # type: ignore[attr-defined]
        return asset


def normalize_scope(scope: str | None) -> str:
    value = (scope or "STAGE").strip().upper()
    if value not in VALID_SCOPES:
        raise ValidationError("资产作用域只能是 STAGE / DOMAIN / PLATFORM")
    return value


@asynccontextmanager
async def scope_write_context(
    db: AsyncSession, target: ScopeTarget
) -> AsyncIterator[None]:
    """按目标作用域包裹一次落库：PLATFORM 写入使用短作用域 bypass 并立即复位。"""
    if target.requires_bypass:
        async with temporary_bypass_rls(db):
            yield
        return
    yield


_QA_MAINTENANCE_PERMS: frozenset[str] = frozenset(
    {"env:manage_shared", "capability:write", "caliber:write"}
)


async def _role_permission_codes(db: AsyncSession, role_id: int, role_code: str) -> frozenset[str]:
    """角色权限码：严格以 ``sys_role_permission`` 为准（AUDIT-007：空集不回退代码默认权限）。"""
    del role_code
    codes = (
        await db.execute(
            select(SysPermission.code)
            .join(sys_role_permission, sys_role_permission.c.permission_id == SysPermission.id)
            .where(sys_role_permission.c.role_id == role_id)
        )
    ).scalars().all()
    return frozenset(codes)


async def can_manage_domain_assets(
    db: AsyncSession, user: CurrentUser, domain_id: int
) -> bool:
    """DOMAIN 资产写权限（ARCH-001 §3.3，typing 快照缓存 60s）。

    满足任一即可：
    1. 平台管理员（非 PAT）；
    2. 在该业务域持有 ``domain:asset_write`` 的活跃 ``DomainMember``（含自定义域角色）；
    3. 在该域 QA 阶段项目持有「QA 维护权限集合」的活跃项目角色
       （``env:manage_shared`` + ``capability:write`` + ``caliber:write``，内置 OWNER/MAINTAINER 及
       等价自定义角色均满足）。
    """
    from agent_eval.core.authz import is_platform_admin
    from agent_eval.core.project_scope import _scope_allows

    if user.is_pat:
        # R2-A05：仅超管全局令牌可按 domain:asset_write scope 维护域共享资产；
        # PROJECT / USER 令牌始终保持禁止。
        return bool(
            user.is_global_admin_token
            and user.token_scopes is not None
            and _scope_allows(user.token_scopes, "domain:asset_write")
        )
    if is_platform_admin(user):
        return True
    if not settings.cache_enabled:
        return await _compute_can_manage_domain_assets(db, user, domain_id)
    eu = await read_cache.get_epoch("u", user.id)
    ed = await read_cache.get_epoch("d", domain_id)
    er = await read_cache.get_epoch("roles", "global")
    key = (
        f"cache:authz:u{user.id}:d{domain_id}:v{eu}.{ed}.{er}:domain_asset_write"
    )
    cached = await read_cache.get_json(key, domain="authz")
    if isinstance(cached, bool):
        return cached
    value = await _compute_can_manage_domain_assets(db, user, domain_id)
    await read_cache.set_json(
        key, value, ttl=settings.cache_authz_ttl_seconds
    )
    return value


async def _compute_can_manage_domain_assets(
    db: AsyncSession, user: CurrentUser, domain_id: int
) -> bool:
    from agent_eval.core.authz import is_platform_admin
    from agent_eval.core.project_scope import _scope_allows

    if user.is_pat:
        return bool(
            user.is_global_admin_token
            and user.token_scopes is not None
            and _scope_allows(user.token_scopes, "domain:asset_write")
        )
    if is_platform_admin(user):
        return True

    membership = (
        await db.execute(
            select(SysRole.id, SysRole.code, SysRole.status)
            .join(DomainMember, DomainMember.role_id == SysRole.id)
            .where(
                DomainMember.domain_id == domain_id,
                DomainMember.user_id == user.id,
                SysRole.scope == "DOMAIN",
            )
        )
    ).first()
    if membership is not None and membership[2] == "ACTIVE":
        domain_perms = await _role_permission_codes(db, int(membership[0]), str(membership[1]))
        if "domain:asset_write" in domain_perms:
            return True

    qa_rows = (
        await db.execute(
            select(SysRole.id, SysRole.code, SysRole.status)
            .join(ProjectMember, ProjectMember.role_id == SysRole.id)
            .join(Project, Project.id == ProjectMember.project_id)
            .join(AgentDomain, AgentDomain.id == Project.domain_id)
            .where(
                Project.domain_id == domain_id,
                Project.stage == "QA",
                Project.is_active.is_(True),
                AgentDomain.is_active.is_(True),
                ProjectMember.user_id == user.id,
                SysRole.scope == "PROJECT",
            )
        )
    ).all()
    for role_id, role_code, status in qa_rows:
        if status != "ACTIVE":
            continue
        perms = await _role_permission_codes(db, int(role_id), str(role_code))
        if _QA_MAINTENANCE_PERMS.issubset(perms):
            return True
    return False


async def can_reveal_asset_secret_async(
    db: AsyncSession, user: CurrentUser, asset: Any, required_perm: str
) -> bool:
    """:func:`can_reveal_asset_secret` 的异步封装：自动预计算本域 ``domain:asset_write``。"""
    domain_can_write: bool | None = None
    if getattr(asset, "scope_type", None) == "DOMAIN" and asset.domain_id is not None:
        domain_can_write = await can_manage_domain_assets(db, user, int(asset.domain_id))
    return can_reveal_asset_secret(
        user, asset, required_perm, domain_can_write=domain_can_write
    )


def can_reveal_asset_secret(
    user: CurrentUser,
    asset: Any,
    required_perm: str,
    *,
    domain_can_write: bool | None = None,
) -> bool:
    """作用域感知的敏感字段解密门禁（ARCH-001 §5.2 第 1/2 处漏洞根治）。

    - ``PLATFORM`` 资产密钥：仅 ``SYSTEM_ADMIN``（非令牌）可解密；
    - ``DOMAIN`` 资产密钥：仅 ``SYSTEM_ADMIN`` 或本域 ``domain:asset_write`` 持有者（且持 ``required_perm``）；
    - ``STAGE`` 资产密钥：按项目权限控制（持 ``required_perm``）。

    ``domain_can_write`` 为可选的预计算结果（避免重复查库）；为 ``None`` 时仅凭调用方
    已校验的 ``required_perm`` 与作用域判定，``DOMAIN`` 需要显式传入 ``True`` 才放行。
    任何令牌（PROJECT / USER / GLOBAL）一律不得解密密钥。
    """
    if user.is_pat:
        return False
    from agent_eval.core.authz import effective_permissions, is_platform_admin

    if is_platform_admin(user):
        return True
    if required_perm not in effective_permissions(user):
        return False
    scope = getattr(asset, "scope_type", None)
    if scope == "PLATFORM":
        return False
    if scope == "DOMAIN":
        return bool(domain_can_write)
    return scope != "PLATFORM"


async def _ensure_existing_scope_writable(
    db: AsyncSession, user: CurrentUser, existing_scope: str
) -> bool:
    """校验调用者对资产既有作用域具备写权，返回是否需要短作用域 bypass。"""
    from agent_eval.core.authz import is_platform_admin

    info = current_project_var.get()
    if existing_scope == "PLATFORM":
        if not is_platform_admin(user):
            raise ForbiddenError("仅平台管理员可维护平台共享资产")
        return True
    if existing_scope == "DOMAIN" and (
        info is None or not await can_manage_domain_assets(db, user, info.domain_id)
    ):
        raise ForbiddenError(
            "业务域共享标准由测试负责人或平台管理员维护，请先派生为本团队独有副本进行调试"
        )
    return False


async def resolve_scope_target(
    db: AsyncSession,
    scope: str | None,
    user: CurrentUser,
    *,
    existing_scope: str | None = None,
) -> ScopeTarget:
    """校验调用者权限并返回目标作用域。

    已创建资产禁止原地修改作用域，跨层流转必须走显式 Fork / Publish。
    ``PLATFORM`` 写入返回 ``requires_bypass=True``，由调用方用短作用域
    ``temporary_bypass_rls`` 包裹落库，避免污染整个请求会话。
    """
    from agent_eval.core.authz import is_platform_admin

    info = current_project_var.get()
    if info is None:
        raise ValidationError("缺少项目上下文，无法确定资产作用域")

    if existing_scope is not None:
        existing = normalize_scope(existing_scope)
        if scope is not None and normalize_scope(scope) != existing:
            raise AppError(
                "已创建资产不允许直接更改作用域，请使用派生(Fork)或发布至业务域(Publish)",
                code="SCOPE_IMMUTABLE",
                status_code=400,
            )
        await _ensure_existing_scope_writable(db, user, existing)
        if existing == "PLATFORM":
            return ScopeTarget(
                scope=existing, project_id=None, domain_id=None, requires_bypass=True
            )
        if existing == "DOMAIN":
            return ScopeTarget(
                scope=existing, project_id=None, domain_id=info.domain_id
            )
        return ScopeTarget(scope=existing, project_id=info.id, domain_id=None)

    value = normalize_scope(scope)

    if value == "STAGE":
        return ScopeTarget(scope=value, project_id=info.id, domain_id=None)

    if value == "DOMAIN":
        if not await can_manage_domain_assets(db, user, info.domain_id):
            raise ForbiddenError(
                "业务域共享标准由测试负责人或平台管理员维护，请先派生为本团队独有副本进行调试"
            )
        return ScopeTarget(scope=value, project_id=None, domain_id=info.domain_id)

    if not is_platform_admin(user):
        raise ForbiddenError("仅平台管理员可维护平台共享资产")
    return ScopeTarget(
        scope=value, project_id=None, domain_id=None, requires_bypass=True
    )


def scope_unique_conditions(
    *,
    value_column: ColumnElement,
    value: str,
    target: ScopeTarget,
    project_column: ColumnElement,
    domain_column: ColumnElement,
) -> list[ColumnElement]:
    """构造与目标作用域一致的同名唯一性检查条件。"""
    if target.project_id is not None:
        return [value_column == value, project_column == target.project_id]
    if target.domain_id is not None:
        return [
            value_column == value,
            project_column.is_(None),
            domain_column == target.domain_id,
        ]
    return [
        value_column == value,
        project_column.is_(None),
        domain_column.is_(None),
    ]


def _l2_priority_expr(model: type, project_id: int | None, domain_id: int | None):
    """L2 就近优先级：STAGE(1) > DOMAIN(2) > PLATFORM(3)。"""
    stage_condition = (
        model.project_id == project_id if project_id is not None else false()
    )
    domain_condition = (
        and_(model.project_id.is_(None), model.domain_id == domain_id)
        if domain_id is not None
        else false()
    )
    return case(
        (stage_condition, 1),
        (domain_condition, 2),
        else_=3,
    )


def _l2_priority_value(
    asset: Any, project_id: int | None, domain_id: int | None
) -> int:
    if project_id is not None and asset.project_id == project_id:
        return 1
    if (
        asset.project_id is None
        and domain_id is not None
        and asset.domain_id == domain_id
    ):
        return 2
    return 3


def _l2_visibility_condition(
    model: type, project_id: int | None, domain_id: int | None
):
    conditions = [and_(model.project_id.is_(None), model.domain_id.is_(None))]
    if project_id is not None:
        conditions.append(model.project_id == project_id)
    if domain_id is not None:
        conditions.append(
            and_(model.project_id.is_(None), model.domain_id == domain_id)
        )
    return or_(*conditions)


async def resolve_l2_by_code[T](
    db: AsyncSession,
    model: type[T],
    code_column: Any,
    code_value: str,
    *,
    project_id: int | None,
    domain_id: int | None,
    active_only: bool = True,
) -> T | None:
    """按 code/key 解析唯一 L2 资产，严格遵循 STAGE > DOMAIN > PLATFORM。

    同优先级命中多条时取 ``id`` 最大者，避免 ``MultipleResultsFound``。
    命中缓存时重构只读 ORM 实体，保持调用方类型契约不变。
    """
    cacheable = _l2_cacheable(project_id, domain_id)
    cache_key: str | None = None
    if cacheable:
        epochs = await _l2_epoch_token(project_id, domain_id)
        cache_key = _l2_cache_key(
            model,
            project_id=project_id,
            domain_id=domain_id,
            active_only=active_only,
            epochs=epochs,
            tail=str(code_value),
        )
        cached = await read_cache.get_json(cache_key, domain="asset")
        restored = _asset_from_dict(
            model, cached, project_id=project_id, domain_id=domain_id
        )
        if restored is not None:
            return restored
    stmt = select(model).where(
        code_column == code_value,
        _l2_visibility_condition(model, project_id, domain_id),
    )
    if active_only and hasattr(model, "is_active"):
        stmt = stmt.where(model.is_active.is_(True))
    if active_only and hasattr(model, "deprecated_at"):
        # 软废弃资产不再参与就近路由（历史引用仍可通过显式 ID 访问）
        stmt = stmt.where(model.deprecated_at.is_(None))
    stmt = (
        stmt.order_by(
            _l2_priority_expr(model, project_id, domain_id).asc(),
            model.id.desc(),  # type: ignore[attr-defined]
        )
        .limit(1)
    )
    asset = (await db.execute(stmt)).scalars().first()
    if asset is not None and cache_key is not None:
        await read_cache.set_json(
            cache_key, _asset_to_dict(asset), ttl=settings.cache_asset_ttl_seconds
        )
    return asset


def clear_deprecated_if_reactivated(asset: Any, *, is_active: Any = None) -> bool:
    """当资产被显式重新启用时清除 ``deprecated_at``，避免页面显示已启用但 L2 解析仍被过滤。"""
    if is_active is True and getattr(asset, "deprecated_at", None) is not None:
        asset.deprecated_at = None  # type: ignore[attr-defined]
        return True
    return False


async def diagnose_missing_l2_codes[T](
    db: AsyncSession,
    model: type[T],
    code_column: Any,
    missing_codes: set[str] | list[str] | tuple[str, ...],
    *,
    project_id: int | None,
    domain_id: int | None,
    label: str,
    action_hint: str,
    has_secret_fn: Callable[[T], bool] | None = None,
    sibling_hint: bool = True,
) -> dict[str, str]:
    """针对活跃可见解析未命中的编码，排查真实原因并返回可执行提示。"""
    unresolved = {str(code).strip() for code in missing_codes if str(code).strip()}
    if not unresolved:
        return {}
    reasons: dict[str, str] = {}

    # 1) 同作用域内存在但被停用或软废弃
    inactive_map = await resolve_l2_map_by_codes(
        db,
        model,
        code_column,
        unresolved,
        project_id=project_id,
        domain_id=domain_id,
        active_only=False,
    )
    for code, row in inactive_map.items():
        if getattr(row, "deprecated_at", None) is not None:
            reasons[code] = (
                f"{label} {code} 已下线停用（deprecated），不能被新用例引用"
                f"（如需恢复请在当前项目的「{action_hint}」中编辑并重新启用）"
            )
        elif hasattr(row, "is_active") and not bool(getattr(row, "is_active", True)):
            if (
                has_secret_fn is not None
                and not has_secret_fn(row)
                and getattr(row, "project_id", None) is None
            ):
                reasons[code] = (
                    f"{label} {code} 已共享但尚未补充密钥且处于停用状态，"
                    f"请在当前项目的「{action_hint}」中补充密钥并勾选启用后重试"
                )
            else:
                reasons[code] = (
                    f"{label} {code} 当前处于停用状态，请在当前项目的「{action_hint}」中启用后重试"
                )

    # 2) 当前可见活跃资产里仅编码大小写不一致
    still_missing = {code for code in unresolved if code not in reasons}
    if still_missing:
        lowered = {code.casefold() for code in still_missing}
        stmt = select(model).where(
            func.lower(code_column).in_(lowered),
            _l2_visibility_condition(model, project_id, domain_id),
        )
        if hasattr(model, "is_active"):
            stmt = stmt.where(model.is_active.is_(True))
        if hasattr(model, "deprecated_at"):
            stmt = stmt.where(model.deprecated_at.is_(None))
        case_rows = (await db.execute(stmt)).scalars().all()
        by_lower: dict[str, tuple[int, int, str]] = {}
        attr = code_column.key
        for row in case_rows:
            actual = str(getattr(row, attr))
            key_lower = actual.casefold()
            rank = _l2_priority_value(row, project_id, domain_id)
            prev = by_lower.get(key_lower)
            if prev is None or rank < prev[0] or (rank == prev[0] and int(row.id) > prev[1]):
                by_lower[key_lower] = (rank, int(row.id), actual)
        for code in still_missing:
            matched = by_lower.get(code.casefold())
            if matched and matched[2] != code:
                reasons[code] = f"{label}编码 {code} 大小写不匹配（当前可用编码为 {matched[2]}）"

    # 3) 仅存在于同业务域的对端阶段私有空间（尚未共享入域）
    still_missing = {code for code in unresolved if code not in reasons}
    if still_missing and sibling_hint and domain_id is not None:
        sibling_stmt = (
            select(code_column, Project.name, Project.stage)
            .join(Project, Project.id == model.project_id)
            .where(
                code_column.in_(still_missing),
                Project.domain_id == domain_id,
            )
        )
        if project_id is not None:
            sibling_stmt = sibling_stmt.where(model.project_id != project_id)
        async with temporary_bypass_rls(db):
            sibling_rows = (await db.execute(sibling_stmt)).all()
        for sib_code, proj_name, proj_stage in sibling_rows:
            code_str = str(sib_code)
            if code_str not in reasons:
                reasons[code_str] = (
                    f"{label} {code_str} 仅存在于同业务域「{proj_name}（{proj_stage}）」的阶段私有空间，"
                    "尚未发布至业务域共享，请先在来源阶段执行「共享到项目」并在当前空间启用后再导入"
                )
    return reasons


async def resolve_l2_map_by_codes[T](
    db: AsyncSession,
    model: type[T],
    code_column: Any,
    codes: Any,
    *,
    project_id: int | None,
    domain_id: int | None,
    active_only: bool = True,
) -> dict[str, T]:
    """批量解析 code/key → L2 资产，按 STAGE > DOMAIN > PLATFORM 去重。

    逐 code 命中缓存；仅对未命中集合执行一次批量 DB 查询并回填。
    """
    wanted = {str(code) for code in codes if code}
    if not wanted:
        return {}
    cacheable = _l2_cacheable(project_id, domain_id)
    epochs = (
        await _l2_epoch_token(project_id, domain_id) if cacheable else ""
    )
    best: dict[str, T] = {}
    cache_keys: dict[str, str] = {}
    missing: set[str] = set()
    for code in sorted(wanted):
        if cacheable:
            key = _l2_cache_key(
                model,
                project_id=project_id,
                domain_id=domain_id,
                active_only=active_only,
                epochs=epochs,
                tail=code,
            )
            cache_keys[code] = key
            cached = await read_cache.get_json(key, domain="asset")
            restored = _asset_from_dict(
                model, cached, project_id=project_id, domain_id=domain_id
            )
            if restored is not None:
                best[code] = restored
                continue
        missing.add(code)
    if missing:
        stmt = select(model).where(
            code_column.in_(missing),
            _l2_visibility_condition(model, project_id, domain_id),
        )
        if active_only and hasattr(model, "is_active"):
            stmt = stmt.where(model.is_active.is_(True))
        if active_only and hasattr(model, "deprecated_at"):
            stmt = stmt.where(model.deprecated_at.is_(None))
        rows = (await db.execute(stmt)).scalars().all()
        code_attr = code_column.key
        best_rank: dict[str, int] = {}
        for row in rows:
            code = str(getattr(row, code_attr))
            rank = _l2_priority_value(row, project_id, domain_id)
            current = best.get(code)
            if (
                current is None
                or rank < best_rank[code]
                or (rank == best_rank[code] and int(row.id) > int(current.id))
            ):
                best[code] = row
                best_rank[code] = rank
        if cacheable:
            for code, row in best.items():
                key = cache_keys.get(code)
                if key is not None:
                    await read_cache.set_json(
                        key,
                        _asset_to_dict(row),
                        ttl=settings.cache_asset_ttl_seconds,
                    )
    return best


async def resolve_default_prompt_by_type(
    db: AsyncSession,
    template_type: Any,
    *,
    project_id: int | None,
    domain_id: int | None,
    active_only: bool = True,
) -> Any | None:
    """按模板类型解析当前团队默认 Prompt（STAGE > DOMAIN > PLATFORM）。"""
    from agent_eval.models.prompt_template import PromptTemplate

    cacheable = _l2_cacheable(project_id, domain_id)
    cache_key: str | None = None
    if cacheable:
        epochs = await _l2_epoch_token(project_id, domain_id)
        cache_key = _l2_cache_key(
            PromptTemplate,
            project_id=project_id,
            domain_id=domain_id,
            active_only=active_only,
            epochs=epochs,
            tail=f"default:{template_type}",
        )
        cached = await read_cache.get_json(cache_key, domain="asset")
        restored = _asset_from_dict(
            PromptTemplate,
            cached,
            project_id=project_id,
            domain_id=domain_id,
        )
        if restored is not None:
            return restored
    stmt = select(PromptTemplate).where(
        PromptTemplate.template_type == str(template_type),
        _l2_visibility_condition(PromptTemplate, project_id, domain_id),
    )
    if active_only:
        stmt = stmt.where(
            PromptTemplate.is_active.is_(True),
            PromptTemplate.deprecated_at.is_(None),
        )
    stmt = (
        stmt.order_by(
            _l2_priority_expr(PromptTemplate, project_id, domain_id).asc(),
            PromptTemplate.id.desc(),
        )
        .limit(1)
    )
    asset = (await db.execute(stmt)).scalars().first()
    if asset is not None and cache_key is not None:
        await read_cache.set_json(
            cache_key,
            _asset_to_dict(asset),
            ttl=settings.cache_asset_ttl_seconds,
        )
    return asset
