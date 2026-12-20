"""ARCH-010 v2.0 用例资产工作台 REST API。

静态路由（``/cases/facets``、``/cases/fields*``、``/cases/views*``、
``/cases/batch-fields``）必须先于 ``/cases/{case_id}`` 注册。
"""

from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, Depends, Query
from sqlalchemy import String, and_, cast, func, literal, select, true
from sqlalchemy import case as sql_case
from sqlalchemy.ext.asyncio import AsyncSession

from agent_eval.core.audit import fit_audit_value, sanitize_audit_detail
from agent_eval.core.authz import (
    effective_permissions,
    get_current_project,
    require_module_access,
    require_permission,
)
from agent_eval.core.context import CurrentUser, ProjectInfo
from agent_eval.core.exceptions import ValidationError
from agent_eval.core.security import get_current_user
from agent_eval.db.base import now
from agent_eval.db.session import get_db
from agent_eval.models.case_workbench import CaseExecutionStat
from agent_eval.models.enums import RevisionChangeType
from agent_eval.models.test_case import TestCase, TestCaseRevision
from agent_eval.models.user import SysAuditLog
from agent_eval.schemas.case_workbench import (
    BatchFieldsRequest,
    BatchFieldsResult,
    CaseFacetsOut,
    FacetItem,
    FacetTagItem,
    FieldDefinitionCreate,
    FieldDefinitionOut,
    FieldDefinitionUpdate,
    SavedViewCreate,
    SavedViewOut,
    SavedViewUpdate,
    ViewDefaultUpdate,
    ViewExportOut,
    ViewImportRequest,
)
from agent_eval.services.case_workbench import fields as field_service
from agent_eval.services.case_workbench import views as view_service
from agent_eval.services.case_workbench.exec_stats import exec_status_sql
from agent_eval.services.revision.snapshot import (
    build_snapshot,
    review_invalidated,
)

router = APIRouter(
    prefix="/cases",
    tags=["用例资产工作台"],
    dependencies=[
        Depends(get_current_project),
        # 读权限用户也可维护本人 PERSONAL 视图 / 默认视图；
        # 字段写接口与 TEAM 视图由路由 / service 层继续要求 case:update。
        Depends(require_module_access("case:read", ("case:update", "case:read"))),
    ],
)

_CAN_UPDATE = "case:update"
_SYSTEM_FACET_FIELDS = {
    "case_tier",
    "status",
    "priority",
    "exec_status",
    "owner",
    "mt_domain",
    "suite_track",
}


def _can_update_team(user: CurrentUser) -> bool:
    return _CAN_UPDATE in effective_permissions(user)


# ---------------------------------------------------------------------- #
# 左侧分类与标签聚合（Facets）
# ---------------------------------------------------------------------- #
async def _tag_counts(
    db: AsyncSession, *, project_id: int
) -> list[FacetTagItem]:
    dialect = db.bind.dialect.name if db.bind is not None else "postgresql"
    base_conditions = [
        TestCase.project_id == int(project_id),
        TestCase.deleted_at.is_(None),
    ]
    if dialect == "postgresql":
        tag_alias = (
            func.json_array_elements_text(TestCase.tags)
            .table_valued("tag")
            .render_derived()
        )
        stmt = (
            select(tag_alias.c.tag, func.count())
            .select_from(TestCase)
            .join(tag_alias, true())
            .where(
                *base_conditions,
                # tags 可能是 NULL / JSON null / 非数组脏值；直接展开会让
                # json_array_elements_text 抛 ``cannot extract elements`` 导致 500。
                func.json_typeof(TestCase.tags) == "array",
                tag_alias.c.tag.is_not(None),
            )
            .group_by(tag_alias.c.tag)
            .order_by(func.count().desc(), tag_alias.c.tag.asc())
            .limit(300)
        )
        rows = (await db.execute(stmt)).all()
        return [
            FacetTagItem(tag=str(tag), count=int(count))
            for tag, count in rows
            if str(tag or "").strip()
        ]
    # 非 PostgreSQL（本地 SQLite 单测）退化为 Python 聚合。
    values = (
        await db.execute(select(TestCase.tags).where(*base_conditions))
    ).scalars().all()
    counts: dict[str, int] = {}
    for tags in values:
        if not isinstance(tags, list):
            continue
        for tag in tags:
            text = str(tag or "").strip()
            if text:
                counts[text] = counts.get(text, 0) + 1
    return [
        FacetTagItem(tag=tag, count=count)
        for tag, count in sorted(
            counts.items(), key=lambda item: (-item[1], item[0])
        )[:300]
    ]


