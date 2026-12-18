"""大数据量 Excel 导出：openpyxl write-only + 磁盘临时文件。

普通报表继续走 ``execution_excel`` / ``case_history_report`` 的完整样式渲染；
API 导出固定走本模块的 write-only 流式路径：
- ``Workbook(write_only=True)`` 逐行写盘，不把所有单元格留在内存；
- 概览/统计/口径说明与完整版保持同一口径（R4-A11），边读边聚合；
- 问题清单按完整集合排序输出并保留下拉校验；
- 保留核心列、状态底色、超链接，超大数据下优先保证内存安全。
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import pickle
import shutil
import sqlite3
import tempfile
from collections.abc import AsyncIterator, Callable, Iterator
from datetime import datetime
from typing import Any

from openpyxl import Workbook
from openpyxl.cell import WriteOnlyCell
from openpyxl.styles import Font, PatternFill
from openpyxl.utils import get_column_letter

from agent_eval.models.task import BatchTask
from agent_eval.models.test_case import TestCase
from agent_eval.schemas.task import TaskMetrics
from agent_eval.services.io.case_history_report import (
    CASE_HISTORY_COLUMNS,
    CaseHistoryStatsAccumulator,
    _case_overview_sections,
    case_history_notes_sections,
)
from agent_eval.services.io.execution_excel import (
    ERROR_KIND_LABELS,
    HEADER_ALIGNMENT,
    HEADER_FILL,
    HEADER_FONT,
    ISSUE_COLUMNS,
    LINK_FONT,
    MANUAL_ISSUE_TYPE_LABELS,
    OWNERSHIP_OPTIONS,
    RESULT_KEY_COLUMNS,
    ROOT_CAUSE_LABELS,
    SECTION_FONT,
    STATUS_FILLS,
    TASK_RESULT_COLUMNS,
    WRAP_ALIGNMENT,
    _overview_sections,
    _raw_rows,
    _result_key_rows,
    apply_dropdown,
    build_issue_rows,
    cell_text,
    exec_url_builder,
    issue_candidate_meta,
    task_results_notes_sections,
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
        worksheet.append(
            [_cell(worksheet, title, font=SECTION_FONT, fill=PatternFill("solid", fgColor="E0E7FF"))]
        )
        for label, value in pairs:
            worksheet.append([_cell(worksheet, label, font=Font(bold=True, size=10)), _cell(worksheet, value)])


def _distribution_text(counter: dict[str, int]) -> str:
    return " · ".join(f"{key} {value}" for key, value in counter.items()) or "—"


_ISSUE_SPILL_THRESHOLD = 1000


class _IssueSpillStore:
    """SR-12：问题清单候选超过阈值后外排到临时 SQLite，保持全局排序与 O(1) 内存。"""

    def __init__(self) -> None:
        self._dir = tempfile.mkdtemp(prefix="agenteval-issue-spill-")
        self._path = os.path.join(self._dir, "issues.sqlite3")
        self._conn = sqlite3.connect(self._path, check_same_thread=False)
        self._conn.execute("PRAGMA journal_mode=OFF")
        self._conn.execute("PRAGMA synchronous=OFF")
        self._conn.execute(
            "CREATE TABLE issues ("
            "sort_group INTEGER NOT NULL, score INTEGER NOT NULL, exec_id TEXT NOT NULL, "
            "seq INTEGER NOT NULL, payload BLOB NOT NULL)"
        )
        self._conn.execute(
            "CREATE INDEX idx_issue_sort ON issues (sort_group, score, exec_id, seq)"
        )
        self._seq = 0

    def add(self, sort_key: tuple[int, int, str], issue_row: list[Any]) -> None:
        self._seq += 1
        self._conn.execute(
            "INSERT INTO issues (sort_group, score, exec_id, seq, payload) "
            "VALUES (?, ?, ?, ?, ?)",
            (
                int(sort_key[0]),
                int(sort_key[1]),
                str(sort_key[2]),
                self._seq,
                pickle.dumps(issue_row, protocol=pickle.HIGHEST_PROTOCOL),
            ),
        )

    def commit(self) -> None:
        self._conn.commit()

    def iter_sorted(self) -> Iterator[list[Any]]:
        self._conn.commit()
        cursor = self._conn.execute(
            "SELECT payload FROM issues "
            "ORDER BY sort_group, score, exec_id, seq"
        )
        for (payload,) in cursor:
            yield pickle.loads(payload)

    def close(self) -> None:
        with contextlib.suppress(Exception):
            self._conn.close()
        shutil.rmtree(self._dir, ignore_errors=True)


class _TaskStreamAccumulator:
    """任务结果流式导出期间边读边聚合概览/问题清单所需数据（R4-A11）。"""

    def __init__(
        self,
        *,
        borderline_score: float,
        history_rates: dict[int, str] | None = None,
    ) -> None:
        self.borderline_score = borderline_score
        # R5-A17：流式问题清单必须传入「近10次通过率(全库)」历史通过率数据。
        self.history_rates = dict(history_rates or {})
        self.version_info: dict[str, Any] = {
            "simulator_template_version": None,
            "judge_template_version": None,
            "grader_version": None,
            "judge_model": None,
        }
        self.quality: dict[str, Any] = {
            "lucky_count": 0,
            "manual_count": 0,
            "issue_types": {},
            "root_causes": {},
            "error_kinds": {},
            "self_check_done": 0,
            "self_check_skipped": 0,
            "self_check_error": 0,
        }
        self.issue_candidates: list[tuple[tuple[int, int, str], list[Any]]] = []
        self._issue_spill: _IssueSpillStore | None = None
        self._issue_total = 0

    def add(self, row: dict[str, Any]) -> None:
        for key in (
            "simulator_template_version",
            "judge_template_version",
            "grader_version",
        ):
            if self.version_info.get(key) in (None, ""):
                value = row.get(key)
                if value not in (None, ""):
                    self.version_info[key] = value
        if not self.version_info.get("judge_model"):
            judges = row.get("judges")
            if isinstance(judges, list) and judges:
                first = judges[0]
                if isinstance(first, dict) and first.get("model_name"):
                    self.version_info["judge_model"] = str(first["model_name"])

        if (
            row.get("manual_issue_type")
            or row.get("manual_root_cause")
            or row.get("manual_note")
        ):
            self.quality["manual_count"] += 1
        if row.get("lucky_pass") == "是":
            self.quality["lucky_count"] += 1
        self_check = row.get("self_check_status_code")
        if self_check == "DONE":
            self.quality["self_check_done"] += 1
        elif self_check == "SKIPPED":
            self.quality["self_check_skipped"] += 1
        elif self_check == "ERROR":
            self.quality["self_check_error"] += 1

        if str(row.get("status_code") or "") != "PASS":
            for key, labels, bucket_key in (
                ("manual_issue_type", MANUAL_ISSUE_TYPE_LABELS, "issue_types"),
                ("root_cause", ROOT_CAUSE_LABELS, "root_causes"),
                ("error_kind", ERROR_KIND_LABELS, "error_kinds"),
            ):
                value = row.get(key)
                if value in (None, "", "否"):
                    continue
                text = labels.get(str(value), str(value)) if isinstance(value, str) else str(value)
                bucket = self.quality[bucket_key]
                bucket[text] = bucket.get(text, 0) + 1

        meta = issue_candidate_meta(row, borderline_score=self.borderline_score)
        if meta is not None:
            issue_rows = build_issue_rows(
                [row],
                borderline_score=self.borderline_score,
                history_rates=self.history_rates,
            )
            if issue_rows:
                sort_key = (meta[0], meta[1], meta[2])
                issue_row = issue_rows[0]
                self._issue_total += 1
                if (
                    self._issue_spill is None
                    and len(self.issue_candidates) < _ISSUE_SPILL_THRESHOLD
                ):
                    self.issue_candidates.append((sort_key, issue_row))
                else:
                    if self._issue_spill is None:
                        self._issue_spill = _IssueSpillStore()
                        for existing_key, existing_row in self.issue_candidates:
                            self._issue_spill.add(existing_key, existing_row)
                        self.issue_candidates = []
                    self._issue_spill.add(sort_key, issue_row)

    @property
    def issue_total(self) -> int:
        return self._issue_total

    def iter_issue_rows(self) -> Iterator[list[Any]]:
        """按完整集合排序键流式产出问题清单行。"""
        if self._issue_spill is not None:
            yield from self._issue_spill.iter_sorted()
            return
        for _sort_key, issue_row in sorted(
            self.issue_candidates, key=lambda item: item[0]
        ):
            yield issue_row

    def close(self) -> None:
        if self._issue_spill is not None:
            self._issue_spill.close()
            self._issue_spill = None

    def quality_view(self) -> dict[str, Any]:
        return {
            **self.quality,
            "issue_types": _distribution_text(self.quality["issue_types"]),
            "root_causes": _distribution_text(self.quality["root_causes"]),
            "error_kinds": _distribution_text(self.quality["error_kinds"]),
        }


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
    plan_context: dict[str, Any] | None = None,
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

    accumulator = _TaskStreamAccumulator(
        borderline_score=borderline_score,
        history_rates=history_rates,
    )
    row_count = 0
    try:
        def _flush_batch(batch: list[dict[str, Any]]) -> None:
            nonlocal row_count
            for row in batch:
                row_count += 1
                accumulator.add(row)

                result_values = _result_key_rows([row])[0]
                result_values[0] = row_count
                _append_row(result_sheet, RESULT_KEY_COLUMNS, result_values, hyperlinks=result_links)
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

        # 问题清单按完整集合排序口径流式输出，并恢复「问题归属」下拉校验。
        issue_total = accumulator.issue_total

        def _flush_issues() -> None:
            for index, issue_row in enumerate(accumulator.iter_issue_rows(), start=1):
                values = list(issue_row)
                values[0] = index
                _append_row(issue_sheet, ISSUE_COLUMNS, values, hyperlinks=issue_links)

        await asyncio.to_thread(_flush_issues)
        apply_dropdown(
            issue_sheet,
            ISSUE_COLUMNS,
            issue_total,
            "问题归属",
            OWNERSHIP_OPTIONS,
        )

        _append_overview(
            overview,
            _overview_sections(
                task,
                metrics,
                [],
                environment_name=environment_name,
                scope_label=scope_label,
                exported_by=exported_by,
                exported_at=exported_at,
                include_raw=include_raw,
                plan_context=plan_context,
                row_count=total_rows,
                version_info=accumulator.version_info,
                quality=accumulator.quality_view(),
            ),
        )
        _append_overview(
            notes_sheet,
            task_results_notes_sections(
                base_url=base_url,
                borderline_score=borderline_score,
            ),
        )
        await asyncio.to_thread(workbook.save, path)
    finally:
        accumulator.close()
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
    try:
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
        stats_accumulator = CaseHistoryStatsAccumulator()

        def _flush_history_batch(batch: list[dict[str, Any]]) -> None:
            nonlocal row_count
            for row in batch:
                row_count += 1
                stats_accumulator.add(row)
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

        stats = stats_accumulator.result()
        _append_overview(
            overview,
            _case_overview_sections(
                case,
                stats,
                exported_by=exported_by,
                exported_at=exported_at,
                include_sandbox=include_sandbox,
            ),
        )
        _append_overview(notes, case_history_notes_sections())
        await asyncio.to_thread(workbook.save, path)
    finally:
        with contextlib.suppress(Exception):
            workbook.close()
