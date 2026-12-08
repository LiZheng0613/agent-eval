"""ARCH-010 个人 / 团队保存视图与个人默认视图。"""

from __future__ import annotations

import json
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from agent_eval.core.exceptions import ConflictError, ForbiddenError, NotFoundError, ValidationError
from agent_eval.db.base import now
from agent_eval.models.case_workbench import CaseSavedView, CaseViewDefault
from agent_eval.models.user import SysAuditLog

VIEW_SCOPES = {"PERSONAL", "TEAM"}
MAX_CONFIG_BYTES = 64 * 1024


def _audit(
    db: AsyncSession,
    *,
    project_id: int,
    actor_id: int | None,
    operator: str,
    action: str,
    resource_id: int | str | None,
    detail: dict[str, Any] | None = None,
) -> None:
    db.add(
        SysAuditLog(
            project_id=project_id,
            actor_id=actor_id,
            actor_username=operator,
            action=action,
            resource="case_saved_view",
            resource_id=str(resource_id) if resource_id is not None else None,
            success=True,
            detail=detail,
        )
    )


def validate_view_config(config: Any) -> dict[str, Any]:
    if not isinstance(config, dict):
        raise ValidationError("视图 config 必须是 JSON 对象")
    raw = json.dumps(config, ensure_ascii=False, default=str).encode("utf-8")
    if len(raw) > MAX_CONFIG_BYTES:
        raise ValidationError("视图配置超过 64KB，请精简列 / 筛选配置")
    return config


def _ensure_scope(scope: str) -> str:
    next_scope = str(scope or "PERSONAL").upper()
    if next_scope not in VIEW_SCOPES:
        raise ValidationError(f"未知视图类型: {scope}")
    return next_scope


def _can_edit(view: CaseSavedView, *, user_id: int, can_update_team: bool) -> bool:
    if view.scope == "PERSONAL":
        return view.owner_user_id == user_id
    return can_update_team


async def _duplicate_name(
    db: AsyncSession,
    *,
    scope: str,
    owner_user_id: int | None,
    name: str,
    exclude_id: int | None = None,
) -> bool:
    stmt = select(CaseSavedView.id).where(
        CaseSavedView.deleted_at.is_(None),
        CaseSavedView.scope == scope,
        CaseSavedView.name == name,
    )
    stmt = (
        stmt.where(CaseSavedView.owner_user_id.is_(None))
        if owner_user_id is None
        else stmt.where(CaseSavedView.owner_user_id == owner_user_id)
    )
    if exclude_id is not None:
        stmt = stmt.where(CaseSavedView.id != exclude_id)
    return (await db.execute(stmt)).scalar_one_or_none() is not None


async def list_saved_views(
    db: AsyncSession, *, user_id: int
) -> list[CaseSavedView]:
    stmt = (
        select(CaseSavedView)
        .where(
            CaseSavedView.deleted_at.is_(None),
            (CaseSavedView.scope == "TEAM")
            | (
                (CaseSavedView.scope == "PERSONAL")
                & (CaseSavedView.owner_user_id == user_id)
            ),
        )
        .order_by(CaseSavedView.scope.asc(), CaseSavedView.name.asc())
    )
    return list((await db.execute(stmt)).scalars().all())


async def _get_view(db: AsyncSession, view_id: int) -> CaseSavedView:
    view = await db.get(CaseSavedView, view_id)
    if view is None or view.deleted_at is not None:
        raise NotFoundError("保存视图不存在或已删除")
    return view


async def get_view_for_user(
    db: AsyncSession, *, view_id: int, user_id: int
) -> CaseSavedView:
    view = await _get_view(db, view_id)
    if view.scope == "PERSONAL" and view.owner_user_id != user_id:
        raise NotFoundError("保存视图不存在或已删除")
    return view


async def create_saved_view(
    db: AsyncSession,
    *,
    data: dict[str, Any],
    user_id: int,
    operator: str,
    can_update_team: bool,
    project_id: int,
    actor_id: int | None = None,
) -> CaseSavedView:
    scope = _ensure_scope(str(data.get("scope") or "PERSONAL"))
    if scope == "TEAM" and not can_update_team:
        raise ForbiddenError("创建团队视图需要 case:update 权限")
    name = str(data.get("name") or "").strip()
    if not name:
        raise ValidationError("视图名称不能为空")
    config = validate_view_config(data.get("config") or {})
    owner_user_id = user_id if scope == "PERSONAL" else None
    if await _duplicate_name(
        db, scope=scope, owner_user_id=owner_user_id, name=name
    ):
        raise ConflictError(f"同名视图已存在: {name}")
    view = CaseSavedView(
        project_id=int(project_id),
        owner_user_id=owner_user_id,
        scope=scope,
        name=name,
        description=data.get("description"),
        config=config,
        created_by=operator,
        updated_by=operator,
    )
    db.add(view)
    await db.flush()
    _audit(
        db,
        project_id=project_id,
        actor_id=actor_id,
        operator=operator,
        action="case_view:create",
        resource_id=view.id,
        detail={"name": name, "scope": scope},
    )
    await db.commit()
    await db.refresh(view)
    return view