def _facet_expression(field: str, stat: Any) -> Any:
    if field == "case_tier":
        return TestCase.case_tier
    if field == "status":
        return TestCase.status
    if field == "priority":
        return TestCase.priority
    if field == "owner":
        return func.coalesce(TestCase.owner, "未分配")
    if field == "mt_domain":
        return TestCase.mt_domain
    if field == "suite_track":
        return TestCase.suite_track
    if field == "exec_status":
        # 与列表筛选共用同一口径（D2-03：ERROR 桶按 last_status 推导，波动用例不计入 PASS/FAIL）。
        return exec_status_sql(stat)
    if field.startswith("custom:"):
        return TestCase.custom_fields[field[len("custom:") :]].as_string()
    raise ValidationError(f"不支持的 facet_field: {field}")


@router.get("/multi-turn-presets", summary="只读客服多轮场景预设模板库")
async def get_multi_turn_presets() -> list[dict[str, Any]]:
    from agent_eval.services.author.cs_presets import list_cs_multi_turn_presets

    return list_cs_multi_turn_presets()


@router.get("/facets", response_model=CaseFacetsOut, summary="左侧维度与标签聚合")
async def get_case_facets(
    facet_field: str = Query(default="case_tier", description="聚合维度"),
    exec_env_id: Annotated[
        int | None,
        Query(ge=0, description="执行环境口径；None 或 0 查全正式环境汇总"),
    ] = None,
    db: AsyncSession = Depends(get_db),
    project: ProjectInfo = Depends(get_current_project),
) -> CaseFacetsOut:
    field = facet_field.strip() or "case_tier"
    facet_field_def: Any | None = None
    if field not in _SYSTEM_FACET_FIELDS:
        if not field.startswith("custom:"):
            raise ValidationError(f"不支持的 facet_field: {facet_field}")
        key = field[len("custom:") :]
        for item in await field_service.list_field_definitions(
            db, project_id=project.id
        ):
            if item.key == key:
                facet_field_def = item
                break
        if facet_field_def is None:
            raise ValidationError(f"未定义的自定义字段: {key}")

    stat = CaseExecutionStat
    exec_scope = int(exec_env_id) if exec_env_id else 0
    join_condition = and_(
        stat.case_id == TestCase.id,
        stat.project_id == TestCase.project_id,
        # R1-D04：按当前所选执行环境口径聚合；未传默认 0（全正式环境汇总）。
        stat.env_scope_key == exec_scope,
    )
    base_conditions = [
        TestCase.project_id == int(project.id),
        TestCase.deleted_at.is_(None),
    ]
    dialect = db.bind.dialect.name if db.bind is not None else "postgresql"
    is_multi_select = (
        facet_field_def is not None
        and str(facet_field_def.field_type or "").upper() == "MULTI_SELECT"
    )
    if is_multi_select and dialect == "postgresql":
        # R2-A14：MULTI_SELECT 分面按单个选项展开聚合（与列表 OR 包含筛选严格一致），
        # 空数组 / NULL / 非数组脏值统一归入“未设置”哨兵桶；同一用例重复选项去重计数。
        from sqlalchemy.dialects.postgresql import JSONB

        key = field[len("custom:") :]
        raw_expr = cast(TestCase.custom_fields[key], JSONB)
        safe_array = sql_case(
            (func.jsonb_typeof(raw_expr) == "array", raw_expr),
            else_=cast(literal("[]"), JSONB),
        )
        elem = (
            func.jsonb_array_elements_text(safe_array)
            .table_valued("value")
            .render_derived()
        )
        value_expr = func.coalesce(
            func.nullif(func.btrim(elem.c.value), ""), "未设置"
        )
        count_expr = func.count(func.distinct(TestCase.id))
        stmt = (
            select(value_expr.label("value"), count_expr)
            .select_from(TestCase)
            .outerjoin(stat, join_condition)
            .outerjoin(elem, true())
            .where(*base_conditions)
            .group_by(value_expr)
            .order_by(count_expr.desc(), value_expr.asc())
            .limit(200)
        )
        rows = (await db.execute(stmt)).all()
        items = [
            FacetItem(value=str(value or "未设置"), count=int(count))
            for value, count in rows
        ]
    elif is_multi_select:
        # 非 PostgreSQL（本地 SQLite 单测）退化为 Python 聚合。
        key = field[len("custom:") :]
        raw_values = (
            await db.execute(
                select(TestCase.custom_fields).where(*base_conditions)
            )
        ).scalars().all()
        counts: dict[str, int] = {}
        for custom_fields in raw_values:
            raw = (custom_fields or {}).get(key) if isinstance(custom_fields, dict) else None
            if not isinstance(raw, list) or not raw:
                counts["未设置"] = counts.get("未设置", 0) + 1
                continue
            seen_values: set[str] = set()
            for item in raw:
                text = str(item or "").strip()
                if text:
                    seen_values.add(text)
            if not seen_values:
                counts["未设置"] = counts.get("未设置", 0) + 1
                continue
            for text in seen_values:
                counts[text] = counts.get(text, 0) + 1
        items = [
            FacetItem(value=value, count=count)
            for value, count in sorted(
                counts.items(), key=lambda item: (-item[1], item[0])
            )[:200]
        ]
    else:
        expression = _facet_expression(field, stat)
        value_expr = func.coalesce(cast(expression, String), "未设置")
        stmt = (
            select(value_expr.label("value"), func.count())
            .select_from(TestCase)
            .outerjoin(stat, join_condition)
            .where(*base_conditions)
            .group_by(value_expr)
            .order_by(func.count().desc(), value_expr.asc())
            .limit(200)
        )
        rows = (await db.execute(stmt)).all()
        items = [
            FacetItem(value=str(value or "未设置"), count=int(count))
            for value, count in rows
        ]
    total = int(
        (
            await db.execute(
                select(func.count())
                .select_from(TestCase)
                .where(*base_conditions)
            )
        ).scalar_one()
        or 0
    )
    tags = await _tag_counts(db, project_id=project.id)
    return CaseFacetsOut(facet_field=field, items=items, tags=tags, total=total)


