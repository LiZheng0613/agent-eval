"""ARCH-010 个人 / 团队保存视图与个人默认视图。"""

from __future__ import annotations

import json
import re
from typing import Any

from sqlalchemy import and_, delete, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from agent_eval.core.audit import sanitize_audit_detail
from agent_eval.core.exceptions import ConflictError, ForbiddenError, NotFoundError, ValidationError
from agent_eval.db.base import now
from agent_eval.db.session import temporary_bypass_rls
from agent_eval.models.case_workbench import CaseSavedView, CaseViewDefault
from agent_eval.models.user import SysAuditLog

VIEW_SCOPES = {"PERSONAL", "TEAM"}
MAX_CONFIG_BYTES = 64 * 1024
MAX_VIEW_NAME_LENGTH = 120
MAX_VIEW_DESCRIPTION_LENGTH = 512

#: v2 视图配置白名单；与前端 utils/caseWorkbench.ts 的注册表保持同步。
LAYOUTS = frozenset({"TABLE", "CARD", "SPLIT"})
DENSITIES = frozenset({"COMPACT", "COMFORTABLE", "LOOSE"})
SORT_FIELDS = frozenset(
    {
        "updated_at",
        "code",
        "priority",
        "exec_status",
        "pass_rate",
        "fail_streak",
        "last_finished_at",
    }
)
SYSTEM_COLUMN_KEYS = frozenset(
    {
        "code",
        "name",
        "exec_status",
        "pass_rate",
        "fail_streak",
        "last_finished_at",
        "case_tier",
        "status",
        "priority",
        "tags",
        "owner",
        "case_type",
        "risk_level",
        "updated_at",
    }
)
SYSTEM_FILTER_KEYS = frozenset(
    {
        "keyword",
        "exec_env_id",
        "exec_status",
        "case_tier",
        "priority",
        "status",
        "owner",
        "risk_level",
        "tag",
        "case_type",
    }
)
SYSTEM_FACET_KEYS = frozenset(
    {"case_tier", "status", "priority", "exec_status", "owner"}
)
SYSTEM_GROUP_KEYS = frozenset(
    {
        "case_tier",
        "status",
        "priority",
        "exec_status",
        "owner",
        "case_type",
        "risk_level",
    }
)
MAX_COLUMNS = 200
MAX_SEARCH_FIELDS = 30
MAX_PRESET_RULES = 30
_CUSTOM_KEY_RE = re.compile(r"^custom:[a-z][a-z0-9_]{1,39}$")


def _custom_key_allowed(key: str, custom_keys: set[str] | None) -> bool:
    if not _CUSTOM_KEY_RE.match(key):
        return False
    if custom_keys is None:
        return True
    return key[len("custom:") :] in custom_keys


def _validate_view_name(name: Any) -> str:
    value = str(name or "").strip()
    if not value:
        raise ValidationError("视图名称不能为空")
    if len(value) > MAX_VIEW_NAME_LENGTH:
        raise ValidationError(
            f"视图名称不能超过 {MAX_VIEW_NAME_LENGTH} 个字符"
        )
    return value


def _validate_view_description(description: Any) -> str | None:
    if description is None:
        return None
    value = str(description)
    if len(value) > MAX_VIEW_DESCRIPTION_LENGTH:
        raise ValidationError(
            f"视图说明不能超过 {MAX_VIEW_DESCRIPTION_LENGTH} 个字符"
        )
    return value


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
            detail=sanitize_audit_detail(detail),
        )
    )


def _require_choice(value: Any, allowed: frozenset[str], label: str) -> str:
    text = str(value or "")
    if text not in allowed:
        raise ValidationError(f"{label} 非法: {value}")
    return text


def _bool(value: Any, default: bool) -> bool:
    return value if isinstance(value, bool) else default


