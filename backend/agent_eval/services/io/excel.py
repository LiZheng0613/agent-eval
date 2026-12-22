"""测试用例 Excel 批量导入导出。"""

from __future__ import annotations

import json
import zipfile
from collections.abc import Iterable
from io import BytesIO
from typing import Any

from openpyxl import Workbook, load_workbook
from openpyxl.cell import WriteOnlyCell
from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter

from agent_eval.core.exceptions import AppError, ValidationError

EXCEL_COLUMNS: list[tuple[str, str]] = [
    ("code", "用例编号"),
    ("name", "用例名称"),
    ("description", "用例描述"),
    ("case_type", "用例类型(SINGLE/STATIC_MULTI/DYNAMIC_MULTI)"),
    ("status", "用例状态(ACTIVE/DISABLED/DRAFT)"),
    ("priority", "优先级"),
    ("tags", "业务域标签(逗号分隔)"),
    ("environment_code", "环境编码"),
    ("request_variables", "请求变量(JSON)"),
    ("query", "固定输入"),
    ("expected_answer", "预期口径/数值"),
    ("expected_rules", "规则校验配置(JSON)"),
    ("turns", "多轮话术(JSON)"),
    ("session_expected", "会话级预期(JSON)"),
    ("fail_fast", "单轮失败中断(TRUE/FALSE)"),
    ("user_goal", "测试目标"),
    ("initial_query", "首轮破冰"),
    ("persona_description", "用户画像"),
    ("hidden_context", "隐藏信息(JSON)"),
    ("max_turns", "最大轮次"),
    ("terminate_conditions", "终止条件(JSON)"),
    ("simulator_template_code", "模拟器模板编码"),
    ("simulator_template_strategy", "模拟器策略(LATEST/PINNED)"),
    ("simulator_template_version", "模拟器版本"),
    ("judge_template_code", "裁判模板编码"),
    ("judge_template_strategy", "裁判策略(LATEST/PINNED)"),
    ("judge_template_version", "裁判版本"),
    ("prompt_overrides", "Prompt 覆写(JSON)"),
    ("judge_model_codes", "裁判模型编码(逗号分隔)"),
    ("judge_strategy", "裁决策略(AVG/VETO)"),
    ("pass_threshold", "通过分数线"),
    ("grading_mode", "判分方式(LEGACY/ANSWER_CONTRACT)"),
    ("input_type", "输入形态"),
    ("as_of", "冻结时间(账期/日期)"),
    ("snapshot_id", "数据快照标识"),
    ("answer_envelope", "答案包络(JSON)"),
    ("response_contract", "响应契约(JSON)"),
    ("plan_spec", "取数计划(JSON)"),
    ("risk_level", "风险等级(LOW/HIGH)"),
    ("owner", "用例负责人"),
    ("review_status", "审核状态"),
    ("dataset_version", "数据集版本"),
    ("dedupe_hash", "去重指纹"),
    ("mt_domain", "多轮能力域(CONVERGENCE/CONTEXT_KNOWLEDGE/STANCE_POLICY/TOOL_RETRIEVAL)"),
    ("suite_track", "双轨套件(REGRESSION/CAPABILITY)"),
    ("pair_group_id", "成对设防组号"),
    ("pair_polarity", "成对极性(POSITIVE/NEGATIVE)"),
]

JSON_FIELDS = {
    "request_variables",
    "expected_rules",
    "turns",
    "session_expected",
    "hidden_context",
    "terminate_conditions",
    "prompt_overrides",
    "answer_envelope",
    "response_contract",
    "plan_spec",
}
LIST_FIELDS = {"tags", "judge_model_codes"}
BOOL_FIELDS = {"fail_fast"}
INT_FIELDS = {"max_turns", "simulator_template_version", "judge_template_version"}
FLOAT_FIELDS = {"pass_threshold"}
MAX_CELL_LENGTH = 32000
#: ARCH-010：自定义字段动态列前缀（导出 / 导入共用）。
CUSTOM_FIELD_PREFIX = "custom:"
#: R3-P3-01：导出时为已软删字段追加的列名后缀；导入侧需能识别并回填历史值。
CUSTOM_FIELD_DISABLED_SUFFIX = "（已停用）"
#: 单次用例导出行数上限（AUDIT-048）：防止大项目一次性构建导致 OOM。
MAX_CASE_EXPORT_ROWS = 10000
_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")


