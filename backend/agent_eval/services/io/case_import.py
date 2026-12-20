"""用例导入记录的字段规整与引用解析（Excel 导入共用）。

Excel 解析只负责把单元格还原成 Python 值；本模块负责：
- 丢弃只读字段、对未知字段告警；
- 统一大小写、布尔、JSON、列表字段的规整；
- 把 ``*_code`` 引用解析成数据库 id。

字段清单与 ``services/revision/snapshot.py`` 的 ``SNAPSHOT_FIELDS`` 对齐，
避免新增字段后导入导出悄悄丢字段。
"""

from __future__ import annotations

import json
import re
from typing import Any

from agent_eval.core.exceptions import ValidationError
from agent_eval.services.io.excel import CUSTOM_FIELD_PREFIX
from agent_eval.services.revision.snapshot import SNAPSHOT_FIELDS

# 引用型字段：导入时由编码解析成 id
REFERENCE_CODES: dict[str, str] = {
    "environment_code": "environment_id",
    "simulator_template_code": "simulator_template_id",
    "judge_template_code": "judge_template_id",
    "judge_model_codes": "judge_model_ids",
}

# 只读字段：出现在文件里也不写入数据库
READONLY_FIELDS = {
    "id",
    "current_version",
    "created_by",
    "updated_by",
    "deleted_at",
    "reviewed_by",
    "created_at",
    "updated_at",
    "exported_at",
    "schema",
    "schema_version",
    "case_count",
}

_STRUCTURED_FIELDS = {
    "expected_rules",
    "turns",
    "session_expected",
    "hidden_context",
    "terminate_conditions",
    "answer_envelope",
    "response_contract",
    "plan_spec",
    "prompt_overrides",
    "request_variables",
}
_LIST_FIELDS = {"tags", "judge_model_ids", "judge_model_codes"}
_UPPER_FIELDS = {
    "case_type",
    "status",
    "priority",
    "grading_mode",
    "input_type",
    "risk_level",
    "review_status",
    "judge_strategy",
    "simulator_template_strategy",
    "judge_template_strategy",
    "mt_domain",
    "suite_track",
    "pair_polarity",
}

ALLOWED_FIELDS = (set(SNAPSHOT_FIELDS) | set(REFERENCE_CODES) | {"judge_model_ids"}) - READONLY_FIELDS


def extract_custom_fields(record: dict[str, Any]) -> dict[str, Any]:
    """从 Excel 行中剥离 ``custom:<key>`` 动态列，返回自定义字段字典。"""
    custom: dict[str, Any] = {}
    for key in list(record):
        if key.startswith(CUSTOM_FIELD_PREFIX):
            custom[key[len(CUSTOM_FIELD_PREFIX):]] = record.pop(key)
    return custom


def normalize_record(record: dict[str, Any]) -> tuple[dict[str, Any], list[str]]:
    """把单条导入记录规整成可交给 Pydantic 校验的 dict。

    返回 ``(record, warnings)``。未知字段只告警不报错，方便上游版本新增字段时
    旧代码仍能导入；readonly 字段直接丢弃。
    """
    row = record.pop("__row__", 0)
    warnings: list[str] = []
    cleaned: dict[str, Any] = {}

    unknown = sorted(
        key
        for key in set(record) - ALLOWED_FIELDS - READONLY_FIELDS
        if not key.startswith(CUSTOM_FIELD_PREFIX)
    )
    if unknown:
        warnings.append(f"第 {row} 条：忽略未知字段 {', '.join(unknown)}")

    for key, value in record.items():
        if key.startswith(CUSTOM_FIELD_PREFIX):
            cleaned[key] = value.strip() if isinstance(value, str) else value
            continue
        if key in READONLY_FIELDS or key not in ALLOWED_FIELDS:
            continue
        if key in _STRUCTURED_FIELDS:
            value = _coerce_json(key, value)
        elif key in _LIST_FIELDS:
            value = _coerce_list(key, value)
        elif key in _UPPER_FIELDS and isinstance(value, str):
            value = value.strip().upper() or None
        elif key == "fail_fast" and isinstance(value, str):
            value = value.strip().upper() in {"TRUE", "1", "YES", "是"}
        elif isinstance(value, str):
            value = value.strip() or None
        cleaned[key] = value

    return cleaned, warnings