def validate_view_config(
    config: Any, *, custom_keys: set[str] | None = None
) -> dict[str, Any]:
    """校验并归一化 v2 视图配置，阻止脏配置入库（P2-08 / P1-04）。"""
    if not isinstance(config, dict):
        raise ValidationError("视图 config 必须是 JSON 对象")
    raw = json.dumps(config, ensure_ascii=False, default=str).encode("utf-8")
    if len(raw) > MAX_CONFIG_BYTES:
        raise ValidationError("视图配置超过 64KB，请精简列 / 筛选配置")

    schema_version = config.get("schema_version", 2)
    if schema_version not in {2, "2", None}:
        raise ValidationError(f"不支持的视图 schema_version: {schema_version}")
    layout = _require_choice(
        config.get("layout", "TABLE"), LAYOUTS, "视图 layout"
    )
    density = _require_choice(
        config.get("density", "COMFORTABLE"), DENSITIES, "视图 density"
    )
    sort_by = _require_choice(
        config.get("sortBy", "updated_at"), SORT_FIELDS, "视图 sortBy"
    )
    sort_dir = str(config.get("sortDir") or "desc")
    if sort_dir not in {"asc", "desc"}:
        raise ValidationError(f"视图 sortDir 非法: {sort_dir}")

    group_by = str(config.get("groupBy") or "")
    if group_by and group_by not in SYSTEM_GROUP_KEYS and not _custom_key_allowed(
        group_by, custom_keys
    ):
        raise ValidationError(f"视图 groupBy 非法: {group_by}")

    explorer_raw = config.get("explorer") or {}
    if not isinstance(explorer_raw, dict):
        raise ValidationError("视图 explorer 必须是 JSON 对象")
    facet_field = str(explorer_raw.get("facetField") or "case_tier")
    if (
        facet_field not in SYSTEM_FACET_KEYS
        and not _custom_key_allowed(facet_field, custom_keys)
    ):
        raise ValidationError(f"视图 explorer.facetField 非法: {facet_field}")

    search_raw = config.get("searchFields")
    if search_raw is None:
        search_fields = ["keyword", "exec_env_id", "exec_status"]
    else:
        if not isinstance(search_raw, list):
            raise ValidationError("视图 searchFields 必须是数组")
        search_fields = []
        for item in search_raw:
            key = str(item or "")
            if key not in SYSTEM_FILTER_KEYS and not _custom_key_allowed(
                key, custom_keys
            ):
                raise ValidationError(f"视图 searchFields 包含非法字段: {key}")
            if key not in search_fields:
                search_fields.append(key)
        if len(search_fields) > MAX_SEARCH_FIELDS:
            raise ValidationError(
                f"视图 searchFields 最多 {MAX_SEARCH_FIELDS} 个"
            )

    preset_raw = config.get("presetRules")
    if preset_raw is None:
        preset_rules: list[dict[str, str]] = []
    else:
        if not isinstance(preset_raw, list):
            raise ValidationError("视图 presetRules 必须是数组")
        preset_rules = []
        seen_preset: set[str] = set()
        for item in preset_raw:
            if not isinstance(item, dict):
                raise ValidationError("视图 presetRules 每项必须是对象")
            key = str(item.get("field") or "")
            if key not in SYSTEM_FILTER_KEYS and not _custom_key_allowed(
                key, custom_keys
            ):
                raise ValidationError(f"视图 presetRules.field 非法: {key}")
            if key in seen_preset:
                raise ValidationError(f"视图 presetRules.field 重复: {key}")
            seen_preset.add(key)
            preset_rules.append({"field": key, "value": str(item.get("value") or "")})
        if len(preset_rules) > MAX_PRESET_RULES:
            raise ValidationError(
                f"视图 presetRules 最多 {MAX_PRESET_RULES} 条"
            )

    columns_raw = config.get("columns")
    if columns_raw is None:
        columns: list[dict[str, Any]] = []
    else:
        if not isinstance(columns_raw, list):
            raise ValidationError("视图 columns 必须是数组")
        columns = []
        seen_columns: set[str] = set()
        for item in columns_raw:
            if not isinstance(item, dict):
                raise ValidationError("视图 columns 每项必须是对象")
            key = str(item.get("key") or "")
            if key not in SYSTEM_COLUMN_KEYS and not _custom_key_allowed(
                key, custom_keys
            ):
                raise ValidationError(f"视图 columns 包含未知字段: {key}")
            if key in seen_columns:
                raise ValidationError(f"视图 columns 字段重复: {key}")
            seen_columns.add(key)
            columns.append(
                {
                    "key": key,
                    "visible": _bool(item.get("visible"), True),
                    "pinned": _bool(item.get("pinned"), False),
                }
            )
        if len(columns) > MAX_COLUMNS:
            raise ValidationError(f"视图 columns 最多 {MAX_COLUMNS} 列")

    return {
        "schema_version": 2,
        "layout": layout,
        "density": density,
        "groupBy": group_by,
        "sortBy": sort_by,
        "sortDir": sort_dir,
        "explorer": {
            "visible": _bool(explorer_raw.get("visible"), True),
            "facetField": facet_field,
            "showTags": _bool(explorer_raw.get("showTags"), True),
        },
        "searchFields": search_fields,
        "presetRules": preset_rules,
        "columns": columns,
    }