# ---------------------------------------------------------------------- #
# 自定义字段
# ---------------------------------------------------------------------- #
@router.get("/fields", response_model=list[FieldDefinitionOut], summary="自定义字段目录")
async def list_fields(
    db: AsyncSession = Depends(get_db),
    project: ProjectInfo = Depends(get_current_project),
) -> list[FieldDefinitionOut]:
    return [
        FieldDefinitionOut.model_validate(item)
        for item in await field_service.list_field_definitions(
            db, project_id=project.id
        )
    ]


@router.post(
    "/fields",
    response_model=FieldDefinitionOut,
    summary="新建自定义字段",
    dependencies=[Depends(require_permission(_CAN_UPDATE))],
)
async def create_field(
    payload: FieldDefinitionCreate,
    db: AsyncSession = Depends(get_db),
    user: CurrentUser = Depends(get_current_user),
    project: ProjectInfo = Depends(get_current_project),
) -> FieldDefinitionOut:
    field = await field_service.create_field_definition(
        db,
        data=payload.model_dump(),
        project_id=project.id,
        operator=user.username,
        actor_id=user.id,
    )
    return FieldDefinitionOut.model_validate(field)


@router.put(
    "/fields/{field_id}",
    response_model=FieldDefinitionOut,
    summary="更新自定义字段",
    dependencies=[Depends(require_permission(_CAN_UPDATE))],
)
@router.patch(
    "/fields/{field_id}",
    response_model=FieldDefinitionOut,
    summary="增量更新自定义字段",
    dependencies=[Depends(require_permission(_CAN_UPDATE))],
)
async def update_field(
    field_id: int,
    payload: FieldDefinitionUpdate,
    db: AsyncSession = Depends(get_db),
    user: CurrentUser = Depends(get_current_user),
    project: ProjectInfo = Depends(get_current_project),
) -> FieldDefinitionOut:
    field = await field_service.update_field_definition(
        db,
        field_id=field_id,
        data=payload.model_dump(exclude_unset=True),
        project_id=project.id,
        operator=user.username,
        actor_id=user.id,
    )
    return FieldDefinitionOut.model_validate(field)


