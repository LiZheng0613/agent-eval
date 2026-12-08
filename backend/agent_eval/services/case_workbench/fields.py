"""ARCH-010 自定义字段定义与取值白名单校验。"""

from __future__ import annotations

import json
import re
from datetime import datetime
from typing import Any
from urllib.parse import urlparse

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from agent_eval.core.exceptions import ConflictError, NotFoundError, ValidationError
from agent_eval.db.base import now
from agent_eval.models.case_workbench import CaseFieldDefinition
from agent_eval.models.user import SysAuditLog

FIELD_TYPES: tuple[str, ...] = (
    "TEXT",
    "TEXTAREA",
    "NUMBER",
    "SELECT",
    "MULTI_SELECT",
    "DATE",
    "DATETIME",
    "USER",
    "URL",
    "BOOLEAN",
)
APPLIES_TO: tuple[str, ...] = ("ALL", "SINGLE", "STATIC_MULTI", "DYNAMIC_MULTI")
CHOICE_TYPES = {"SELECT", "MULTI_SELECT"}
MAX_ENABLED_FIELDS = 30
FIELD_KEY_PATTERN = re.compile(r"^[a-z][a-z0-9_]{1,39}$")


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
            resource="case_field_definition",
            resource_id=str(resource_id) if resource_id is not None else None,
            success=True,
            detail=detail,
        )
    )


def _normalize_options(options: Any) -> list[dict[str, Any]] | None:
    if options is None:
        return None
    if not isinstance(options, list):
        raise ValidationError("字段选项必须是数组")
    normalized: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in options:
        if not isinstance(item, dict):
            raise ValidationError("字段选项必须是对象 {value,label,color}")
        value = str(item.get("value") or "").strip()
        if not value:
            raise ValidationError("字段选项 value 不能为空")
        if value in seen:
            raise ValidationError(f"字段选项 value 重复: {value}")
        seen.add(value)
        normalized.append(
            {
                "value": value,
                "label": str(item.get("label") or value),
                "color": item.get("color"),
            }
        )
    return normalized


def _validate_definition_payload(
    *,
    key: str | None,
    field_type: str,
    options: Any,
    required: bool,
    applies_to: str,
) -> tuple[list[dict[str, Any]] | None, str]:
    field_type = (field_type or "").upper()
    if field_type not in FIELD_TYPES:
        raise ValidationError(f"不支持的字段类型: {field_type}")
    applies_to = (applies_to or "ALL").upper()
    if applies_to not in APPLIES_TO:
        raise ValidationError(f"不支持的应用范围: {applies_to}")
    if key is not None and not FIELD_KEY_PATTERN.match(key):
        raise ValidationError("字段 key 需匹配 ^[a-z][a-z0-9_]{1,39}$")
    normalized_options = _normalize_options(options)
    if field_type in CHOICE_TYPES and not normalized_options:
        raise ValidationError(f"{field_type} 字段必须提供选项")
    if field_type not in CHOICE_TYPES:
        normalized_options = None
    return normalized_options, applies_to


async def list_field_definitions(
    db: AsyncSession, *, include_deleted: bool = False
) -> list[CaseFieldDefinition]:
    stmt = select(CaseFieldDefinition).order_by(
        CaseFieldDefinition.sort_order.asc(), CaseFieldDefinition.id.asc()
    )
    if not include_deleted:
        stmt = stmt.where(CaseFieldDefinition.deleted_at.is_(None))
    return list((await db.execute(stmt)).scalars().all())


async def get_field_definition(
    db: AsyncSession, field_id: int, *, include_deleted: bool = False
) -> CaseFieldDefinition:
    field = await db.get(CaseFieldDefinition, field_id)
    if field is None or (field.deleted_at is not None and not include_deleted):
        raise NotFoundError("自定义字段不存在或已删除")
    return field