async def _custom_field_keys(db: AsyncSession, project_id: int) -> set[str]:
    from agent_eval.services.case_workbench import fields as field_service

    return {
        field.key
        for field in await field_service.list_field_definitions(
            db, project_id=project_id
        )
    }


def strip_custom_field_references(
    config: Any, key: str
) -> tuple[Any, bool]:
    """R1-A10：移除单个软删除自定义字段在视图配置中的所有引用。

    覆盖 ``columns`` / ``searchFields`` / ``presetRules`` / ``explorer.facetField`` /
    ``groupBy``；返回 ``(归一化配置, 是否有变更)``，不修改入参。
    """
    if not isinstance(config, dict):
        return config, False
    ref = f"custom:{key}"
    next_config = dict(config)
    changed = False
    if next_config.get("groupBy") == ref:
        next_config["groupBy"] = ""
        changed = True
    explorer = next_config.get("explorer")
    if isinstance(explorer, dict) and str(explorer.get("facetField") or "") == ref:
        next_explorer = dict(explorer)
        next_explorer["facetField"] = "case_tier"
        next_config["explorer"] = next_explorer
        changed = True
    for list_key in ("searchFields", "columns", "presetRules"):
        raw = next_config.get(list_key)
        if not isinstance(raw, list):
            continue
        if list_key == "searchFields":
            filtered = [item for item in raw if str(item or "") != ref]
        elif list_key == "columns":
            filtered = [
                item
                for item in raw
                if not (isinstance(item, dict) and str(item.get("key") or "") == ref)
            ]
        else:
            filtered = [
                item
                for item in raw
                if not (isinstance(item, dict) and str(item.get("field") or "") == ref)
            ]
        if len(filtered) != len(raw):
            next_config[list_key] = filtered
            changed = True
    return next_config, changed


async def normalize_views_for_removed_field(
    db: AsyncSession,
    *,
    project_id: int,
    key: str,
    operator: str | None = None,
) -> int:
    """R1-A10：字段软删后把所有存活视图（含他人 PERSONAL 视图）配置归一化落库。"""
    changed_count = 0
    async with temporary_bypass_rls(db):
        views = (
            await db.execute(
                select(CaseSavedView).where(
                    CaseSavedView.project_id == int(project_id),
                    CaseSavedView.deleted_at.is_(None),
                )
            )
        ).scalars().all()
        for view in views:
            next_config, changed = strip_custom_field_references(
                view.config, key
            )
            if not changed:
                continue
            view.config = next_config
            view.updated_at = now()
            if operator:
                view.updated_by = operator
            changed_count += 1
        # R2-A10：他人 PERSONAL 视图在 bypass 内读改后，必须在同一 bypass 上下文内
        # flush，否则退出上下文后 ORM UPDATE 会受 RLS 限制匹配 0 行并抛 StaleDataError。
        if changed_count:
            await db.flush()
    return changed_count


def _ensure_scope(scope: str) -> str:
    next_scope = str(scope or "PERSONAL").upper()
    if next_scope not in VIEW_SCOPES:
        raise ValidationError(f"未知视图类型: {scope}")
    return next_scope


def _can_edit(view: CaseSavedView, *, user_id: int, can_update_team: bool) -> bool:
    if view.scope == "PERSONAL":
        return view.owner_user_id == user_id
    return can_update_team


async def _commit_or_conflict(db: AsyncSession, *, message: str) -> None:
    """R3-P3-03：并发唯一冲突统一映射为 409，避免冒泡成 500。"""
    try:
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        raise ConflictError(message) from exc


