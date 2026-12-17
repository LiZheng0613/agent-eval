"""MCP 工具纯逻辑单测：失败聚合分页与用例摘要裁剪（不依赖数据库）。"""

from __future__ import annotations

from io import BytesIO

import pytest
from openpyxl import load_workbook

from agent_eval.core.config import settings
from agent_eval.mcp.formatter import pagination
from agent_eval.mcp.tools import executions as executions_tool
from agent_eval.mcp.tools.cases import import_or_export_cases, summarize_case
from agent_eval.mcp.tools.tasks import (
    collect_task_issues,
    paginate_issues,
    task_failures,
)
from agent_eval.services.io.excel import export_cases_xlsx


def _record(
    index: int,
    *,
    status: str = "COMPLETED",
    pass_flag: bool | None = True,
    score: float | None = 95.0,
) -> dict:
    return {
        "id": 1000 + index,
        "case_id": index,
        "status": status,
        "pass_flag": pass_flag,
        "total_score": score,
    }


def test_collect_task_issues_scans_all_records_not_just_first_page() -> None:
    # 67 条用例，前 62 条通过，最后 5 条失败（模拟失败落在第 2 页之后）
    records = [_record(i) for i in range(62)]
    records += [_record(100 + i, pass_flag=False, score=30.0) for i in range(5)]
    failed, borderline, distribution = collect_task_issues(
        records, include_borderline=True
    )
    assert len(failed) == 5
    assert borderline == []
    assert distribution["COMPLETED"] == 67


def test_paginate_issues_uses_failed_total_not_execution_total() -> None:
    failed = [{"id": i} for i in range(25)]
    page1_failed, page1_borderline = paginate_issues(
        failed, [], page=1, page_size=10
    )
    assert len(page1_failed) == 10
    assert page1_borderline == []
    assert pagination(1, 10, 25).total == 25

    page3_failed, _ = paginate_issues(failed, [], page=3, page_size=10)
    assert len(page3_failed) == 5


def test_borderline_only_when_requested() -> None:
    records = [
        _record(1, pass_flag=True, score=60.0),  # 压线
        _record(2, pass_flag=True, score=95.0),  # 正常
        _record(3, pass_flag=False, score=10.0),  # 失败
    ]
    failed, borderline, _ = collect_task_issues(records, include_borderline=True)
    assert [item["case_id"] for item in failed] == [3]
    assert [item["case_id"] for item in borderline] == [1]

    failed2, borderline2, _ = collect_task_issues(records, include_borderline=False)
    assert [item["case_id"] for item in failed2] == [3]
    assert borderline2 == []


def test_paginate_mixed_issues_keeps_failed_first() -> None:
    failed = [{"id": i, "kind": "failed"} for i in range(2)]
    borderline = [{"id": i, "kind": "borderline"} for i in range(2, 5)]
    page1_failed, page1_borderline = paginate_issues(
        failed, borderline, page=1, page_size=3
    )
    assert len(page1_failed) == 2
    assert len(page1_borderline) == 1
    page2_failed, page2_borderline = paginate_issues(
        failed, borderline, page=2, page_size=3
    )
    assert page2_failed == []
    assert len(page2_borderline) == 2


class _PagedFakeClient:
    """模拟 /tasks/{id}/executions 的多页响应（每页最多 200 条）。"""

    def __init__(self, records: list[dict]) -> None:
        self.records = records
        self.calls: list[dict] = []

    async def request_json(self, method, path, *, params=None, json_body=None, timeout=None):
        self.calls.append({"method": method, "path": path, "params": dict(params or {})})
        if path.endswith("/retry-candidates"):
            return {"groups": [], "total": 0, "retrying_cases": []}
        page = int((params or {}).get("page", 1))
        size = int((params or {}).get("page_size", 200))
        start = (page - 1) * size
        return {
            "items": self.records[start : start + size],
            "total": len(self.records),
            "page": page,
            "page_size": size,
        }