async def create_field_definition(
    db: AsyncSession,
    *,
    data: dict[str, Any],
    project_id: int,
    operator: str,
    actor_id: int | None = None,
) -> CaseFieldDefinition:
    key = str(data.get("key") or "").strip()
    label = str(data.get("label") or "").strip()
    if not key or not label:
        raise ValidationError("字段 key 与 label 均为必填")
    normalized_options, applies_to = _validate_definition_payload(
        key=key,
        field_type=str(data.get("field_type") or "TEXT"),
        options=data.get("options"),
        required=bool(data.get("required")),
        applies_to=str(data.get("applies_to") or "ALL"),
    )
    active_count = (
        await db.execute(
            select(func.count())
            .select_from(CaseFieldDefinition)
            .where(CaseFieldDefinition.deleted_at.is_(None))
        )
    ).scalar_one()
    if int(active_count) >= MAX_ENABLED_FIELDS:
        raise ValidationError(f"单项目最多启用 {MAX_ENABLED_FIELDS} 个自定义字段")
    exists = (
        await db.execute(
            select(CaseFieldDefinition.id).where(
                CaseFieldDefinition.key == key,
                CaseFieldDefinition.deleted_at.is_(None),
            )
        )
    ).scalar_one_or_none()
    if exists is not None:
        raise ConflictError(f"自定义字段 key {key} 已存在")
    sort_order = data.get("sort_order")
    if sort_order is None:
        max_order = (
            await db.execute(
                select(func.coalesce(func.max(CaseFieldDefinition.sort_order), 0))
            )
        ).scalar_one()
        sort_order = int(max_order) + 10
    field = CaseFieldDefinition(
        project_id=int(project_id),
        key=key,
        label=label,
        field_type=str(data.get("field_type") or "TEXT").upper(),
        options=normalized_options,
        required=bool(data.get("required")),
        default_value=data.get("default_value"),
        applies_to=applies_to,
        show_in_list=bool(data.get("show_in_list")),
        sort_order=int(sort_order),
        is_system=bool(data.get("is_system")),
        created_by=operator,
        updated_by=operator,
    )
    db.add(field)
    await db.flush()
    _audit(
        db,
        project_id=project_id,
        actor_id=actor_id,
        operator=operator,
        action="case_field:create",
        resource_id=field.id,
        detail={"key": key, "field_type": field.field_type},
    )
    await db.commit()
    await db.refresh(field)
    return field


async def update_field_definition(
    db: AsyncSession,
    *,
    field_id: int,
    data: dict[str, Any],
    project_id: int,
    operator: str,
    actor_id: int | None = None,
) -> CaseFieldDefinition:
    field = await get_field_definition(db, field_id)
    if field.is_system and data.get("field_type"):
        raise ValidationError("系统保留字段不允许修改类型")
    next_type = str(data.get("field_type") or field.field_type).upper()
    next_options = data.get("options", field.options)
    _, applies_to = _validate_definition_payload(
        key=None,
        field_type=next_type,
        options=next_options,
        required=bool(data.get("required", field.required)),
        applies_to=str(data.get("applies_to") or field.applies_to),
    )
    normalized_options, _ = _validate_definition_payload(
        key=None,
        field_type=next_type,
        options=next_options,
        required=False,
        applies_to=applies_to,
    )
    if "label" in data:
        label = str(data.get("label") or "").strip()
        if not label:
            raise ValidationError("字段 label 不能为空")
        field.label = label
    field.field_type = next_type
    field.options = normalized_options
    field.required = bool(data.get("required", field.required))
    if "default_value" in data:
        field.default_value = data.get("default_value")
    field.applies_to = applies_to
    field.show_in_list = bool(data.get("show_in_list", field.show_in_list))
    if data.get("sort_order") is not None:
        field.sort_order = int(data["sort_order"])
    field.updated_by = operator
    field.updated_at = now()
    _audit(
        db,
        project_id=project_id,
        actor_id=actor_id,
        operator=operator,
        action="case_field:update",
        resource_id=field.id,
        detail={"key": field.key},
    )
    await db.commit()
    await db.refresh(field)
    return field


async def delete_field_definition(
    db: AsyncSession,
    *,
    field_id: int,
    project_id: int,
    operator: str,
    actor_id: int | None = None,
) -> None:
    field = await get_field_definition(db, field_id)
    if field.is_system:
        raise ValidationError("系统保留字段不允许删除")
    field.deleted_at = now()
    field.updated_by = operator
    _audit(
        db,
        project_id=project_id,
        actor_id=actor_id,
        operator=operator,
        action="case_field:delete",
        resource_id=field.id,
        detail={"key": field.key},
    )
    await db.commit()


def _coerce_number(value: Any) -> float | int:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValidationError("NUMBER 字段必须是数值")
    return value


def _coerce_date(value: Any) -> str:
    if not isinstance(value, str):
        raise ValidationError("DATE 字段必须是 YYYY-MM-DD 字符串")
    try:
        datetime.strptime(value, "%Y-%m-%d")
    except ValueError as exc:
        raise ValidationError("DATE 字段必须是 YYYY-MM-DD 格式") from exc
    return value


def _coerce_datetime(value: Any) -> str:
    if not isinstance(value, str):
        raise ValidationError("DATETIME 字段必须是 ISO 时间字符串")
    try:
        datetime.fromisoformat(value)
    except ValueError as exc:
        raise ValidationError("DATETIME 字段必须是合法 ISO 时间字符串") from exc
    return value


def _option_values(field: CaseFieldDefinition) -> set[str]:
    return {str((item or {}).get("value")) for item in (field.options or []) if item}


