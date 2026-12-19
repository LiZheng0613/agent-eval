"""ARCH-010 自定义字段定义与取值白名单校验。"""

from __future__ import annotations

import json
import re
from datetime import datetime
from typing import Any
from urllib.parse import urlparse

from sqlalchemy import func, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from agent_eval.core.audit import sanitize_audit_detail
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
#: P3-11：字段选项数量与单值长度上限，避免超大 JSON 绕过 64KB config 限制。
MAX_OPTIONS = 50
MAX_OPTION_VALUE_LENGTH = 64
MAX_OPTION_LABEL_LENGTH = 80
FIELD_KEY_PATTERN = re.compile(r"^[a-z][a-z0-9_]{1,39}$")
_ADVISORY_MOD = 2_147_483_647
_FIELD_CATALOG_LOCK_KEY = 811_733


def strict_value_equal(left: Any, right: Any) -> bool:
    """SR-17：递归严格类型相等比较，杜绝 ``1 == True`` / ``0 == False`` 绕过校验。

    允许 JSON/Excel 常见数值表示等价（``10 == 10.0``），避免 ``batch_fields`` 静默脏写
    与 Excel ``NUMBER`` 字段往返误报差异。
    """
    if isinstance(left, bool) != isinstance(right, bool):
        return False
    if isinstance(left, (int, float)) and isinstance(right, (int, float)):
        return left == right
    if type(left) is not type(right):
        return False
    if isinstance(left, dict):
        if left.keys() != right.keys():
            return False
        return all(strict_value_equal(left[key], right[key]) for key in left)
    if isinstance(left, (list, tuple)):
        return len(left) == len(right) and all(
            strict_value_equal(a, b) for a, b in zip(left, right, strict=True)
        )
    return left == right


def _reserved_excel_labels() -> set[str]:
    """内置 Excel 表头；自定义字段 label 不得与任意内置列重名。"""
    from agent_eval.services.io.excel import EXCEL_COLUMNS

    return {label for _, label in EXCEL_COLUMNS}


def _reserved_excel_keys() -> set[str]:
    """内置 Excel 列 key；自定义 label 不得与之相同，避免导入串列。"""
    from agent_eval.services.io.excel import CUSTOM_FIELD_PREFIX, EXCEL_COLUMNS

    return {key for key, _ in EXCEL_COLUMNS} | {CUSTOM_FIELD_PREFIX}


def _normalize_collision(value: str) -> str:
    return (value or "").strip().casefold()


def _validate_label(label: str) -> str:
    value = (label or "").strip()
    if not value:
        raise ValidationError("字段 label 不能为空")
    if len(value) > 80:
        raise ValidationError("字段 label 不能超过 80 个字符")
    if value.startswith(("=", "+", "-", "@", "\t", "\r")):
        raise ValidationError("字段 label 不能以 = + - @ 等 Excel 公式前缀开头")
    if _normalize_collision(value) in {
        _normalize_collision(label) for label in _reserved_excel_labels()
    }:
        raise ValidationError(f"字段 label 与内置 Excel 列重名: {value}")
    if _normalize_collision(value).endswith(("（已停用）", "(已停用)")):
        raise ValidationError("字段 label 不能以（已停用）或 (已停用) 结尾")
    if _normalize_collision(value) in {
        key.casefold() for key in _reserved_excel_keys()
    }:
        raise ValidationError(f"字段 label 与内置字段 key 重名: {value}")
    if _normalize_collision(value).startswith("custom:"):
        raise ValidationError("字段 label 不能以 custom: 前缀开头")
    return value


async def _ensure_label_available(
    db: AsyncSession,
    *,
    label: str,
    project_id: int,
    exclude_id: int | None = None,
) -> None:
    """P2-03：项目内 label / key 归一后必须互不冲突，避免 Excel 串列。"""
    from agent_eval.services.io.excel import CUSTOM_FIELD_PREFIX

    normalized = _normalize_collision(label)
    fields = await list_field_definitions(
        db, include_deleted=False, project_id=project_id
    )
    for field in fields:
        if exclude_id is not None and int(field.id) == int(exclude_id):
            continue
        if _normalize_collision(field.label) == normalized:
            raise ConflictError(f"自定义字段 label {label} 已存在")
        if _normalize_collision(field.key) == normalized:
            raise ConflictError(f"自定义字段 label 与字段 key {field.key} 冲突")
        if _normalize_collision(
            f"{CUSTOM_FIELD_PREFIX}{field.key}"
        ) == normalized:
            raise ConflictError(f"自定义字段 label 与字段 key {field.key} 冲突")


def _validate_default_value(
    *,
    key: str | None,
    field_type: str,
    options: list[dict[str, Any]] | None,
    value: Any,
) -> Any:
    """P2-05：字段默认值必须满足自身类型 / 选项约束，避免污染新建用例入口。"""
    if value is None:
        return None
    field = CaseFieldDefinition(
        key=key or "default_value",
        field_type=str(field_type).upper(),
        options=options,
    )
    return _validate_value(field, value)


