"""业务口径字典：口径裁定与基准来源维护。"""

from __future__ import annotations

from fastapi import APIRouter, Depends, Query
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from agent_eval.api.v1.asset_collaboration_routes import (
    decorate_collaboration,
    register_collaboration_routes,
)
from agent_eval.core.asset_scope import (
    resolve_scope_target,
    scope_unique_conditions,
    scope_write_context,
)
from agent_eval.core.audit import write_audit
from agent_eval.core.authz import get_current_project, require_module_access
from agent_eval.core.context import CurrentUser, current_project_var
from agent_eval.core.exceptions import ConflictError, NotFoundError
from agent_eval.core.search import keyword_condition
from agent_eval.core.security import get_current_user
from agent_eval.db.session import get_db
from agent_eval.models.candidate import Caliber
from agent_eval.schemas.common import MessageResponse, Page
from agent_eval.schemas.ops import CaliberCreate, CaliberOut, CaliberUpdate
from agent_eval.services.asset_collaboration import CALIBER_SPEC, ensure_deletable_or_deprecate

router = APIRouter(
    prefix="/calibers",
    tags=["业务口径"],
    dependencies=[Depends(get_current_project), Depends(require_module_access("caliber:read", ("caliber:write",)))],
)


async def _get_caliber(db: AsyncSession, caliber_id: int) -> Caliber:
    caliber = await db.get(Caliber, caliber_id)
    if caliber is None:
        raise NotFoundError("业务口径不存在")
    return caliber


def _audit_caliber(
    db: AsyncSession, target, user: CurrentUser, action: str, caliber: Caliber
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
        resource="caliber",
        resource_id=caliber.id or caliber.key,
        detail={"key": caliber.key, "scope": target.scope},
    )


@router.get("", response_model=Page[CaliberOut], summary="口径列表")
async def list_calibers(
    keyword: str | None = None,
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=200),
    db: AsyncSession = Depends(get_db),
) -> Page[CaliberOut]:
    conditions = []
    keyword_filter = keyword_condition((Caliber.key, Caliber.name), keyword)
    if keyword_filter is not None:
        conditions.append(keyword_filter)
    total = (
        await db.execute(select(func.count()).select_from(Caliber).where(*conditions))
    ).scalar_one()
    rows = (
        await db.execute(
            select(Caliber)
            .where(*conditions)
            .order_by(Caliber.id.desc())
            .offset((page - 1) * page_size)
            .limit(page_size)
        )
    ).scalars().all()
    items = await decorate_collaboration(
        db, CALIBER_SPEC, rows, [CaliberOut.model_validate(row).model_dump() for row in rows]
    )
    return Page[CaliberOut](
        items=[CaliberOut.model_validate(item) for item in items],
        total=int(total),
        page=page,
        page_size=page_size,
    )


@router.post("", response_model=CaliberOut, summary="新增口径")
async def create_caliber(
    payload: CaliberCreate,
    db: AsyncSession = Depends(get_db),
    user: CurrentUser = Depends(get_current_user),
) -> CaliberOut:
    target = await resolve_scope_target(db, payload.scope, user)
    exists = (
        await db.execute(
            select(Caliber.id).where(
                *scope_unique_conditions(
                    value_column=Caliber.key,
                    value=payload.key,
                    target=target,
                    project_column=Caliber.project_id,
                    domain_column=Caliber.domain_id,
                )
            )
        )
    ).scalar_one_or_none()
    if exists:
        raise ConflictError(f"口径键 {payload.key} 在当前作用域已存在")
    caliber = Caliber(**payload.model_dump(exclude={"scope"}))
    target.apply(caliber)
    async with scope_write_context(db, target):
        db.add(caliber)
        await db.flush()
        _audit_caliber(db, target, user, "asset:domain_created", caliber)
        await db.commit()
        await db.refresh(caliber)
    return CaliberOut.model_validate(caliber)


@router.get("/{caliber_id}", response_model=CaliberOut, summary="口径详情")
async def get_caliber(caliber_id: int, db: AsyncSession = Depends(get_db)) -> CaliberOut:
    caliber = await _get_caliber(db, caliber_id)
    items = await decorate_collaboration(db, CALIBER_SPEC, [caliber], [CaliberOut.model_validate(caliber).model_dump()])
    return CaliberOut.model_validate(items[0])


@router.put("/{caliber_id}", response_model=CaliberOut, summary="编辑口径")
async def update_caliber(
    caliber_id: int,
    payload: CaliberUpdate,
    db: AsyncSession = Depends(get_db),
    user: CurrentUser = Depends(get_current_user),
) -> CaliberOut:
    caliber = await _get_caliber(db, caliber_id)
    target = await resolve_scope_target(
        db,
        payload.scope,
        user,
        existing_scope=caliber.scope_type,
    )
    target.apply(caliber)
    async with scope_write_context(db, target):
        updates = payload.model_dump(exclude_unset=True, exclude={"scope"})
        for key, value in updates.items():
            setattr(caliber, key, value)
        # 内容更新版本递增（共享口径升级不覆写历史）
        if updates:
            caliber.version = int(caliber.version or 1) + 1
        _audit_caliber(db, target, user, "asset:domain_updated", caliber)
        await db.commit()
        await db.refresh(caliber)
    return CaliberOut.model_validate(caliber)


@router.delete("/{caliber_id}", response_model=MessageResponse, summary="删除口径")
async def delete_caliber(
    caliber_id: int,
    db: AsyncSession = Depends(get_db),
    user: CurrentUser = Depends(get_current_user),
) -> MessageResponse:
    caliber = await _get_caliber(db, caliber_id)
    target = await resolve_scope_target(
        db, caliber.scope_type, user, existing_scope=caliber.scope_type
    )
    key = caliber.key
    # ARCH-001 §4.5 场景 5：共享资产存在活跃引用时禁止物理删除，仅允许软废弃
    await ensure_deletable_or_deprecate(db, CALIBER_SPEC, caliber, stage="delete")
    async with scope_write_context(db, target):
        _audit_caliber(db, target, user, "asset:domain_deleted", caliber)
        await db.delete(caliber)
        await db.commit()
    return MessageResponse(message=f"口径 {key} 已删除")


# ARCH-001 §4.2：业务口径统一协作流转（脱敏 Fork / Publish / Request-Publish / impact / sync-upstream / promote-platform / deprecate）
register_collaboration_routes(
    router,
    CALIBER_SPEC,
    serialize=lambda asset: CaliberOut.model_validate(asset).model_dump(),
    include=frozenset({"impact", "fork", "publish", "sync", "promote", "deprecate"}),
)
