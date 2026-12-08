"""ARCH-010 用例资产工作台 REST API（静态路由，必须先于 ``/cases/{case_id}`` 注册）。"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, Query
from sqlalchemy.ext.asyncio import AsyncSession

from agent_eval.core.authz import (
    effective_permissions,
    get_current_project,
    require_module_access,
    require_permission,
)
from agent_eval.core.context import CurrentUser, ProjectInfo
from agent_eval.core.security import get_current_user
from agent_eval.db.session import get_db
from agent_eval.schemas.case_workbench import (
    BatchCategorizeRequest,
    BatchCategorizeResult,
    CategoryCreate,
    CategoryDeleteRequest,
    CategoryDeleteResult,
    CategoryMoveRequest,
    CategoryOut,
    CategoryUpdate,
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
from agent_eval.services.case_workbench import categories as category_service
from agent_eval.services.case_workbench import fields as field_service
from agent_eval.services.case_workbench import views as view_service

router = APIRouter(
    prefix="/cases",
    tags=["用例资产工作台"],
    dependencies=[
        Depends(get_current_project),
        Depends(require_module_access("case:read", ("case:update",))),
    ],
)

_CAN_UPDATE = "case:update"


def _can_update_team(user: CurrentUser) -> bool:
    return _CAN_UPDATE in effective_permissions(user)


# ---------------------------------------------------------------------- #
# 分类树
# ---------------------------------------------------------------------- #
@router.get("/categories", response_model=list[CategoryOut], summary="分类树")
async def list_categories(db: AsyncSession = Depends(get_db)) -> list[CategoryOut]:
    return [CategoryOut(**item) for item in await category_service.list_categories(db)]


@router.post(
    "/categories",
    response_model=CategoryOut,
    summary="创建分类",
    dependencies=[Depends(require_permission(_CAN_UPDATE))],
)
async def create_category(
    payload: CategoryCreate,
    db: AsyncSession = Depends(get_db),
    user: CurrentUser = Depends(get_current_user),
    project: ProjectInfo = Depends(get_current_project),
) -> CategoryOut:
    category = await category_service.create_category(
        db,
        name=payload.name,
        parent_id=payload.parent_id,
        color=payload.color,
        sort_order=payload.sort_order,
        project_id=project.id,
        operator=user.username,
        actor_id=user.id,
    )
    return CategoryOut(
        id=category.id,
        parent_id=category.parent_id,
        name=category.name,
        path=category.path,
        depth=category.depth,
        sort_order=category.sort_order,
        color=category.color,
        created_at=category.created_at,
        updated_at=category.updated_at,
    )


@router.patch(
    "/categories/{category_id}",
    response_model=CategoryOut,
    summary="重命名 / 更新分类",
    dependencies=[Depends(require_permission(_CAN_UPDATE))],
)
async def update_category(
    category_id: int,
    payload: CategoryUpdate,
    db: AsyncSession = Depends(get_db),
    user: CurrentUser = Depends(get_current_user),
    project: ProjectInfo = Depends(get_current_project),
) -> CategoryOut:
    category = await category_service.update_category(
        db,
        category_id=category_id,
        name=payload.name,
        color=payload.color,
        sort_order=payload.sort_order,
        project_id=project.id,
        operator=user.username,
        actor_id=user.id,
    )
    counts = {
        int(item["id"]): int(item["case_count"])
        for item in await category_service.list_categories(db)
    }
    return CategoryOut(
        id=category.id,
        parent_id=category.parent_id,
        name=category.name,
        path=category.path,
        depth=category.depth,
        sort_order=category.sort_order,
        color=category.color,
        case_count=counts.get(category.id, 0),
        created_at=category.created_at,
        updated_at=category.updated_at,
    )


@router.post(
    "/categories/{category_id}/move",
    response_model=CategoryOut,
    summary="移动分类子树",
    dependencies=[Depends(require_permission(_CAN_UPDATE))],
)
async def move_category(
    category_id: int,
    payload: CategoryMoveRequest,
    db: AsyncSession = Depends(get_db),
    user: CurrentUser = Depends(get_current_user),
    project: ProjectInfo = Depends(get_current_project),
) -> CategoryOut:
    category = await category_service.move_category(
        db,
        category_id=category_id,
        target_parent_id=payload.target_parent_id,
        project_id=project.id,
        operator=user.username,
        actor_id=user.id,
    )
    counts = {
        int(item["id"]): int(item["case_count"])
        for item in await category_service.list_categories(db)
    }
    return CategoryOut(
        id=category.id,
        parent_id=category.parent_id,
        name=category.name,
        path=category.path,
        depth=category.depth,
        sort_order=category.sort_order,
        color=category.color,
        case_count=counts.get(category.id, 0),
        created_at=category.created_at,
        updated_at=category.updated_at,
    )


@router.delete(
    "/categories/{category_id}",
    response_model=CategoryDeleteResult,
    summary="删除分类（显式迁移策略）",
    dependencies=[Depends(require_permission(_CAN_UPDATE))],
)
async def delete_category(
    category_id: int,
    payload: CategoryDeleteRequest,
    db: AsyncSession = Depends(get_db),
    user: CurrentUser = Depends(get_current_user),
    project: ProjectInfo = Depends(get_current_project),
) -> CategoryDeleteResult:
    result = await category_service.delete_category(
        db,
        category_id=category_id,
        strategy=payload.strategy,
        target_category_id=payload.target_category_id,
        project_id=project.id,
        operator=user.username,
        actor_id=user.id,
    )
    return CategoryDeleteResult(**result)


@router.post(
    "/batch-categorize",
    response_model=BatchCategorizeResult,
    summary="批量归类",
    dependencies=[Depends(require_permission(_CAN_UPDATE))],
)
async def batch_categorize(
    payload: BatchCategorizeRequest,
    db: AsyncSession = Depends(get_db),
    user: CurrentUser = Depends(get_current_user),
    project: ProjectInfo = Depends(get_current_project),
) -> BatchCategorizeResult:
    moved = await category_service.batch_categorize(
        db,
        case_ids=payload.case_ids,
        category_id=payload.category_id,
        project_id=project.id,
        operator=user.username,
        actor_id=user.id,
    )
    return BatchCategorizeResult(moved=moved, category_id=payload.category_id)


# ---------------------------------------------------------------------- #
# 自定义字段
# ---------------------------------------------------------------------- #
@router.get("/fields", response_model=list[FieldDefinitionOut], summary="自定义字段目录")
async def list_fields(db: AsyncSession = Depends(get_db)) -> list[FieldDefinitionOut]:
    return [
        FieldDefinitionOut.model_validate(item)
        for item in await field_service.list_field_definitions(db)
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
) -> list[SavedViewOut]:
    views = await view_service.list_saved_views(db, user_id=user.id)
    default_id = await view_service.get_default_view_id(db, user_id=user.id)
    return [_view_out(view, default_view_id=default_id) for view in views]


@router.get("/views/default", summary="当前用户默认视图")
async def get_default_view(
    db: AsyncSession = Depends(get_db),
    user: CurrentUser = Depends(get_current_user),
) -> dict[str, Any]:
    view_id = await view_service.get_default_view_id(db, user_id=user.id)
    if view_id is None:
        return {"view_id": None}
    view = await view_service.get_view_for_user(db, view_id=view_id, user_id=user.id)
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


@router.post(
    "/views/import",
    response_model=SavedViewOut,
    summary="导入保存视图 JSON",
)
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


@router.get("/views/{view_id}/export", response_model=ViewExportOut, summary="导出保存视图 JSON")
async def export_view(
    view_id: int,
    db: AsyncSession = Depends(get_db),
    user: CurrentUser = Depends(get_current_user),
) -> ViewExportOut:
    view = await view_service.get_view_for_user(db, view_id=view_id, user_id=user.id)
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