@router.delete(
    "/fields/{field_id}",
    summary="软删除自定义字段",
    dependencies=[Depends(require_permission(_CAN_UPDATE))],
)
async def delete_field(
    field_id: int,
    db: AsyncSession = Depends(get_db),
    user: CurrentUser = Depends(get_current_user),
    project: ProjectInfo = Depends(get_current_project),
) -> dict[str, Any]:
    await field_service.delete_field_definition(
        db,
        field_id=field_id,
        project_id=project.id,
        operator=user.username,
        actor_id=user.id,
    )
    return {"id": field_id, "deleted": True}


# ---------------------------------------------------------------------- #
# 保存视图
# ---------------------------------------------------------------------- #
def _view_out(view: Any, *, default_view_id: int | None = None) -> SavedViewOut:
    data = SavedViewOut.model_validate(view)
    data.is_default = default_view_id is not None and view.id == default_view_id
    return data


@router.get("/views", response_model=list[SavedViewOut], summary="保存视图列表")
async def list_views(
    db: AsyncSession = Depends(get_db),
    user: CurrentUser = Depends(get_current_user),
    project: ProjectInfo = Depends(get_current_project),
) -> list[SavedViewOut]:
    views = await view_service.list_saved_views(
        db, user_id=user.id, project_id=project.id
    )
    default_id = await view_service.get_default_view_id(
        db, user_id=user.id, project_id=project.id
    )
    return [_view_out(view, default_view_id=default_id) for view in views]


@router.get("/views/default", summary="当前用户默认视图")
async def get_default_view(
    db: AsyncSession = Depends(get_db),
    user: CurrentUser = Depends(get_current_user),
    project: ProjectInfo = Depends(get_current_project),
) -> dict[str, Any]:
    view_id = await view_service.get_default_view_id(
        db, user_id=user.id, project_id=project.id
    )
    if view_id is None:
        return {"view_id": None}
    view = await view_service.get_view_for_user(
        db, view_id=view_id, user_id=user.id, project_id=project.id
    )
    return {"view_id": view_id, "view": _view_out(view, default_view_id=view_id)}


@router.put("/views/default", summary="设置个人默认视图")
async def set_default_view(
    payload: ViewDefaultUpdate,
    db: AsyncSession = Depends(get_db),
    user: CurrentUser = Depends(get_current_user),
    project: ProjectInfo = Depends(get_current_project),
) -> dict[str, Any]:
    view_id = await view_service.set_default_view(
        db,
        user_id=user.id,
        view_id=payload.view_id,
        operator=user.username,
        project_id=project.id,
        actor_id=user.id,
    )
    return {"view_id": view_id}


@router.post("/views/import", response_model=SavedViewOut, summary="导入保存视图 JSON")
async def import_view(
    payload: ViewImportRequest,
    scope: str | None = Query(default=None),
    db: AsyncSession = Depends(get_db),
    user: CurrentUser = Depends(get_current_user),
    project: ProjectInfo = Depends(get_current_project),
) -> SavedViewOut:
    data = view_service.parse_view_payload(payload.payload)
    if scope:
        data["scope"] = scope.upper()
    view = await view_service.create_saved_view(
        db,
        data=data,
        user_id=user.id,
        operator=user.username,
        can_update_team=_can_update_team(user),
        project_id=project.id,
        actor_id=user.id,
    )
    return _view_out(view)


@router.get(
    "/views/{view_id}/export", response_model=ViewExportOut, summary="导出保存视图 JSON"
)
async def export_view(
    view_id: int,
    db: AsyncSession = Depends(get_db),
    user: CurrentUser = Depends(get_current_user),
    project: ProjectInfo = Depends(get_current_project),
) -> ViewExportOut:
    view = await view_service.get_view_for_user(
        db, view_id=view_id, user_id=user.id, project_id=project.id
    )
    return ViewExportOut(payload=view_service.export_view_payload(view))