@pytest.mark.asyncio
async def test_task_failures_fetches_all_pages_then_paginates_issues() -> None:
    # 450 条用例，前 445 条通过，最后 5 条失败（分布在扫描分页的第 3 页）
    records = [_record(i) for i in range(445)]
    records += [_record(1000 + i, pass_flag=False, score=30.0) for i in range(5)]
    fake = _PagedFakeClient(records)
    result = await task_failures(
        fake,
        task_id=1,
        include_borderline=False,
        include_retry_candidates=False,
        page=1,
        page_size=20,
    )
    # 失败在扫描分页的第 3 页，仍然必须被聚合出来
    assert len(result.data["failed"]) == 5
    assert result.data["counts"]["failed"] == 5
    assert result.data["counts"]["scanned_cases"] == 450
    assert result.pagination is not None and result.pagination.total == 5
    # 扫描阶段使用 page_size=200，且确实翻到了最后一页
    scan_calls = [c for c in fake.calls if c["path"].endswith("/executions")]
    assert len(scan_calls) == 3
    assert all(call["params"]["page_size"] == 200 for call in scan_calls)

    second_page = await task_failures(
        _PagedFakeClient(records),
        task_id=1,
        include_borderline=False,
        include_retry_candidates=False,
        page=2,
        page_size=20,
    )
    assert second_page.data["failed"] == []
    assert second_page.pagination is not None
    assert second_page.pagination.total == 5


def test_summarize_case_drops_heavy_fields() -> None:
    full = {
        "id": 1,
        "code": "CASE-1",
        "name": "用例",
        "case_type": "SINGLE",
        "status": "ACTIVE",
        "grading_mode": "ANSWER_CONTRACT",
        "review_status": "APPROVED",
        "current_version": 3,
        "environment_id": 2,
        "tags": ["a"],
        "updated_at": "2026-01-01T00:00:00",
        # 以下重字段必须被裁掉
        "turns": [{"query": "x"}],
        "answer_envelope": {"must": [{"id": "a"}]},
        "response_contract": {"allowed": []},
        "expected_rules": {"amounts": []},
        "hidden_context": ["secret"],
        "query": "很长的查询",
    }
    summary = summarize_case(full)
    assert summary["code"] == "CASE-1"
    for heavy in (
        "turns",
        "answer_envelope",
        "response_contract",
        "expected_rules",
        "hidden_context",
        "query",
    ):
        assert heavy not in summary

class _TicketClient:
    async def download_ticket(self):
        return {"ticket": "ticket-123", "expires_in": 60}

    async def export_preflight(self, target, target_id):
        return {"ok": True, "target": target, "target_id": target_id}


@pytest.mark.asyncio
async def test_export_xlsx_uses_dedicated_download_base(monkeypatch) -> None:
    monkeypatch.setattr(settings, "mcp_download_base_url", "http://backend:8000")
    result = await executions_tool.export_results(
        _TicketClient(), target="task_results", target_id=1, format="xlsx"
    )
    assert result.web_url is not None
    assert result.web_url.startswith(
        "http://backend:8000/api/v1/tasks/1/export?"
    )
    assert "ticket=ticket-123" in result.web_url


@pytest.mark.asyncio
async def test_export_xlsx_falls_back_to_report_base_url(monkeypatch) -> None:
    monkeypatch.setattr(settings, "mcp_download_base_url", "")
    monkeypatch.setattr(settings, "report_base_url", "http://frontend:5173")
    result = await executions_tool.export_results(
        _TicketClient(), target="case_executions", target_id=9, format="xlsx"
    )
    assert result.web_url is not None
    assert result.web_url.startswith(
        "http://frontend:5173/api/v1/cases/9/export/executions?"
    )