async def _lock_field_catalog(db: AsyncSession, project_id: int) -> None:
    """PostgreSQL 下串行化单项目字段目录写操作，避免 30 上限与 key 唯一竞态。"""
    if db.bind is None or db.bind.dialect.name != "postgresql":
        return
    await db.execute(
        text("SELECT pg_advisory_xact_lock(:a, :b)"),
        {"a": int(project_id) % _ADVISORY_MOD, "b": _FIELD_CATALOG_LOCK_KEY},
    )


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
            detail=sanitize_audit_detail(detail),
        )
    )


def _normalize_options(options: Any) -> list[dict[str, Any]] | None:
    if options is None:
        return None
    if not isinstance(options, list):
        raise ValidationError("字段选项必须是数组")
    if len(options) > MAX_OPTIONS:
        raise ValidationError(f"字段选项最多 {MAX_OPTIONS} 个")
    normalized: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in options:
        if not isinstance(item, dict):
            raise ValidationError("字段选项必须是对象 {value,label,color}")
        value = str(item.get("value") or "").strip()
        if not value:
            raise ValidationError("字段选项 value 不能为空")
        if len(value) > MAX_OPTION_VALUE_LENGTH:
            raise ValidationError(
                f"字段选项 value 不能超过 {MAX_OPTION_VALUE_LENGTH} 个字符"
            )
        if value in seen:
            raise ValidationError(f"字段选项 value 重复: {value}")
        seen.add(value)
        label = str(item.get("label") or value)
        if len(label) > MAX_OPTION_LABEL_LENGTH:
            raise ValidationError(
                f"字段选项 label 不能超过 {MAX_OPTION_LABEL_LENGTH} 个字符"
            )
        normalized.append(
            {
                "value": value,
                "label": label,
                "color": item.get("color"),
            }
        )
    return normalized


def _validate_definition_payload(
    *,
    key: str | None,
    field_type: str,
    options: Any,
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
    db: AsyncSession,
    *,
    include_deleted: bool = False,
    project_id: int | None = None,
) -> list[CaseFieldDefinition]:
    stmt = select(CaseFieldDefinition).order_by(
        CaseFieldDefinition.sort_order.asc(), CaseFieldDefinition.id.asc()
    )
    if project_id is not None:
        stmt = stmt.where(CaseFieldDefinition.project_id == int(project_id))
    if not include_deleted:
        stmt = stmt.where(CaseFieldDefinition.deleted_at.is_(None))
    return list((await db.execute(stmt)).scalars().all())


