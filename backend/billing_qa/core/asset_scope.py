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

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any, Literal, TypeVar

from sqlalchemy import ColumnElement, and_, case, false, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from billing_qa.core.context import CurrentUser, current_project_var
from billing_qa.core.exceptions import AppError, ForbiddenError, ValidationError
from billing_qa.db.session import temporary_bypass_rls
from billing_qa.models.user import SysPermission, SysRole, sys_role_permission
from billing_qa.models.workspace import AgentDomain, DomainMember, Project, ProjectMember

AssetScope = Literal["STAGE", "DOMAIN", "PLATFORM"]
VALID_SCOPES: frozenset[str] = frozenset({"STAGE", "DOMAIN", "PLATFORM"})

AssetT = TypeVar("AssetT")


@dataclass(frozen=True, slots=True)
class ScopeTarget:
    """一次写入要落到的具体作用域。"""

    scope: str
    project_id: int | None
    domain_id: int | None
    requires_bypass: bool = False

    def apply(self, asset: AssetT) -> AssetT:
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
    from billing_qa.core.permissions import DOMAIN_ROLE_PERMISSIONS, PROJECT_ROLE_PERMISSIONS

    codes = (
        await db.execute(
            select(SysPermission.code)
            .join(sys_role_permission, sys_role_permission.c.permission_id == SysPermission.id)
            .where(sys_role_permission.c.role_id == role_id)
        )
    ).scalars().all()
    if codes:
        return frozenset(codes)
    # sys_role_permission 为空时的兜底：项目角色 → 业务域角色默认权限
    fallback = PROJECT_ROLE_PERMISSIONS.get(role_code)
    if fallback:
        return fallback
    return DOMAIN_ROLE_PERMISSIONS.get(role_code, frozenset())


async def can_manage_domain_assets(
    db: AsyncSession, user: CurrentUser, domain_id: int
) -> bool:
    """DOMAIN 资产写权限（ARCH-001 §3.3，彻底清除角色名硬编码）。

    满足任一即可：
    1. 平台管理员（非 PAT）；
    2. 在该业务域持有 ``domain:asset_write`` 的活跃 ``DomainMember``（含自定义域角色）；
    3. 在该域 QA 阶段项目持有「QA 维护权限集合」的活跃项目角色
       （``env:manage_shared`` + ``capability:write`` + ``caliber:write``，内置 OWNER/MAINTAINER 及
       等价自定义角色均满足）。
    """
    from billing_qa.core.authz import is_platform_admin

    if user.is_pat:
        return False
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
    from billing_qa.core.authz import effective_permissions, is_platform_admin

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
    from billing_qa.core.authz import is_platform_admin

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
    from billing_qa.core.authz import is_platform_admin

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


async def resolve_l2_by_code(
    db: AsyncSession,
    model: type[AssetT],
    code_column: Any,
    code_value: str,
    *,
    project_id: int | None,
    domain_id: int | None,
    active_only: bool = True,
) -> AssetT | None:
    """按 code/key 解析唯一 L2 资产，严格遵循 STAGE > DOMAIN > PLATFORM。

    同优先级命中多条时取 ``id`` 最大者，避免 ``MultipleResultsFound``。
    """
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
    return (await db.execute(stmt)).scalars().first()


async def resolve_l2_map_by_codes(
    db: AsyncSession,
    model: type[AssetT],
    code_column: Any,
    codes: Any,
    *,
    project_id: int | None,
    domain_id: int | None,
    active_only: bool = True,
) -> dict[str, AssetT]:
    """批量解析 code/key → L2 资产，按 STAGE > DOMAIN > PLATFORM 去重。"""
    wanted = {str(code) for code in codes if code}
    if not wanted:
        return {}
    stmt = select(model).where(
        code_column.in_(wanted),
        _l2_visibility_condition(model, project_id, domain_id),
    )
    if active_only and hasattr(model, "is_active"):
        stmt = stmt.where(model.is_active.is_(True))
    if active_only and hasattr(model, "deprecated_at"):
        stmt = stmt.where(model.deprecated_at.is_(None))
    rows = (await db.execute(stmt)).scalars().all()
    code_attr = code_column.key
    best: dict[str, AssetT] = {}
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
    from billing_qa.models.prompt_template import PromptTemplate

    stmt = select(PromptTemplate).where(
        PromptTemplate.template_type == str(template_type),
        _l2_visibility_condition(PromptTemplate, project_id, domain_id),
    )
    if active_only:
        stmt = stmt.where(PromptTemplate.is_active.is_(True))
    stmt = (
        stmt.order_by(
            _l2_priority_expr(PromptTemplate, project_id, domain_id).asc(),
            PromptTemplate.id.desc(),
        )
        .limit(1)
    )
    return (await db.execute(stmt)).scalars().first()