def _strip_formula_quote(value: str) -> str:
    """AUDIT-045 / P3-18：导入时剥离导出为防公式注入而加的 ``'`` 前缀。

    导出会把 ``"  =SUM"`` 写成 ``"'  =SUM"``，因此不能只看 ``value[1]``；
    需要对 ``value[1:]`` 先做前导空白剥离再判断公式前缀，同时保留原值内容。
    """
    if value[:1] == "'" and value[1:].lstrip(" \t\r\n")[:1] in _FORMULA_PREFIXES:
        return value[1:]
    return value


def _safe_excel_value(value: Any) -> Any:
    """序列化并防护 XML 非法控制字符、Excel 公式注入与超长单元格截断。"""
    if isinstance(value, (dict, list)):
        value = json.dumps(value, ensure_ascii=False)
    if isinstance(value, str):
        value = ILLEGAL_CHARACTERS_RE.sub("", value)
        if len(value) > MAX_CELL_LENGTH:
            suffix = "…(已截断)"
            value = value[: MAX_CELL_LENGTH - len(suffix)] + suffix
        if value.startswith(("\t", "\r")) or value.lstrip(" \t\r\n").startswith(
            ("=", "+", "-", "@")
        ):
            return f"'{value}"
    return value


def _parse_cell(key: str, value: Any) -> Any:
    if isinstance(value, str):
        value = _strip_formula_quote(value)
    if value is None or (isinstance(value, str) and not value.strip()):
        return None
    if key in JSON_FIELDS:
        if isinstance(value, (dict, list)):
            return value
        try:
            return json.loads(value)
        except json.JSONDecodeError as exc:
            raise ValidationError(f"字段 {key} 不是合法 JSON: {exc}") from exc
    if key in BOOL_FIELDS:
        if isinstance(value, bool):
            return value
        return str(value).strip().upper() in {"TRUE", "1", "是", "YES"}
    if key in INT_FIELDS:
        try:
            return int(float(value))
        except (ValueError, TypeError) as exc:
            raise ValidationError(f"字段 {key} 不是合法整数: {value!r}") from exc
    if key in FLOAT_FIELDS:
        try:
            return float(value)
        except (ValueError, TypeError) as exc:
            raise ValidationError(f"字段 {key} 不是合法数值: {value!r}") from exc
    if key in LIST_FIELDS:
        if isinstance(value, list):
            return value
        text = str(value).strip()
        if text.startswith("["):
            try:
                parsed = json.loads(text)
            except json.JSONDecodeError:
                parsed = None
            if isinstance(parsed, list):
                return [str(item).strip() for item in parsed if str(item).strip()]
        return [item.strip() for item in text.replace("，", ",").split(",") if item.strip()]
    return str(value).strip()


#: 单次导入最大行数（P2-05）
MAX_IMPORT_ROWS = 5000
#: xlsx 解压后总大小上限与压缩比上限（防 ZIP Bomb）
MAX_XLSX_UNCOMPRESSED_BYTES = 100 * 1024 * 1024
MAX_XLSX_COMPRESSION_RATIO = 100


class ImportLimitError(AppError):
    """导入文件超出安全上限（行数 / 解压体积 / 压缩比），返回 413。"""

    def __init__(self, message: str):
        super().__init__(message, code="IMPORT_LIMIT_EXCEEDED", status_code=413)


def assert_import_row_count(records: list[Any]) -> None:
    if len(records) > MAX_IMPORT_ROWS:
        raise ImportLimitError(f"导入行数 {len(records)} 超过上限 {MAX_IMPORT_ROWS}，请拆分文件后重试")


