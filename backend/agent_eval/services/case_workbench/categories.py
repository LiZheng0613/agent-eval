"""ARCH-010 用例分类树：物化路径维护、拖拽移动与删除迁移策略。"""

from __future__ import annotations

from typing import Any, Literal

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from agent_eval.core.exceptions import ConflictError, NotFoundError, ValidationError
from agent_eval.db.base import now
from agent_eval.models.case_workbench import CaseCategory
from agent_eval.models.test_case import TestCase
from agent_eval.models.user import SysAuditLog

MAX_CATEGORY_DEPTH = 5
DeleteStrategy = Literal["uncategorize", "move_parent", "move_target"]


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
            resource="case_category",
            resource_id=str(resource_id) if resource_id is not None else None,
            success=True,
            detail=detail,
        )
    )


async def _get_category(
    db: AsyncSession, category_id: int, *, include_deleted: bool = False
) -> CaseCategory:
    category = await db.get(CaseCategory, category_id)
    if category is None or (category.deleted_at is not None and not include_deleted):
        raise NotFoundError("用例分类不存在或已删除")
    return category


async def _sibling_duplicate(
    db: AsyncSession,
    *,
    parent_id: int | None,
    name: str,
    exclude_id: int | None = None,
) -> bool:
    stmt = select(CaseCategory.id).where(
        CaseCategory.deleted_at.is_(None),
        CaseCategory.name == name,
    )
    stmt = (
        stmt.where(CaseCategory.parent_id.is_(None))
        if parent_id is None
        else stmt.where(CaseCategory.parent_id == parent_id)
    )
    if exclude_id is not None:
        stmt = stmt.where(CaseCategory.id != exclude_id)
    return (await db.execute(stmt)).scalar_one_or_none() is not None


async def list_categories(db: AsyncSession) -> list[dict[str, Any]]:
    """返回扁平分类列表（含直接关联用例数），由前端组装树。"""
    categories = list(
        (
            await db.execute(
                select(CaseCategory)
                .where(CaseCategory.deleted_at.is_(None))
                .order_by(
                    CaseCategory.parent_id.asc().nullsfirst(),
                    CaseCategory.sort_order.asc(),
                    CaseCategory.id.asc(),
                )
            )
        )
        .scalars()
        .all()
    )
    counts: dict[int, int] = {}
    if categories:
        rows = (
            await db.execute(
                select(TestCase.category_id, func.count(TestCase.id))
                .where(
                    TestCase.deleted_at.is_(None),
                    TestCase.category_id.in_([item.id for item in categories]),
                )
                .group_by(TestCase.category_id)
            )
        ).all()
        counts = {int(row[0]): int(row[1]) for row in rows if row[0] is not None}
    return [
        {
            "id": item.id,
            "parent_id": item.parent_id,
            "name": item.name,
            "path": item.path,
            "depth": item.depth,
            "sort_order": item.sort_order,
            "color": item.color,
            "case_count": counts.get(item.id, 0),
            "created_at": item.created_at,
            "updated_at": item.updated_at,
        }
        for item in categories
    ]