async def get_field_definition(
    db: AsyncSession,
    field_id: int,
    *,
    include_deleted: bool = False,
    project_id: int | None = None,
) -> CaseFieldDefinition:
    field = await db.get(CaseFieldDefinition, field_id)
    if field is None or (field.deleted_at is not None and not include_deleted):
        raise NotFoundError("自定义字段不存在或已删除")
    if project_id is not None and int(field.project_id) != int(project_id):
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
    label = _validate_label(str(data.get("label") or ""))
    if not key or not label:
        raise ValidationError("字段 key 与 label 均为必填")
    normalized_options, applies_to = _validate_definition_payload(
        key=key,
        field_type=str(data.get("field_type") or "TEXT"),
        options=data.get("options"),
        applies_to=str(data.get("applies_to") or "ALL"),
    )
    await _lock_field_catalog(db, project_id)
    await _ensure_label_available(db, label=label, project_id=project_id)
    default_value = _validate_default_value(
        key=key,
        field_type=str(data.get("field_type") or "TEXT"),
        options=normalized_options,
        value=data.get("default_value"),
    )
    active_count = (
        await db.execute(
            select(func.count())
            .select_from(CaseFieldDefinition)
            .where(
                CaseFieldDefinition.deleted_at.is_(None),
                CaseFieldDefinition.project_id == int(project_id),
            )
        )
    ).scalar_one()
    if int(active_count) >= MAX_ENABLED_FIELDS:
        raise ValidationError(f"单项目最多启用 {MAX_ENABLED_FIELDS} 个自定义字段")
    exists = (
        await db.execute(
            select(CaseFieldDefinition.id).where(
                CaseFieldDefinition.project_id == int(project_id),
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
                select(func.coalesce(func.max(CaseFieldDefinition.sort_order), 0)).where(
                    CaseFieldDefinition.project_id == int(project_id)
                )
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
        default_value=default_value,
        applies_to=applies_to,
        show_in_list=bool(data.get("show_in_list")),
        sort_order=int(sort_order),
        is_system=bool(data.get("is_system")),
        created_by=operator,
        updated_by=operator,
    )
    db.add(field)
    try:
        await db.flush()
    except IntegrityError as exc:
        # 唯一索引兜底：并发创建同名 key 时转 409，而不是 500。
        await db.rollback()
        raise ConflictError(f"自定义字段 key {key} 已存在") from exc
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
    field = await get_field_definition(db, field_id, project_id=project_id)
    if field.is_system and data.get("field_type"):
        raise ValidationError("系统保留字段不允许修改类型")
    await _lock_field_catalog(db, project_id)
    next_type = str(data.get("field_type") or field.field_type).upper()
    next_options = data.get("options", field.options)
    _, applies_to = _validate_definition_payload(
        key=None,
        field_type=next_type,
        options=next_options,
        applies_to=str(data.get("applies_to") or field.applies_to),
    )
    normalized_options, _ = _validate_definition_payload(
        key=None,
        field_type=next_type,
        options=next_options,
        applies_to=applies_to,
    )
    if "label" in data:
        next_label = _validate_label(str(data.get("label") or ""))
        await _ensure_label_available(
            db, label=next_label, project_id=project_id, exclude_id=field.id
        )
        field.label = next_label
    field.field_type = next_type
    field.options = normalized_options
    field.required = bool(data.get("required", field.required))
    if "default_value" in data or "field_type" in data or "options" in data:
        field.default_value = _validate_default_value(
            key=field.key,
            field_type=next_type,
            options=normalized_options,
            value=data.get("default_value", field.default_value),
        )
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
    field = await get_field_definition(db, field_id, project_id=project_id)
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
    # R1-A10：软删除字段时同步归一化项目内存量保存视图中的字段引用，
    # 否则 copy / export→import / update 会因校验引用已停用字段而 422。
    from agent_eval.services.case_workbench import views as view_service

    await view_service.normalize_views_for_removed_field(
        db,
        project_id=int(project_id),
        key=str(field.key),
        operator=operator,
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
    project_id: int | None = None,
    field_defs: list[CaseFieldDefinition] | None = None,
    incoming_keys: set[str] | None = None,
    drop_unknown: bool = False,
    validate_values: bool = True,
) -> dict[str, Any]:
    """校验并归一化 ``TestCase.custom_fields``。

    - 未知 key（含历史已软删除之外的 key）返回 422；``drop_unknown=True`` 时改为静默丢弃
      （D2-04：回滚 / 跨项目合流把快照写回目标项目时，目标字段目录可能不认识源项目的键）；
    - ``validate_values=False`` 时只做键归一，已定义键的值原样保留（跨项目合流：不同项目对
      同一键的选项 / 类型可能不同，不得因此阻塞审批）；
    - 已软删除字段保留历史值，但不再参与必填与类型校验；
    - 按 ``applies_to`` 决定字段是否适用于当前用例类型；
    - ``incoming_keys`` 限定“本次请求显式写入”的 key：只有这些 key 必须
      命中启用且适用的字段定义，历史合并值原样保留。这样既阻止客户端向
      停用/不适用字段写入，又不会因字段目录变更（删选项、改类型）阻塞
      存量用例的其它编辑。
    """
    if values is None:
        values = {}
    if not isinstance(values, dict):
        raise ValidationError("custom_fields 必须是对象")
    fields = field_defs
    if fields is None:
        fields = await list_field_definitions(
            db, include_deleted=True, project_id=project_id
        )
    # 同一 key 可能存在“已软删除的旧定义 + 新建的启用定义”。启用定义必须优先，
    # 否则字典构造顺序会让已删除字段静默绕过新字段的类型 / 选项校验。
    active_by_key = {
        field.key: field for field in fields if field.deleted_at is None
    }
    deleted_keys = {field.key for field in fields if field.deleted_at is not None}
    if drop_unknown:
        values = {
            key: value for key, value in values.items() if key in active_by_key or key in deleted_keys
        }
    unknown = [
        key for key in values if key not in active_by_key and key not in deleted_keys
    ]
    if unknown:
        raise ValidationError(f"未识别的自定义字段: {', '.join(sorted(unknown))}")
    cleaned: dict[str, Any] = {}
    for key, value in values.items():
        field = active_by_key.get(key)
        is_incoming = incoming_keys is None or key in incoming_keys
        if field is None:
            if is_incoming:
                raise ValidationError(f"字段 {key} 已停用，不能写入")
            # 已软删除字段保留历史值，但不再参与必填与类型校验。
            cleaned[key] = value
            continue
        applies = str(field.applies_to or "ALL").upper()
        if case_type and applies != "ALL" and applies != str(case_type).upper():
            if is_incoming:
                raise ValidationError(
                    f"字段 {field.label} 不适用于当前用例类型 {case_type}"
                )
            cleaned[key] = value
            continue
        # 未在本次请求中修改的历史值原样保留，避免字段目录变更制造 422。
        cleaned[key] = _validate_value(field, value) if (is_incoming and validate_values) else value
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
    db: AsyncSession,
    *,
    case_type: str | None = None,
    project_id: int | None = None,
    field_defs: list[CaseFieldDefinition] | None = None,
) -> dict[str, Any]:
    fields = field_defs
    if fields is None:
        fields = await list_field_definitions(db, project_id=project_id)
    result: dict[str, Any] = {}
    for field in fields:
        # R3-P3-01：已软删除字段的默认值不得注入新用例（Excel 导入会传
        # include_deleted=True 的完整目录）。
        if field.deleted_at is not None:
            continue
        if field.default_value is None:
            continue
        if case_type and str(field.applies_to or "ALL").upper() not in {
            "ALL",
            str(case_type).upper(),
        }:
            continue
        result[field.key] = field.default_value
    return result