def assert_xlsx_safe(content: bytes) -> None:
    """解析前检查 zip entry 解压后总大小与压缩比，阻断 ZIP Bomb。"""
    try:
        with zipfile.ZipFile(BytesIO(content)) as archive:
            infos = archive.infolist()
            total = sum(int(info.file_size) for info in infos)
            compressed = sum(int(info.compress_size) for info in infos)
    except zipfile.BadZipFile as exc:
        raise ValidationError(f"无法解析 Excel 文件: {exc}") from exc
    if total > MAX_XLSX_UNCOMPRESSED_BYTES:
        raise ImportLimitError(
            f"Excel 解压后体积 {total // (1024 * 1024)}MB 超过上限 "
            f"{MAX_XLSX_UNCOMPRESSED_BYTES // (1024 * 1024)}MB，疑似 ZIP Bomb"
        )
    if total > 1_000_000 and total / max(1, compressed) > MAX_XLSX_COMPRESSION_RATIO:
        raise ImportLimitError(
            f"Excel 压缩比 {total / max(1, compressed):.0f}:1 超过上限 {MAX_XLSX_COMPRESSION_RATIO}:1，疑似 ZIP Bomb"
        )


def _excel_columns(
    field_definitions: list[dict[str, Any]] | None,
) -> list[tuple[str, str]]:
    columns = list(EXCEL_COLUMNS)
    for field in field_definitions or []:
        key = str(field.get("key") or "").strip()
        label = str(field.get("label") or key).strip()
        if key:
            columns.append((f"{CUSTOM_FIELD_PREFIX}{key}", label))
    seen: dict[str, str] = {}
    key_set = {key.casefold() for key, _ in columns}
    for key, label in columns:
        normalized = label.strip().casefold()
        if normalized in seen:
            raise ValidationError(
                f"Excel 表头重复: {label}（内置列或自定义字段 label 冲突）"
            )
        seen[normalized] = key
        if normalized in key_set and normalized != key.casefold():
            # 允许自定义字段 label 与自身 key 相同；其它与列 key 同名的 label
            # 会在导入时把值映射到错误列，必须显式拒绝。
            if key.startswith(CUSTOM_FIELD_PREFIX) and normalized == key[
                len(CUSTOM_FIELD_PREFIX) :
            ].casefold():
                continue
            raise ValidationError(
                f"Excel 表头 {label} 与列 key {normalized} 冲突，请修改字段 label"
            )
    return columns


