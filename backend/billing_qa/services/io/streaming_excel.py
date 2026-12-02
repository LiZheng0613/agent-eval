"""大数据量 Excel 导出：openpyxl write-only + 磁盘临时文件。

普通报表继续走 ``execution_excel`` / ``case_history_report`` 的完整样式渲染；
当行数超过阈值时，API 切换到本模块：
- ``Workbook(write_only=True)`` 逐行写盘，不把所有单元格留在内存；
- 工作表直接写临时文件，响应再用 FileResponse 流式回传；
- 保留核心列、状态底色、超链接与自动筛选，超大数据下优先保证内存安全。
"""

from __future__ import annotations

import asyncio
import contextlib
from collections import Counter
from collections.abc import AsyncIterator, Callable
from datetime import datetime
from typing import Any

from openpyxl import Workbook
from openpyxl.cell import WriteOnlyCell
from openpyxl.styles import Font, PatternFill
from openpyxl.utils import get_column_letter

from billing_qa.models.task import BatchTask
from billing_qa.models.test_case import TestCase
from billing_qa.schemas.task import TaskMetrics
from billing_qa.services.io.case_history_report import CASE_HISTORY_COLUMNS
from billing_qa.services.io.execution_excel import (
    HEADER_ALIGNMENT,
    HEADER_FILL,
    HEADER_FONT,
    ISSUE_COLUMNS,
    LINK_FONT,
    RESULT_KEY_COLUMNS,
    STATUS_FILLS,
    TASK_RESULT_COLUMNS,
    WRAP_ALIGNMENT,
    _raw_rows,
    _result_key_rows,
    build_issue_rows,
    cell_text,
    exec_url_builder,
    format_datetime,
    trace_url_builder,
)


def _cell(
    worksheet: Any,
    value: Any,
    *,
    header: bool = False,
    fill: PatternFill | None = None,
    font: Font | None = None,
    hyperlink: str | None = None,
) -> WriteOnlyCell:
    cell = WriteOnlyCell(worksheet, value=cell_text(value))
    cell.alignment = HEADER_ALIGNMENT if header else WRAP_ALIGNMENT
    cell.font = font or (HEADER_FONT if header else Font(size=10))
    if fill is not None:
        cell.fill = fill
    if hyperlink:
        cell.hyperlink = hyperlink
        cell.font = LINK_FONT
    return cell


def _write_header(worksheet: Any, columns: list[tuple[str, str, int]]) -> None:
    for index, (_key, _label, width) in enumerate(columns, start=1):
        worksheet.column_dimensions[get_column_letter(index)].width = width
    worksheet.append(
        [_cell(worksheet, label, header=True, fill=HEADER_FILL) for _key, label, _width in columns]
    )


def _append_row(
    worksheet: Any,
    columns: list[tuple[str, str, int]],
    values: list[Any],
    *,
    hyperlinks: dict[str, Callable[[Any], str]] | None = None,
) -> None:
    cells: list[WriteOnlyCell] = []
    for index, (_key, label, _width) in enumerate(columns):
        value = values[index] if index < len(values) else None
        fill = None
        if label in {"执行状态", "是否通过", "风险类型"} and isinstance(value, str):
            fill = STATUS_FILLS.get(value)
            if fill is None and value.startswith(("幸运通过", "压线通过")):
                fill = STATUS_FILLS.get("幸运通过")
        link = None
        if hyperlinks and label in hyperlinks and value not in (None, "", "—"):
            link = hyperlinks[label](value)
        cells.append(_cell(worksheet, value, fill=fill, hyperlink=link))
    worksheet.append(cells)


def _append_overview(worksheet: Any, sections: list[tuple[str, list[tuple[str, Any]]]]) -> None:
    worksheet.column_dimensions["A"].width = 32
    worksheet.column_dimensions["B"].width = 92
    for title, pairs in sections:
        worksheet.append([_cell(worksheet, title, header=True, fill=PatternFill("solid", fgColor="E0E7FF"))])
        for label, value in pairs:
            worksheet.append([_cell(worksheet, label, font=Font(bold=True, size=10)), _cell(worksheet, value)])