@router.post("/views/{view_id}/copy", response_model=SavedViewOut, summary="复制保存视图")
async def copy_view(
    view_id: int,
    db: AsyncSession = Depends(get_db),
    user: CurrentUser = Depends(get_current_user),
    project: ProjectInfo = Depends(get_current_project),
) -> SavedViewOut:
    view = await view_service.copy_saved_view(
        db,
        view_id=view_id,
        user_id=user.id,
        operator=user.username,
        can_update_team=_can_update_team(user),
        project_id=project.id,
        actor_id=user.id,
    )
    return _view_out(view)


@router.post("/views", response_model=SavedViewOut, summary="新建保存视图")
async def create_view(
    payload: SavedViewCreate,
    db: AsyncSession = Depends(get_db),
    user: CurrentUser = Depends(get_current_user),
    project: ProjectInfo = Depends(get_current_project),
) -> SavedViewOut:
    view = await view_service.create_saved_view(
        db,
        data=payload.model_dump(),
        user_id=user.id,
        operator=user.username,
        can_update_team=_can_update_team(user),
        project_id=project.id,
        actor_id=user.id,
    )
    return _view_out(view)


@router.put("/views/{view_id}", response_model=SavedViewOut, summary="更新保存视图")
async def update_view(
    view_id: int,
    payload: SavedViewUpdate,
    db: AsyncSession = Depends(get_db),
    user: CurrentUser = Depends(get_current_user),
    project: ProjectInfo = Depends(get_current_project),
) -> SavedViewOut:
    view = await view_service.update_saved_view(
        db,
        view_id=view_id,
        data=payload.model_dump(exclude_unset=True),
        user_id=user.id,
        operator=user.username,
        can_update_team=_can_update_team(user),
        project_id=project.id,
        actor_id=user.id,
        allow_scope_change=payload.allow_scope_change,
    )
    return _view_out(view)


@router.delete("/views/{view_id}", summary="删除保存视图")
async def delete_view(
    view_id: int,
    db: AsyncSession = Depends(get_db),
    user: CurrentUser = Depends(get_current_user),
    project: ProjectInfo = Depends(get_current_project),
) -> dict[str, Any]:
    await view_service.delete_saved_view(
        db,
        view_id=view_id,
        user_id=user.id,
        operator=user.username,
        can_update_team=_can_update_team(user),
        project_id=project.id,
        actor_id=user.id,
    )
    return {"id": view_id, "deleted": True}