class _FailureSummaryClient:
    def __init__(self):
        self.params = None

    async def request_json(self, method, path, params=None, **kwargs):
        self.params = params
        return {
            "task_id": 7,
            "total": 10,
            "measured": 10,
            "passed": 6,
            "failed": 4,
            "lucky_pass": 1,
            "pass_rate": 60.0,
            "status_counts": {"FAIL": 3, "ERROR": 1},
            "error_kind_counts": {"ENV": 1},
            "root_cause_counts": {"CASE": 3},
            "top_failed_cases": [
                {"case_id": 1, "case_code": "C-1", "failures": 2}
            ],
        }


@pytest.mark.asyncio
async def test_task_failure_summary_uses_lightweight_endpoint() -> None:
    client = _FailureSummaryClient()
    result = await executions_tool.task_failure_summary(
        client, task_id=7, latest_per_case=True
    )
    assert client.params == {"latest_per_case": True}
    assert "失败 4 次" in result.summary
    assert result.data["status_counts"]["FAIL"] == 3
    assert result.web_url and result.web_url.endswith("/tasks/7")


@pytest.mark.asyncio
async def test_task_export_info_builds_pruned_download_url(monkeypatch) -> None:
    monkeypatch.setattr(settings, "mcp_download_base_url", "http://backend:8000")
    result = await executions_tool.task_export_info(
        _TicketClient(),
        task_id=7,
        format="jsonl",
        compress="gzip",
        verdict="FAIL,ERROR",
        include="summary,turns",
        latest_per_case=True,
    )
    assert result.web_url is not None
    assert result.web_url.startswith(
        "http://backend:8000/api/v1/tasks/7/export?"
    )
    assert "compress=gzip" in result.web_url
    assert "verdict=fail%2Cerror" in result.web_url
    assert "include=summary%2Cturns" in result.web_url
    assert "ticket=ticket-123" in result.web_url


class _CaseIoCli:
    """模拟用例导入导出：后端只收发 Excel 二进制。"""

    def __init__(self) -> None:
        self.export_params: dict | None = None
        self.uploaded: tuple[str, bytes, str] | None = None

    async def request_bytes(self, method, path, *, params=None, timeout=None):
        assert (method, path) == ("GET", "/cases/export")
        self.export_params = dict(params or {})
        return export_cases_xlsx(
            [{"code": "MCP-EXPORT-1", "name": "导出用例", "case_type": "SINGLE"}]
        )

    async def request_multipart(self, method, path, *, files, params=None, timeout=None):
        assert (method, path) == ("POST", "/cases/import")
        filename, body, mime = files["file"]
        self.uploaded = (filename, body, mime)
        return {"created": 1, "updated": 0, "skipped": 0, "failed": 0}


@pytest.mark.asyncio
async def test_import_or_export_cases_roundtrips_through_excel() -> None:
    client = _CaseIoCli()

    exported = await import_or_export_cases(
        client, action="export", filters={"keyword": "MCP"}  # type: ignore[arg-type]
    )
    assert client.export_params is not None
    assert client.export_params["format"] == "xlsx"
    assert exported.data["export"]["case_count"] == 1
    assert exported.data["export"]["items"][0]["code"] == "MCP-EXPORT-1"

    cases_payload = {
        "items": [{"code": "MCP-IMPORT-1", "name": "导入用例", "case_type": "SINGLE"}]
    }
    # MCP-03：正式导入必须两阶段确认——首次调用只返回预览，不上传文件
    preview = await import_or_export_cases(
        client, action="import", cases_payload=cases_payload
    )  # type: ignore[arg-type]
    assert preview.data["confirm_required"] is True
    assert preview.data["preview"]["record_count"] == 1
    assert client.uploaded is None

    imported = await import_or_export_cases(
        client,
        action="import",
        cases_payload=cases_payload,
        confirm_token=preview.data["confirm_token"],
    )  # type: ignore[arg-type]
    assert imported.data["import"]["created"] == 1
    assert client.uploaded is not None
    filename, body, mime = client.uploaded
    assert filename == "cases.xlsx"
    assert mime == "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    assert load_workbook(BytesIO(body)).active.cell(row=2, column=1).value == "MCP-IMPORT-1"