def coerce_excel_custom_value(
    field: CaseFieldDefinition, value: Any
) -> Any:
    """把 Excel 单元格值按字段类型归一化（多选逗号分隔 / 布尔文本 / 数字文本）。"""
    if not isinstance(value, str):
        return value
    text = value.strip()
    if not text:
        return None
    field_type = str(field.field_type).upper()
    if field_type == "MULTI_SELECT":
        if text.startswith("["):
            try:
                parsed = json.loads(text)
                if isinstance(parsed, list):
                    return [str(item).strip() for item in parsed if str(item).strip()]
            except json.JSONDecodeError:
                pass
        return [item.strip() for item in text.replace("，", ",").split(",") if item.strip()]
    if field_type == "BOOLEAN":
        return text.upper() in {"TRUE", "1", "YES", "是"}
    if field_type == "NUMBER":
        try:
            number = float(text)
        except ValueError:
            return text
        return int(number) if number.is_integer() else number
    return value


def _validate_value(field: CaseFieldDefinition, value: Any) -> Any:
    if value is None or value == "":
        return None
    field_type = str(field.field_type).upper()
    if field_type in {"TEXT", "TEXTAREA", "USER"}:
        if not isinstance(value, str):
            raise ValidationError(f"{field.key} 字段必须是字符串")
        return value
    if field_type == "NUMBER":
        return _coerce_number(value)
    if field_type == "BOOLEAN":
        if not isinstance(value, bool):
            raise ValidationError(f"{field.key} 字段必须是布尔值")
        return value
    if field_type == "DATE":
        return _coerce_date(value)
    if field_type == "DATETIME":
        return _coerce_datetime(value)
    if field_type == "URL":
        if not isinstance(value, str):
            raise ValidationError(f"{field.key} 字段必须是 URL 字符串")
        parsed = urlparse(value)
        if parsed.scheme not in {"http", "https"} or not parsed.netloc:
            raise ValidationError(f"{field.key} 字段仅支持 http/https URL")
        return value
    if field_type == "SELECT":
        if not isinstance(value, str) or value not in _option_values(field):
            raise ValidationError(f"{field.key} 字段取值不在选项范围内")
        return value
    if field_type == "MULTI_SELECT":
        if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
            raise ValidationError(f"{field.key} 字段必须是字符串数组")
        invalid = [item for item in value if item not in _option_values(field)]
        if invalid:
            raise ValidationError(
                f"{field.key} 字段包含非法选项: {', '.join(invalid)}"
            )
        return value
    raise ValidationError(f"不支持的字段类型: {field_type}")


async def validate_custom_fields(
    db: AsyncSession,
    values: dict[str, Any] | None,
    *,
    case_type: str | None = None,
    enforce_required: bool = True,
) -> dict[str, Any]:
    """校验并归一化 ``TestCase.custom_fields``。

    - 未知 key（含历史已软删除之外的 key）返回 422；
    - 已软删除字段保留历史值，但不再参与必填与类型校验；
    - 按 ``applies_to`` 决定字段是否适用于当前用例类型。
    """
    if values is None:
        values = {}
    if not isinstance(values, dict):
        raise ValidationError("custom_fields 必须是对象")
    fields = await list_field_definitions(db, include_deleted=True)
    by_key = {field.key: field for field in fields}
    unknown = [key for key in values if key not in by_key]
    if unknown:
        raise ValidationError(f"未识别的自定义字段: {', '.join(sorted(unknown))}")
    cleaned: dict[str, Any] = {}
    for key, value in values.items():
        field = by_key[key]
        if field.deleted_at is not None:
            cleaned[key] = value
            continue
        applies = str(field.applies_to or "ALL").upper()
        if case_type and applies != "ALL" and applies != str(case_type).upper():
            cleaned[key] = value
            continue
        cleaned[key] = _validate_value(field, value)
    if enforce_required and case_type:
        missing = [
            field.label
            for field in fields
            if field.deleted_at is None
            and field.required
            and str(field.applies_to or "ALL").upper()
            in {"ALL", str(case_type).upper()}
            and cleaned.get(field.key) in (None, "", [])
        ]
        if missing:
            raise ValidationError(f"缺少必填自定义字段: {', '.join(missing)}")
    return {key: value for key, value in cleaned.items() if value not in (None, "", [])}


async def default_custom_fields(
    db: AsyncSession, *, case_type: str | None = None
) -> dict[str, Any]:
    fields = await list_field_definitions(db)
    result: dict[str, Any] = {}
    for field in fields:
        if field.default_value is None:
            continue
        if case_type and str(field.applies_to or "ALL").upper() not in {
            "ALL",
            str(case_type).upper(),
        }:
            continue
        result[field.key] = field.default_value
    return result