async def _duplicate_name(
    db: AsyncSession,
    *,
    scope: str,
    owner_user_id: int | None,
    name: str,
    project_id: int | None = None,
    exclude_id: int | None = None,
) -> bool:
    stmt = select(CaseSavedView.id).where(
        CaseSavedView.deleted_at.is_(None),
        CaseSavedView.scope == scope,
        CaseSavedView.name == name,
    )
    if project_id is not None:
        stmt = stmt.where(CaseSavedView.project_id == int(project_id))
    stmt = (
        stmt.where(CaseSavedView.owner_user_id.is_(None))
        if owner_user_id is None
        else stmt.where(CaseSavedView.owner_user_id == owner_user_id)
    )
    if exclude_id is not None:
        stmt = stmt.where(CaseSavedView.id != exclude_id)
    return (await db.execute(stmt)).scalar_one_or_none() is not None


async def list_saved_views(
    db: AsyncSession, *, user_id: int, project_id: int | None = None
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
    if project_id is not None:
        stmt = stmt.where(CaseSavedView.project_id == int(project_id))
    return list((await db.execute(stmt)).scalars().all())


async def _get_view(
    db: AsyncSession, view_id: int, *, project_id: int | None = None
) -> CaseSavedView:
    view = await db.get(CaseSavedView, view_id)
    if view is None or view.deleted_at is not None:
        raise NotFoundError("保存视图不存在或已删除")
    if project_id is not None and int(view.project_id) != int(project_id):
        raise NotFoundError("保存视图不存在或已删除")
    return view


async def get_view_for_user(
    db: AsyncSession,
    *,
    view_id: int,
    user_id: int,
    project_id: int | None = None,
) -> CaseSavedView:
    view = await _get_view(db, view_id, project_id=project_id)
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
    name = _validate_view_name(data.get("name"))
    description = _validate_view_description(data.get("description"))
    config = validate_view_config(
        data.get("config") or {},
        custom_keys=await _custom_field_keys(db, project_id),
    )
    owner_user_id = user_id if scope == "PERSONAL" else None
    if await _duplicate_name(
        db,
        scope=scope,
        owner_user_id=owner_user_id,
        name=name,
        project_id=project_id,
    ):
        raise ConflictError(f"同名视图已存在: {name}")
    view = CaseSavedView(
        project_id=int(project_id),
        owner_user_id=owner_user_id,
        scope=scope,
        name=name,
        description=description,
        config=config,
        created_by=operator,
        updated_by=operator,
    )
    db.add(view)
    try:
        await db.flush()
    except IntegrityError as exc:
        await db.rollback()
        raise ConflictError(f"同名视图已存在: {name}") from exc
    _audit(
        db,
        project_id=project_id,
        actor_id=actor_id,
        operator=operator,
        action="case_view:create",
        resource_id=view.id,
        detail={"name": name, "scope": scope},
    )
    await _commit_or_conflict(db, message=f"同名视图已存在: {name}")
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
    allow_scope_change: bool = False,
) -> CaseSavedView:
    view = await get_view_for_user(
        db, view_id=view_id, user_id=user_id, project_id=project_id
    )
    if not _can_edit(view, user_id=user_id, can_update_team=can_update_team):
        raise ForbiddenError("没有权限修改该保存视图")
    if "name" in data:
        name = _validate_view_name(data.get("name"))
        if await _duplicate_name(
            db,
            scope=view.scope,
            owner_user_id=view.owner_user_id,
            name=name,
            project_id=project_id,
            exclude_id=view.id,
        ):
            raise ConflictError(f"同名视图已存在: {name}")
        view.name = name
    if "description" in data:
        view.description = _validate_view_description(data.get("description"))
    if "config" in data:
        view.config = validate_view_config(
            data.get("config") or {},
            custom_keys=await _custom_field_keys(db, project_id),
        )
    if "scope" in data:
        next_scope = _ensure_scope(str(data.get("scope")))
        if next_scope != view.scope:
            if not allow_scope_change:
                # P1-01：TEAM <-> PERSONAL 属于共享资产迁移，必须显式确认。
                raise ConflictError("修改共享范围需要显式确认")
            if next_scope == "TEAM" and not can_update_team:
                raise ForbiddenError("提升为团队视图需要 case:update 权限")
            if await _duplicate_name(
                db,
                scope=next_scope,
                owner_user_id=user_id if next_scope == "PERSONAL" else None,
                name=view.name,
                project_id=project_id,
                exclude_id=view.id,
            ):
                raise ConflictError(f"同名视图已存在: {view.name}")
            view.scope = next_scope
            view.owner_user_id = user_id if next_scope == "PERSONAL" else None
            # TEAM -> PERSONAL 后，其他用户指向该视图的默认指针立即失效；
            # 先物理清理，避免 GET /views/default 反复返回空壳记录。
            if next_scope == "PERSONAL":
                # R2-P2-06：个人视图 RLS 已按 user 收敛，跨用户清理默认指针
                # 必须走受控 bypass；同时显式限定当前项目，避免越项目误删。
                async with temporary_bypass_rls(db):
                    await db.execute(
                        delete(CaseViewDefault).where(
                            CaseViewDefault.view_id == view.id,
                            CaseViewDefault.project_id == int(project_id),
                            CaseViewDefault.user_id != user_id,
                        )
                    )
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
    await _commit_or_conflict(db, message=f"同名视图已存在: {view.name}")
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
    view = await get_view_for_user(
        db, view_id=view_id, user_id=user_id, project_id=project_id
    )
    if not _can_edit(view, user_id=user_id, can_update_team=can_update_team):
        raise ForbiddenError("没有权限删除该保存视图")
    view.deleted_at = now()
    view.updated_by = operator
    # P3-5：软删除视图时同步清理所有用户的默认视图指针，避免悬空 404。
    # R2-P2-06：跨用户清理必须走受控 bypass，并限定当前项目。
    async with temporary_bypass_rls(db):
        await db.execute(
            delete(CaseViewDefault).where(
                CaseViewDefault.view_id == view.id,
                CaseViewDefault.project_id == int(project_id),
            )
        )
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
    source = await get_view_for_user(
        db, view_id=view_id, user_id=user_id, project_id=project_id
    )
    scope = source.scope if source.scope == "PERSONAL" or can_update_team else "PERSONAL"
    name = f"{source.name} 副本"
    index = 2
    while await _duplicate_name(
        db,
        scope=scope,
        owner_user_id=user_id if scope == "PERSONAL" else None,
        name=name,
        project_id=project_id,
    ):
        name = f"{source.name} 副本 {index}"
        index += 1
    view = CaseSavedView(
        project_id=int(project_id),
        owner_user_id=user_id if scope == "PERSONAL" else None,
        scope=scope,
        name=name,
        description=source.description,
        config=validate_view_config(
            dict(source.config or {}),
            custom_keys=await _custom_field_keys(db, project_id),
        ),
        created_by=operator,
        updated_by=operator,
    )
    db.add(view)
    try:
        await db.flush()
    except IntegrityError as exc:
        await db.rollback()
        raise ConflictError(f"同名视图已存在: {name}") from exc
    _audit(
        db,
        project_id=project_id,
        actor_id=actor_id,
        operator=operator,
        action="case_view:copy",
        resource_id=view.id,
        detail={"source_id": source.id, "name": name, "scope": scope},
    )
    await _commit_or_conflict(db, message=f"同名视图已存在: {name}")
    await db.refresh(view)
    return view