def _task_overview_sections(
    task: BatchTask,
    metrics: TaskMetrics,
    *,
    environment_name: str | None,
    scope_label: str,
    exported_by: str | None,
    exported_at: datetime,
    total_rows: int,
    counters: dict[str, Any],
) -> list[tuple[str, list[tuple[str, Any]]]]:
    return [
        (
            "基本信息",
            [
                ("任务 ID", task.id),
                ("任务编号", task.code),
                ("任务名称", task.name),
                ("任务状态", task.status),
                ("执行环境", environment_name),
                ("导出范围", scope_label),
                ("导出人", exported_by),
                ("导出时间", format_datetime(exported_at)),
                ("明细行数", total_rows),
            ],
        ),
        (
            "结果概览",
            [
                ("用例总数", metrics.total_cases),
                ("已完成用例数", metrics.finished_cases),
                ("通过数", metrics.status_distribution.PASS),
                ("失败数", metrics.status_distribution.FAIL),
                ("异常数", metrics.status_distribution.ERROR),
                ("通过率(%)", metrics.pass_rate),
                ("平均分", metrics.avg_score),
                ("平均耗时(ms)", metrics.avg_latency_ms),
                ("P95 耗时(ms)", metrics.p95_latency_ms),
                ("总 Tokens", metrics.total_tokens),
            ],
        ),
        (
            "人工标记",
            [
                ("人工标记数", counters["manual"]),
                ("幸运通过数", counters["lucky"]),
                ("人工问题归属分布", _counter_text(counters["issue_types"])),
                ("失败根因分布", _counter_text(counters["root_causes"])),
                ("错误分类分布", _counter_text(counters["error_kinds"])),
            ],
        ),
    ]


def _counter_text(counter: Counter[str]) -> str:
    return " · ".join(f"{key} {value}" for key, value in counter.most_common()) or "—"


async def write_task_results_workbook(
    path: str,
    task: BatchTask,
    metrics: TaskMetrics,
    rows: AsyncIterator[dict[str, Any]],
    *,
    environment_name: str | None,
    scope_label: str,
    exported_by: str | None,
    exported_at: datetime,
    include_raw: bool,
    total_rows: int,
    borderline_score: float = 70.0,
    history_rates: dict[int, str] | None = None,
    base_url: str = "",
) -> None:
    """把任务结果写成 write-only 工作簿；行数据由异步游标逐批提供。"""
    workbook = Workbook(write_only=True)
    overview = workbook.create_sheet("执行概览")
    issue_sheet = workbook.create_sheet("问题清单")
    result_sheet = workbook.create_sheet("用例结果")
    raw_sheet = workbook.create_sheet("原始明细") if include_raw else None
    notes_sheet = workbook.create_sheet("口径说明")

    _write_header(issue_sheet, ISSUE_COLUMNS)
    _write_header(result_sheet, RESULT_KEY_COLUMNS)
    if raw_sheet is not None:
        _write_header(raw_sheet, TASK_RESULT_COLUMNS)

    hyperlinks = {
        "执行号": exec_url_builder(base_url) if base_url else None,
        "Trace UID": trace_url_builder(base_url) if base_url else None,
    }
    issue_links = {key: value for key, value in hyperlinks.items() if value}
    result_links = dict(issue_links)

    counters: dict[str, Any] = {
        "manual": 0,
        "lucky": 0,
        "issue_types": Counter(),
        "root_causes": Counter(),
        "error_kinds": Counter(),
    }
    row_count = 0
    issue_count = 0

    def _flush_batch(batch: list[dict[str, Any]]) -> None:
        nonlocal row_count, issue_count
        for row in batch:
            row_count += 1
            if row.get("manual_issue_type") or row.get("manual_root_cause") or row.get("manual_note"):
                counters["manual"] += 1
            if row.get("lucky_pass") == "是":
                counters["lucky"] += 1
            if row.get("status_code") != "PASS":
                if row.get("manual_issue_type"):
                    counters["issue_types"][str(row["manual_issue_type"])] += 1
                if row.get("root_cause"):
                    counters["root_causes"][str(row["root_cause"])] += 1
                if row.get("error_kind"):
                    counters["error_kinds"][str(row["error_kind"])] += 1

            result_values = _result_key_rows([row])[0]
            result_values[0] = row_count
            _append_row(result_sheet, RESULT_KEY_COLUMNS, result_values, hyperlinks=result_links)
            for issue_row in build_issue_rows(
                [row], borderline_score=borderline_score, history_rates=history_rates
            ):
                issue_count += 1
                issue_row[0] = issue_count
                _append_row(issue_sheet, ISSUE_COLUMNS, issue_row, hyperlinks=issue_links)
            if raw_sheet is not None:
                raw_values = _raw_rows([row])[0]
                raw_values[0] = row_count
                _append_row(raw_sheet, TASK_RESULT_COLUMNS, raw_values)

    pending: list[dict[str, Any]] = []
    async for row in rows:
        pending.append(row)
        if len(pending) >= 200:
            batch = pending
            pending = []
            await asyncio.to_thread(_flush_batch, batch)
    if pending:
        await asyncio.to_thread(_flush_batch, pending)

    _append_overview(
        overview,
        _task_overview_sections(
            task,
            metrics,
            environment_name=environment_name,
            scope_label=scope_label,
            exported_by=exported_by,
            exported_at=exported_at,
            total_rows=total_rows,
            counters=counters,
        ),
    )
    _append_overview(
        notes_sheet,
        [
            (
                "流式导出说明",
                [
                    ("生成方式", "大数据量 write-only 逐行写盘，内存占用与导出行数无关。"),
                    ("列口径", "核心字段与普通 Excel 导出一致；超长文本按 Excel 上限截断。"),
                    ("完整字段", "轮次轨迹 / 用例快照 / 自检报文等完整 JSON 请使用 JSONL 导出。"),
                    ("实际行数", row_count),
                ],
            )
        ],
    )
    try:
        await asyncio.to_thread(workbook.save, path)
    finally:
        with contextlib.suppress(Exception):
            workbook.close()


