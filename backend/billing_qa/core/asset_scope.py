"""L2 三级共享资产作用域解析与应用。

作用域语义（三者互斥）：

- ``PLATFORM``：``project_id``/``domain_id`` 均为空，全平台共享；
- ``DOMAIN``：``project_id`` 为空、``domain_id`` 非空，同一业务域内共享；
- ``STAGE``：``project_id`` 非空、``domain_id`` 为空，仅当前阶段空间可见。

写入权限：

- ``PLATFORM``：仅平台管理员（进入 bypass 上下文以绕过 L2 写策略）；
- ``DOMAIN``：平台管理员或当前项目的 ``PROJECT_OWNER``（拥有 ``project:manage``）；
- ``STAGE``：沿用模块写权限（由路由依赖 ``require_module_access`` 保证）。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal, TypeVar

from sqlalchemy import ColumnElement
from sqlalchemy.ext.asyncio import AsyncSession

from billing_qa.core.authz import effective_permissions
from billing_qa.core.context import CurrentUser, current_project_var
from billing_qa.core.exceptions import ForbiddenError, ValidationError
from billing_qa.db.session import apply_rls_context

AssetScope = Literal["STAGE", "DOMAIN", "PLATFORM"]
VALID_SCOPES: frozenset[str] = frozenset({"STAGE", "DOMAIN", "PLATFORM"})

AssetT = TypeVar("AssetT")


@dataclass(frozen=True, slots=True)
class ScopeTarget:
    """一次写入要落到的具体作用域。"""

    scope: str
    project_id: int | None
    domain_id: int | None

    def apply(self, asset: AssetT) -> AssetT:
        asset.project_id = self.project_id  # type: ignore[attr-defined]
        asset.domain_id = self.domain_id  # type: ignore[attr-defined]
        return asset


def normalize_scope(scope: str | None) -> str:
    value = (scope or "STAGE").strip().upper()
    if value not in VALID_SCOPES:
        raise ValidationError("资产作用域只能是 STAGE / DOMAIN / PLATFORM")
    return value


async def resolve_scope_target(
    db: AsyncSession,
    scope: str | None,
    user: CurrentUser,
) -> ScopeTarget:
    """校验调用者权限并返回目标作用域。

    ``PLATFORM`` 写入会即时把当前事务切到 bypass，确保平台共享行可写；
    请求结束中间件会复位上下文，不会泄漏到其他请求。
    """
    info = current_project_var.get()
    if info is None:
        raise ValidationError("缺少项目上下文，无法确定资产作用域")
    value = normalize_scope(scope)

    if value == "STAGE":
        return ScopeTarget(scope=value, project_id=info.id, domain_id=None)

    if value == "DOMAIN":
        if not user.is_admin and "project:manage" not in effective_permissions(user):
            raise ForbiddenError("仅业务域管理员（项目 Owner）可维护业务域共享资产")
        return ScopeTarget(scope=value, project_id=None, domain_id=info.domain_id)

    if not user.is_admin:
        raise ForbiddenError("仅平台管理员可维护平台共享资产")
    await apply_rls_context(
        db,
        project_id=info.id,
        bypass_rls=True,
        domain_id=info.domain_id,
    )
    return ScopeTarget(scope=value, project_id=None, domain_id=None)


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