async def resolve_category_paths(
    db: AsyncSession,
    paths: set[str],
    *,
    operator: str,
    project_id: int | None = None,
) -> tuple[dict[str, int], list[str]]:
    """把 ``业务线 / 账单 / 退款`` 形式的路径解析为分类 ID。

    不存在的分类会在当前事务内自动创建（不提交），由调用方决定是否随导入
    一起提交；返回 ``(path -> id, 新建路径列表)``。
    """
    if not paths:
        return {}, []
    existing = list(
        (
            await db.execute(
                select(CaseCategory).where(CaseCategory.deleted_at.is_(None))
            )
        )
        .scalars()
        .all()
    )
    by_parent_name: dict[tuple[int, str], CaseCategory] = {
        ((int(item.parent_id) if item.parent_id is not None else 0), item.name): item
        for item in existing
    }
    result: dict[str, int] = {}
    created_paths: list[str] = []
    for raw_path in sorted(paths):
        text = str(raw_path or "").strip().strip("/")
        if not text:
            continue
        segments = [part.strip() for part in text.split("/") if part.strip()]
        if not segments:
            continue
        if len(segments) > MAX_CATEGORY_DEPTH:
            raise ValidationError(f"分类路径超过 {MAX_CATEGORY_DEPTH} 级: {raw_path}")
        parent: CaseCategory | None = None
        for segment in segments:
            key = (parent.id if parent is not None else 0, segment)
            node = by_parent_name.get(key)
            if node is None:
                node = CaseCategory(
                    project_id=int(project_id) if project_id is not None else None,
                    parent_id=parent.id if parent is not None else None,
                    name=segment,
                    path="",
                    depth=(int(parent.depth) + 1) if parent is not None else 1,
                    sort_order=0,
                    created_by=operator,
                    updated_by=operator,
                )
                db.add(node)
                await db.flush()
                prefix = parent.path if parent is not None else "/"
                node.path = f"{prefix}{node.id}/"
                by_parent_name[key] = node
                created_paths.append("/".join(segments[: node.depth]))
            parent = node
        if parent is not None:
            result[str(raw_path)] = parent.id
    await db.flush()
    return result, created_paths


async def category_path_map(db: AsyncSession) -> dict[int, str]:
    """一次性加载分类并拼出 ``一级 / 二级`` 展示路径，避免逐行查询。"""
    rows = (
        await db.execute(
            select(
                CaseCategory.id,
                CaseCategory.parent_id,
                CaseCategory.name,
            ).where(CaseCategory.deleted_at.is_(None))
        )
    ).all()
    parents = {int(row[0]): (row[1], str(row[2])) for row in rows}
    cache: dict[int, str] = {}

    def resolve(category_id: int, guard: set[int]) -> str:
        if category_id in cache:
            return cache[category_id]
        if category_id in guard:
            return ""
        parent_id, name = parents.get(category_id, (None, ""))
        if not name:
            return ""
        guard.add(category_id)
        prefix = resolve(int(parent_id), guard) if parent_id is not None else ""
        guard.discard(category_id)
        value = f"{prefix} / {name}" if prefix else name
        cache[category_id] = value
        return value

    for category_id in parents:
        resolve(category_id, set())
    return cache


async def create_category(
    db: AsyncSession,
    *,
    name: str,
    parent_id: int | None = None,
    color: str | None = None,
    sort_order: int | None = None,
    project_id: int,
    operator: str,
    actor_id: int | None = None,
) -> CaseCategory:
    name = (name or "").strip()
    if not name:
        raise ValidationError("分类名称不能为空")
    parent = await _get_category(db, parent_id) if parent_id is not None else None
    depth = 1 if parent is None else int(parent.depth) + 1
    if depth > MAX_CATEGORY_DEPTH:
        raise ValidationError(f"分类最多支持 {MAX_CATEGORY_DEPTH} 级")
    if await _sibling_duplicate(db, parent_id=parent_id, name=name):
        raise ConflictError(f"同级分类已存在: {name}")
    if sort_order is None:
        max_sort = (
            await db.execute(
                select(func.coalesce(func.max(CaseCategory.sort_order), 0)).where(
                    CaseCategory.deleted_at.is_(None),
                    CaseCategory.parent_id.is_(None)
                    if parent_id is None
                    else CaseCategory.parent_id == parent_id,
                )
            )
        ).scalar_one()
        sort_order = int(max_sort) + 10
    category = CaseCategory(
        project_id=int(project_id),
        parent_id=parent_id,
        name=name,
        path="",
        depth=depth,
        sort_order=int(sort_order),
        color=color,
        created_by=operator,
        updated_by=operator,
    )
    db.add(category)
    await db.flush()
    prefix = parent.path if parent is not None else "/"
    category.path = f"{prefix}{category.id}/"
    _audit(
        db,
        project_id=project_id,
        actor_id=actor_id,
        operator=operator,
        action="case_category:create",
        resource_id=category.id,
        detail={"name": name, "parent_id": parent_id, "path": category.path},
    )
    await db.commit()
    await db.refresh(category)
    return category