async def write_case_history_workbook(
    path: str,
    case: TestCase,
    rows: AsyncIterator[dict[str, Any]],
    *,
    exported_by: str | None,
    exported_at: datetime,
    include_sandbox: bool,
    total_rows: int,
    base_url: str = "",
) -> None:
    """单用例历史执行的大数据量 write-only 工作簿。"""
    workbook = Workbook(write_only=True)
    overview = workbook.create_sheet("执行概览")
    detail = workbook.create_sheet("历史执行明细")
    notes = workbook.create_sheet("口径说明")

    _write_header(detail, list(CASE_HISTORY_COLUMNS))
    hyperlinks = {
        "执行号": exec_url_builder(base_url) if base_url else None,
        "Trace UID": trace_url_builder(base_url) if base_url else None,
    }
    links = {key: value for key, value in hyperlinks.items() if value}

    row_count = 0
    history_columns = list(CASE_HISTORY_COLUMNS)

    def _flush_history_batch(batch: list[dict[str, Any]]) -> None:
        nonlocal row_count
        for row in batch:
            row_count += 1
            # 列顺序与 CASE_HISTORY_COLUMNS 一致；序号由导出位置生成。
            values = [
                index if key == "seq" else row.get(key)
                for index, (key, _label, _width) in enumerate(history_columns, start=1)
            ]
            values[0] = row_count
            _append_row(detail, history_columns, values, hyperlinks=links)

    pending: list[dict[str, Any]] = []
    async for row in rows:
        pending.append(row)
        if len(pending) >= 200:
            batch = pending
            pending = []
            await asyncio.to_thread(_flush_history_batch, batch)
    if pending:
        await asyncio.to_thread(_flush_history_batch, pending)

    _append_overview(
        overview,
        [
            (
                "用例信息",
                [
                    ("用例 ID", case.id),
                    ("用例编号", case.code),
                    ("用例名称", case.name),
                    ("当前版本", f"v{case.current_version}"),
                    ("总执行次数", total_rows),
                    ("数据口径", "全部历史执行" + ("（含草稿试跑）" if include_sandbox else "（不含草稿试跑）")),
                    ("导出人", exported_by),
                    ("导出时间", format_datetime(exported_at)),
                ],
            )
        ],
    )
    _append_overview(
        notes,
        [
            (
                "流式导出说明",
                [
                    ("生成方式", "大数据量 write-only 逐行写盘，内存占用与导出行数无关。"),
                    ("完整字段", "轮次轨迹 / 裁判明细 / 用例快照等完整 JSON 请使用 JSONL 导出。"),
                    ("实际行数", row_count),
                ],
            )
        ],
    )
    try:
        await asyncio.to_thread(workbook.save, path)
    finally:
        with contextlib.suppress(Exception):
            workbook.close()