def resolve_references(
    record: dict[str, Any],
    *,
    env_map: dict[str, int],
    template_map: dict[str, int],
    model_map: dict[str, int],
    env_error_reasons: dict[str, str] | None = None,
    template_error_reasons: dict[str, str] | None = None,
    model_error_reasons: dict[str, str] | None = None,
) -> dict[str, Any]:
    """把 *_code 引用解析成数据库 id；解析失败直接报错，不静默置空。"""
    resolved = dict(record)
    if resolved.get("environment_code"):
        code = str(resolved.pop("environment_code"))
        if code not in env_map:
            raise ValidationError((env_error_reasons or {}).get(code) or f"环境编码不存在: {code}")
        resolved["environment_id"] = env_map[code]
    if resolved.get("simulator_template_code"):
        code = str(resolved.pop("simulator_template_code"))
        if code not in template_map:
            raise ValidationError(
                (template_error_reasons or {}).get(code) or f"模拟器模板编码不存在: {code}"
            )
        resolved["simulator_template_id"] = template_map[code]
    if resolved.get("judge_template_code"):
        code = str(resolved.pop("judge_template_code"))
        if code not in template_map:
            raise ValidationError(
                (template_error_reasons or {}).get(code) or f"裁判模板编码不存在: {code}"
            )
        resolved["judge_template_id"] = template_map[code]
    codes = resolved.pop("judge_model_codes", None)
    if codes is not None:
        id_list: list[int] = []
        for code in codes:
            code_str = str(code)
            if code_str not in model_map:
                raise ValidationError(
                    (model_error_reasons or {}).get(code_str) or f"裁判模型编码不存在: {code}"
                )
            id_list.append(model_map[code_str])
        resolved["judge_model_ids"] = id_list
    return resolved


_MODEL_CODE_SPLIT_RE = re.compile(r"[,，;；、\r\n]+")


def split_model_codes(value: Any) -> list[str]:
    """统一拆分裁判模型编码列表（兼容英文/中文逗号、分号、顿号与换行）。"""
    if value is None:
        return []
    if isinstance(value, (list, tuple, set)):
        out: list[str] = []
        for item in value:
            text = str(item).strip()
            if text:
                out.extend(split_model_codes(text))
        return out
    text = str(value).strip()
    if not text:
        return []
    if text.startswith("["):
        try:
            parsed = json.loads(text)
        except json.JSONDecodeError:
            parsed = None
        if isinstance(parsed, list):
            return [str(item).strip() for item in parsed if str(item).strip()]
    return [part.strip() for part in _MODEL_CODE_SPLIT_RE.split(text) if part.strip()]


# ---------------------------------------------------------------------- #
# 工具
# ---------------------------------------------------------------------- #
def _coerce_json(key: str, value: Any) -> Any:
    if value is None:
        return None
    if isinstance(value, (dict, list)):
        return value
    text = str(value).strip()
    if not text:
        return None
    try:
        return json.loads(text)
    except json.JSONDecodeError as exc:
        raise ValidationError(f"字段 {key} 不是合法 JSON: {exc}") from exc


def _coerce_list(key: str, value: Any) -> list[str] | None:
    if key == "judge_model_codes":
        if value is None:
            return None
        if isinstance(value, str) and not value.strip():
            return None
        return split_model_codes(value)
    if value is None:
        return None
    if isinstance(value, list):
        return [str(item).strip() for item in value if str(item).strip()]
    text = str(value).strip()
    if not text:
        return None
    if text.startswith("["):
        try:
            parsed = json.loads(text)
        except json.JSONDecodeError:
            parsed = None
        if isinstance(parsed, list):
            return [str(item).strip() for item in parsed if str(item).strip()]
    return [part.strip() for part in text.replace("，", ",").split(",") if part.strip()]