# ---------------------------------------------------------------------- #
# 批量字段 / 标签
# ---------------------------------------------------------------------- #
@router.post(
    "/batch-fields",
    response_model=BatchFieldsResult,
    summary="批量打标签 / 设置自定义字段",
    dependencies=[Depends(require_permission(_CAN_UPDATE))],
)
async def batch_fields(
    payload: BatchFieldsRequest,
    db: AsyncSession = Depends(get_db),
    user: CurrentUser = Depends(get_current_user),
    project: ProjectInfo = Depends(get_current_project),
) -> BatchFieldsResult:
    case_ids = list(dict.fromkeys(int(item) for item in payload.case_ids))
    if not case_ids:
        raise ValidationError("case_ids 不能为空")
    add_tags = list(payload.add_tags)
    remove_tags = set(payload.remove_tags)
    custom_fields = payload.custom_fields or None
    if not add_tags and not remove_tags and custom_fields is None:
        raise ValidationError("请至少提供 add_tags / remove_tags / custom_fields 之一")

    cases = list(
        (
            await db.execute(
                select(TestCase)
                .where(
                    TestCase.project_id == int(project.id),
                    TestCase.id.in_(case_ids),
                    TestCase.deleted_at.is_(None),
                )
                # 行锁避免并发批量打标互相覆盖 tags / custom_fields。
                .with_for_update()
            )
        )
        .scalars()
        .all()
    )
    if not cases:
        return BatchFieldsResult(updated=0)

    field_defs = await field_service.list_field_definitions(
        db, include_deleted=True, project_id=project.id
    )
    fields_set = sorted(custom_fields.keys()) if custom_fields else []
    updated = 0
    tags_added = 0
    tags_removed = 0
    for item in cases:
        before_snapshot = build_snapshot(item)
        previous_review_status = str(item.review_status or "").upper()
        current_tags = [str(tag) for tag in (item.tags or []) if str(tag).strip()]
        before_tags = list(current_tags)
        if add_tags:
            for tag in add_tags:
                if tag not in current_tags:
                    current_tags.append(tag)
        if remove_tags:
            kept = [tag for tag in current_tags if tag not in remove_tags]
            current_tags = kept
        if current_tags != before_tags:
            item.tags = current_tags or None
        if custom_fields is not None:
            existing_custom = dict(item.custom_fields or {})
            # R1-A08：未改动的已软删字段历史值不视为显式写入。
            incoming_keys = {
                key
                for key, value in custom_fields.items()
                if value is None
                or not field_service.strict_value_equal(
                    existing_custom.get(key), value
                )
            }
            merged_custom = dict(existing_custom)
            for key, value in custom_fields.items():
                if value is None:
                    merged_custom.pop(key, None)
                else:
                    merged_custom[key] = value
            normalized_custom = await field_service.validate_custom_fields(
                db,
                merged_custom,
                case_type=str(item.case_type),
                project_id=project.id,
                field_defs=field_defs,
                incoming_keys=incoming_keys,
            )
            # A2-02：归一化结果与现值严格相等时不重新赋值，避免 SQLAlchemy
            # 标量赋值标脏导致无实际变化的批量提交仍产生 UPDATE / 改写 updated_at。
            if not field_service.strict_value_equal(
                normalized_custom, existing_custom
            ):
                item.custom_fields = normalized_custom
        after_snapshot = build_snapshot(item)
        if before_snapshot == after_snapshot:
            # R1-A11：无实际变化时不递增版本、不写修订、不产生任何副作用。
            continue
        # R2-A19：按每条实际更新用例的最终 before/after 标签集合差值统计，
        # 同一标签同时加入/移除或加回已有标签不产生虚假计数。
        final_before_tags = {str(tag) for tag in before_tags}
        final_after_tags = {str(tag) for tag in (item.tags or [])}
        tags_added += len(final_after_tags - final_before_tags)
        tags_removed += len(final_before_tags - final_after_tags)
        invalidation_summary = ""
        if (
            previous_review_status == "APPROVED"
            and review_invalidated(before_snapshot, after_snapshot)
        ):
            item.review_status = "PENDING"
            item.reviewed_by = None
            item.dataset_version = None
            invalidation_summary = "；内容变更，评审结论自动退回待评审"
        item.updated_by = user.username
        item.updated_at = now()
        item.current_version += 1
        await db.flush()
        db.add(
            TestCaseRevision(
                case_id=item.id,
                project_id=int(item.project_id),
                version=int(item.current_version),
                change_type=RevisionChangeType.UPDATE.value,
                operator=user.username,
                summary=f"批量更新字段 / 标签{invalidation_summary}",
                snapshot=build_snapshot(item),
            )
        )
        updated += 1

    if updated == 0:
        await db.commit()
        return BatchFieldsResult(
            updated=0,
            tags_added=tags_added,
            tags_removed=tags_removed,
            fields_set=fields_set,
        )

    db.add(
        SysAuditLog(
            project_id=int(project.id),
            actor_id=user.id,
            actor_username=user.username,
            action="case:batch_fields",
            resource="test_case",
            # 完整 ID 列表已写入 detail；resource_id 只保留摘要并被裁剪到列宽内。
            resource_id=fit_audit_value(
                "resource_id",
                f"{case_ids[0]}+{len(case_ids)}",
            ),
            success=True,
            detail=sanitize_audit_detail({
                "case_count": len(cases),
                "case_ids": case_ids[:200],
                "truncated": len(case_ids) > 200,
                "add_tags": add_tags,
                "remove_tags": sorted(remove_tags),
                "fields_set": fields_set,
            }),
        )
    )
    await db.commit()
    return BatchFieldsResult(
        updated=updated,
        tags_added=tags_added,
        tags_removed=tags_removed,
        fields_set=fields_set,
    )