def parse_excel(
    content: bytes,
    field_definitions: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    assert_xlsx_safe(content)
    columns = _excel_columns(field_definitions)
    try:
        workbook = load_workbook(BytesIO(content), data_only=True, read_only=True)
    except Exception as exc:
        raise ValidationError(f"无法解析 Excel 文件: {exc}") from exc
    try:
        sheet = workbook.active
        row_iter = sheet.iter_rows(values_only=True)
        first_row = next(row_iter, None)
        if first_row is None:
            raise ValidationError("Excel 内容为空")
        header = [
            _strip_formula_quote(str(cell).strip()) if cell is not None else ""
            for cell in first_row
        ]
        label_to_key = {label: key for key, label in columns}
        column_keys = {item[0] for item in columns}
        key_to_index: dict[str, int] = {}
        for index, label in enumerate(header):
            key = label_to_key.get(label)
            if key is None and label.endswith(CUSTOM_FIELD_DISABLED_SUFFIX):
                # R3-P3-01：兼容导出文件里的“（已停用）”列，即使调用方只传入
                # 启用字段定义，也能按去掉后缀的 label / key 回填历史值。
                base_label = label[: -len(CUSTOM_FIELD_DISABLED_SUFFIX)].strip()
                if base_label:
                    key = label_to_key.get(base_label)
                    if key is None and (
                        f"{CUSTOM_FIELD_PREFIX}{base_label}" in column_keys
                    ):
                        key = f"{CUSTOM_FIELD_PREFIX}{base_label}"
            if key is None:
                # 允许直接使用英文字段名 / 自定义字段 key
                if label in column_keys:
                    key = label
                elif f"{CUSTOM_FIELD_PREFIX}{label}" in column_keys:
                    key = f"{CUSTOM_FIELD_PREFIX}{label}"
            if key:
                key_to_index[key] = index
        if "code" not in key_to_index or "case_type" not in key_to_index:
            raise ValidationError("Excel 缺少必需列：用例编号 / 用例类型")

        records: list[dict[str, Any]] = []
        for row_index, row in enumerate(row_iter, start=2):
            if not any(cell is not None and str(cell).strip() for cell in row):
                continue
            if len(records) >= MAX_IMPORT_ROWS:
                # 流式读取：到达上限立即中止，不再继续解析剩余行
                raise ImportLimitError(
                    f"导入行数超过上限 {MAX_IMPORT_ROWS}，请拆分文件后重试"
                )
            item: dict[str, Any] = {}
            for key, index in key_to_index.items():
                raw_value = row[index] if index < len(row) else None
                value = _parse_cell(key, raw_value)
                # P2-03：自定义字段列在表头中已出现，空单元格必须保留为显式 None，
                # 以便 import_cases 区分“列未提供”与“清空该字段值”。
                if value is not None or key.startswith(CUSTOM_FIELD_PREFIX):
                    item[key] = value
            item["__row__"] = row_index
            records.append(item)
        return records
    finally:
        workbook.close()


def create_cases_export_workbook(
    field_definitions: list[dict[str, Any]] | None = None,
) -> tuple[Any, Any, list[tuple[str, str]]]:
    """创建用例导出的 write-only 工作簿与表头，供流式分批追加行。"""
    columns = _excel_columns(field_definitions)
    workbook = Workbook(write_only=True)
    sheet = workbook.create_sheet("测试用例")
    header_fill = PatternFill("solid", fgColor="1F2937")
    header_font = Font(color="FFFFFF", bold=True)
    header_alignment = Alignment(horizontal="center", vertical="center")

    header_row: list[Any] = []
    for column_index, (_key, label) in enumerate(columns, start=1):
        cell = WriteOnlyCell(sheet, value=_safe_excel_value(label))
        cell.fill = header_fill
        cell.font = header_font
        cell.alignment = header_alignment
        sheet.column_dimensions[get_column_letter(column_index)].width = max(
            14, min(40, len(label) * 2)
        )
        header_row.append(cell)
    sheet.append(header_row)
    return workbook, sheet, columns


def append_cases_export_rows(
    sheet: Any,
    columns: list[tuple[str, str]],
    cases: Iterable[dict[str, Any]],
) -> None:
    """向用例导出 write-only 工作表逐行追加（不保留整批行）。"""
    for item in cases:
        custom_fields = item.get("custom_fields")
        if not isinstance(custom_fields, dict):
            custom_fields = {}
        values: list[Any] = []
        for key, _label in columns:
            if key.startswith(CUSTOM_FIELD_PREFIX):
                values.append(
                    _safe_excel_value(custom_fields.get(key[len(CUSTOM_FIELD_PREFIX):]))
                )
            else:
                values.append(_safe_excel_value(item.get(key)))
        sheet.append(values)


def export_cases_xlsx(
    cases: list[dict[str, Any]],
    field_definitions: list[dict[str, Any]] | None = None,
) -> bytes:
    """AUDIT-048：write-only 流式导出，避免大项目把所有单元格驻留内存。

    导出入口先做行数上限校验；超限返回明确 ``ValidationError``，提示增加筛选条件。
    ARCH-010：额外输出项目自定义字段动态列（表头统一转义防公式注入）。
    """
    if len(cases) > MAX_CASE_EXPORT_ROWS:
        raise ValidationError(
            f"导出用例数 {len(cases)} 超过上限 {MAX_CASE_EXPORT_ROWS}，"
            "请增加筛选条件后分批导出"
        )
    workbook, sheet, columns = create_cases_export_workbook(field_definitions)
    append_cases_export_rows(sheet, columns, cases)
    buffer = BytesIO()
    workbook.save(buffer)
    return buffer.getvalue()


def write_cases_xlsx(
    path: str,
    cases: Iterable[dict[str, Any]],
    field_definitions: list[dict[str, Any]] | None = None,
) -> None:
    """write-only 直接落盘导出用例（内存占用与行数解耦）。"""
    workbook, sheet, columns = create_cases_export_workbook(field_definitions)
    append_cases_export_rows(sheet, columns, cases)
    workbook.save(path)