async def update_category(
    db: AsyncSession,
    *,
    category_id: int,
    name: str | None = None,
    color: str | None = None,
    sort_order: int | None = None,
    project_id: int,
    operator: str,
    actor_id: int | None = None,
) -> CaseCategory:
    category = await _get_category(db, category_id)
    if name is not None:
        next_name = name.strip()
        if not next_name:
            raise ValidationError("分类名称不能为空")
        if next_name != category.name and await _sibling_duplicate(
            db,
            parent_id=category.parent_id,
            name=next_name,
            exclude_id=category.id,
        ):
            raise ConflictError(f"同级分类已存在: {next_name}")
        category.name = next_name
    if color is not None:
        category.color = color
    if sort_order is not None:
        category.sort_order = int(sort_order)
    category.updated_by = operator
    category.updated_at = now()
    _audit(
        db,
        project_id=project_id,
        actor_id=actor_id,
        operator=operator,
        action="case_category:update",
        resource_id=category.id,
        detail={"name": category.name},
    )
    await db.commit()
    await db.refresh(category)
    return category


async def move_category(
    db: AsyncSession,
    *,
    category_id: int,
    target_parent_id: int | None,
    project_id: int,
    operator: str,
    actor_id: int | None = None,
) -> CaseCategory:
    category = await _get_category(db, category_id)
    target = (
        await _get_category(db, target_parent_id)
        if target_parent_id is not None
        else None
    )
    if target is not None:
        if target.id == category.id:
            raise ValidationError("分类不能移动到自身")
        if str(target.path).startswith(str(category.path)):
            raise ValidationError("分类不能移动到自身或后代节点")
    max_depth = (
        await db.execute(
            select(func.coalesce(func.max(CaseCategory.depth), category.depth)).where(
                CaseCategory.deleted_at.is_(None),
                CaseCategory.path.like(f"{category.path}%"),
            )
        )
    ).scalar_one()
    new_depth = 1 if target is None else int(target.depth) + 1
    delta = new_depth - int(category.depth)
    if int(max_depth) + delta > MAX_CATEGORY_DEPTH:
        raise ValidationError(f"移动后分类深度将超过 {MAX_CATEGORY_DEPTH} 级")
    if await _sibling_duplicate(
        db,
        parent_id=target_parent_id,
        name=category.name,
        exclude_id=category.id,
    ):
        raise ConflictError(f"目标层级已存在同名分类: {category.name}")
    old_prefix = str(category.path)
    new_prefix = f"{target.path}{category.id}/" if target is not None else f"/{category.id}/"
    await db.execute(
        update(CaseCategory)
        .where(CaseCategory.deleted_at.is_(None), CaseCategory.path.like(f"{old_prefix}%"))
        .values(
            path=func.replace(CaseCategory.path, old_prefix, new_prefix),
            depth=CaseCategory.depth + delta,
        )
    )
    category.parent_id = target_parent_id
    category.path = new_prefix
    category.depth = new_depth
    category.updated_by = operator
    category.updated_at = now()
    _audit(
        db,
        project_id=project_id,
        actor_id=actor_id,
        operator=operator,
        action="case_category:move",
        resource_id=category.id,
        detail={
            "name": category.name,
            "from_path": old_prefix,
            "to_path": new_prefix,
        },
    )
    await db.commit()
    await db.refresh(category)
    return category


async def _move_subtree(
    db: AsyncSession,
    *,
    node: CaseCategory,
    target_parent: CaseCategory | None,
) -> None:
    """把 ``node`` 子树挂到 ``target_parent`` 下并批量重写路径 / 深度。"""
    old_prefix = str(node.path)
    new_depth = 1 if target_parent is None else int(target_parent.depth) + 1
    delta = new_depth - int(node.depth)
    new_prefix = (
        f"{target_parent.path}{node.id}/"
        if target_parent is not None
        else f"/{node.id}/"
    )
    await db.execute(
        update(CaseCategory)
        .where(
            CaseCategory.deleted_at.is_(None),
            CaseCategory.path.like(f"{old_prefix}%"),
        )
        .values(
            path=func.replace(CaseCategory.path, old_prefix, new_prefix),
            depth=CaseCategory.depth + delta,
        )
    )
    node.path = new_prefix
    node.depth = new_depth
    node.parent_id = target_parent.id if target_parent is not None else None