async def get_default_view_id(
    db: AsyncSession, *, user_id: int, project_id: int | None = None
) -> int | None:
    """返回当前用户仍然可见的默认视图；视图被删除/转为他人个人视图时返回 None。"""
    stmt = (
        select(CaseViewDefault.view_id)
        .join(CaseSavedView, CaseSavedView.id == CaseViewDefault.view_id)
        .where(
            CaseViewDefault.user_id == user_id,
            CaseSavedView.deleted_at.is_(None),
            or_(
                CaseSavedView.scope == "TEAM",
                and_(
                    CaseSavedView.scope == "PERSONAL",
                    CaseSavedView.owner_user_id == user_id,
                ),
            ),
        )
    )
    if project_id is not None:
        stmt = stmt.where(
            CaseViewDefault.project_id == int(project_id),
            CaseSavedView.project_id == int(project_id),
        )
    return await db.scalar(stmt)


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
        await get_view_for_user(
            db, view_id=view_id, user_id=user_id, project_id=project_id
        )
    default = await db.scalar(
        select(CaseViewDefault).where(
            CaseViewDefault.user_id == user_id,
            CaseViewDefault.project_id == int(project_id),
        )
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
    await _commit_or_conflict(
        db, message="默认视图已被并发修改，请刷新后重试"
    )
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
        "name": _validate_view_name(payload.get("name")),
        "description": _validate_view_description(payload.get("description")),
        "scope": _ensure_scope(str(payload.get("scope") or "PERSONAL")),
        "config": validate_view_config(payload.get("config") or {}),
    }