async def update_saved_view(
    db: AsyncSession,
    *,
    view_id: int,
    data: dict[str, Any],
    user_id: int,
    operator: str,
    can_update_team: bool,
    project_id: int,
    actor_id: int | None = None,
) -> CaseSavedView:
    view = await get_view_for_user(db, view_id=view_id, user_id=user_id)
    if not _can_edit(view, user_id=user_id, can_update_team=can_update_team):
        raise ForbiddenError("没有权限修改该保存视图")
    if "name" in data:
        name = str(data.get("name") or "").strip()
        if not name:
            raise ValidationError("视图名称不能为空")
        if await _duplicate_name(
            db,
            scope=view.scope,
            owner_user_id=view.owner_user_id,
            name=name,
            exclude_id=view.id,
        ):
            raise ConflictError(f"同名视图已存在: {name}")
        view.name = name
    if "description" in data:
        view.description = data.get("description")
    if "config" in data:
        view.config = validate_view_config(data.get("config") or {})
    if "scope" in data:
        next_scope = _ensure_scope(str(data.get("scope")))
        if next_scope != view.scope:
            if next_scope == "TEAM" and not can_update_team:
                raise ForbiddenError("提升为团队视图需要 case:update 权限")
            if await _duplicate_name(
                db,
                scope=next_scope,
                owner_user_id=user_id if next_scope == "PERSONAL" else None,
                name=view.name,
                exclude_id=view.id,
            ):
                raise ConflictError(f"同名视图已存在: {view.name}")
            view.scope = next_scope
            view.owner_user_id = user_id if next_scope == "PERSONAL" else None
    view.updated_by = operator
    view.updated_at = now()
    _audit(
        db,
        project_id=project_id,
        actor_id=actor_id,
        operator=operator,
        action="case_view:update",
        resource_id=view.id,
        detail={"name": view.name, "scope": view.scope},
    )
    await db.commit()
    await db.refresh(view)
    return view


async def delete_saved_view(
    db: AsyncSession,
    *,
    view_id: int,
    user_id: int,
    operator: str,
    can_update_team: bool,
    project_id: int,
    actor_id: int | None = None,
) -> None:
    view = await get_view_for_user(db, view_id=view_id, user_id=user_id)
    if not _can_edit(view, user_id=user_id, can_update_team=can_update_team):
        raise ForbiddenError("没有权限删除该保存视图")
    view.deleted_at = now()
    view.updated_by = operator
    _audit(
        db,
        project_id=project_id,
        actor_id=actor_id,
        operator=operator,
        action="case_view:delete",
        resource_id=view.id,
        detail={"name": view.name, "scope": view.scope},
    )
    await db.commit()


async def copy_saved_view(
    db: AsyncSession,
    *,
    view_id: int,
    user_id: int,
    operator: str,
    can_update_team: bool,
    project_id: int,
    actor_id: int | None = None,
) -> CaseSavedView:
    source = await get_view_for_user(db, view_id=view_id, user_id=user_id)
    scope = source.scope if source.scope == "PERSONAL" or can_update_team else "PERSONAL"
    name = f"{source.name} 副本"
    index = 2
    while await _duplicate_name(
        db,
        scope=scope,
        owner_user_id=user_id if scope == "PERSONAL" else None,
        name=name,
    ):
        name = f"{source.name} 副本 {index}"
        index += 1
    view = CaseSavedView(
        project_id=int(project_id),
        owner_user_id=user_id if scope == "PERSONAL" else None,
        scope=scope,
        name=name,
        description=source.description,
        config=dict(source.config or {}),
        created_by=operator,
        updated_by=operator,
    )
    db.add(view)
    await db.flush()
    _audit(
        db,
        project_id=project_id,
        actor_id=actor_id,
        operator=operator,
        action="case_view:copy",
        resource_id=view.id,
        detail={"source_id": source.id, "name": name, "scope": scope},
    )
    await db.commit()
    await db.refresh(view)
    return view


async def get_default_view_id(db: AsyncSession, *, user_id: int) -> int | None:
    return await db.scalar(
        select(CaseViewDefault.view_id).where(CaseViewDefault.user_id == user_id)
    )


async def set_default_view(
    db: AsyncSession,
    *,
    user_id: int,
    view_id: int | None,
    operator: str,
    project_id: int,
    actor_id: int | None = None,
) -> int | None:
    if view_id is not None:
        await get_view_for_user(db, view_id=view_id, user_id=user_id)
    default = await db.scalar(
        select(CaseViewDefault).where(CaseViewDefault.user_id == user_id)
    )
    if view_id is None:
        if default is not None:
            await db.delete(default)
    elif default is None:
        db.add(
            CaseViewDefault(
                project_id=int(project_id), user_id=user_id, view_id=view_id
            )
        )
    else:
        default.view_id = view_id
        default.updated_at = now()
    _audit(
        db,
        project_id=project_id,
        actor_id=actor_id,
        operator=operator,
        action="case_view:set_default",
        resource_id=str(view_id) if view_id is not None else "none",
        detail={"view_id": view_id},
    )
    await db.commit()
    return view_id


def export_view_payload(view: CaseSavedView) -> dict[str, Any]:
    """导出为可跨项目粘贴的 JSON（不带 owner / 主键）。"""
    return {
        "schema": "agent-eval.case-view/v1",
        "name": view.name,
        "description": view.description,
        "scope": view.scope,
        "config": view.config or {},
    }


def parse_view_payload(payload: Any) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise ValidationError("导入内容必须是 JSON 对象")
    schema = str(payload.get("schema") or "agent-eval.case-view/v1")
    if schema != "agent-eval.case-view/v1":
        raise ValidationError(f"不支持的视图导出格式: {schema}")
    return {
        "name": str(payload.get("name") or "").strip(),
        "description": payload.get("description"),
        "scope": _ensure_scope(str(payload.get("scope") or "PERSONAL")),
        "config": validate_view_config(payload.get("config") or {}),
    }