async def delete_category(
    db: AsyncSession,
    *,
    category_id: int,
    strategy: DeleteStrategy | None,
    target_category_id: int | None = None,
    project_id: int,
    operator: str,
    actor_id: int | None = None,
) -> dict[str, Any]:
    category = await _get_category(db, category_id)
    children = list(
        (
            await db.execute(
                select(CaseCategory).where(
                    CaseCategory.deleted_at.is_(None),
                    CaseCategory.parent_id == category.id,
                )
            )
        )
        .scalars()
        .all()
    )
    case_count = (
        await db.execute(
            select(func.count(TestCase.id)).where(
                TestCase.deleted_at.is_(None), TestCase.category_id == category.id
            )
        )
    ).scalar_one()
    if (children or case_count) and strategy is None:
        raise ValidationError("分类下仍有子分类或用例，请显式选择迁移策略")
    if strategy not in {None, "uncategorize", "move_parent", "move_target"}:
        raise ValidationError(f"未知迁移策略: {strategy}")
    target: CaseCategory | None = None
    if strategy == "move_target":
        if target_category_id is None:
            raise ValidationError("move_target 必须提供目标分类")
        target = await _get_category(db, target_category_id)
        if target.id == category.id or str(target.path).startswith(str(category.path)):
            raise ValidationError("目标分类不能是当前分类或其后代")

    case_target_id: int | None
    if strategy == "uncategorize":
        case_target_id = None
    elif strategy == "move_parent":
        case_target_id = category.parent_id
    elif strategy == "move_target":
        case_target_id = target.id if target is not None else None
    else:
        case_target_id = None
    if strategy == "move_parent" and category.parent_id is not None:
        # 校验父分类仍可承接（父不会被软删除）。
        await _get_category(db, category.parent_id)

    if strategy is not None and case_count:
        await db.execute(
            update(TestCase)
            .where(
                TestCase.deleted_at.is_(None),
                TestCase.category_id == category.id,
            )
            .values(category_id=case_target_id)
        )

    child_target = target if strategy == "move_target" else None
    if strategy != "move_target" and category.parent_id is not None:
        child_target = await _get_category(db, category.parent_id)
    for child in children:
        await _move_subtree(db, node=child, target_parent=child_target)

    category.deleted_at = now()
    category.updated_by = operator
    _audit(
        db,
        project_id=project_id,
        actor_id=actor_id,
        operator=operator,
        action="case_category:delete",
        resource_id=category.id,
        detail={
            "name": category.name,
            "strategy": strategy,
            "moved_cases": int(case_count),
            "moved_children": len(children),
        },
    )
    await db.commit()
    return {
        "id": category.id,
        "moved_cases": int(case_count),
        "moved_children": len(children),
    }


async def batch_categorize(
    db: AsyncSession,
    *,
    case_ids: list[int],
    category_id: int | None,
    project_id: int,
    operator: str,
    actor_id: int | None = None,
) -> int:
    if not case_ids:
        raise ValidationError("请至少选择一条用例")
    if category_id is not None:
        await _get_category(db, category_id)
    result = await db.execute(
        update(TestCase)
        .where(TestCase.deleted_at.is_(None), TestCase.id.in_(case_ids))
        .values(category_id=category_id, updated_by=operator)
    )
    moved = int(result.rowcount or 0)
    _audit(
        db,
        project_id=project_id,
        actor_id=actor_id,
        operator=operator,
        action="case_category:batch_categorize",
        resource_id=str(category_id) if category_id is not None else "uncategorized",
        detail={"case_ids": case_ids[:200], "moved": moved},
    )
    await db.commit()
    return moved