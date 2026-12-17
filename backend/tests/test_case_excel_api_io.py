"""用例 Excel 导入导出：格式、回灌、预览与冲突策略。"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from io import BytesIO
from typing import Any

import httpx
import pytest
from openpyxl import load_workbook
from sqlalchemy import text

from agent_eval.db.session import SessionLocal
from agent_eval.main import app
from agent_eval.services.io.excel import EXCEL_COLUMNS

pytestmark = pytest.mark.asyncio


async def _db_ready() -> bool:
    try:
        async with SessionLocal() as db:
            await db.execute(text("SELECT 1"))
        return True
    except Exception:
        return False


@pytest.fixture(scope="module")
async def client() -> AsyncIterator[httpx.AsyncClient]:
    if not await _db_ready():
        pytest.skip("PostgreSQL 不可用，跳过 API 集成测试")
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://test/api/v1", timeout=60
        ) as http:
            response = await http.post(
                "/auth/login", json={"username": "admin", "password": "admin123"}
            )
            assert response.status_code == 200, response.text
            http.headers["Authorization"] = f"Bearer {response.json()['access_token']}"
            yield http


def _payload(code: str, **overrides: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "code": code,
        "name": "Excel 导入导出用例",
        "description": "覆盖嵌套字段与契约配置",
        "case_type": "SINGLE",
        "priority": "P0",
        "tags": ["答案契约", "导入导出"],
        "query": "最近一期账单总额是多少？",
        "grading_mode": "ANSWER_CONTRACT",
        "input_type": "UNDERSPECIFIED",
        "as_of": "2026-10",
        "snapshot_id": "SNAP-2026-10",
        "risk_level": "LOW",
        "owner": "qa-team",
        "prompt_overrides": {"judge": "只关注金额与账期"},
        "plan_spec": {"required_capabilities": ["bill_current"], "max_tool_calls": 3},
        "answer_envelope": {
            "must": [
                {
                    "id": "amount",
                    "kind": "scalar",
                    "label": "账单总额",
                    "value": 268.5,
                    "unit": "CNY",
                    "tolerance": 0.01,
                    "aliases": ["total_amount"],
                    "require_name": True,
                },
                {"id": "period", "kind": "text", "label": "账期", "keywords": ["2026-10"]},
            ],
            "may": [],
            "must_not": [{"id": "banned", "kind": "text", "value": "系统错误"}],
            "extras_policy": "lenient",
        },
        "response_contract": {
            "allowed": ["clarify", "answer_with_assumption"],
            "clarify": {"must_ask_slot": ["time_range"], "must_not_assert": ["amount"]},
            "answer_with_assumption": {
                "must_state_assumption": True,
                "scenarios": [
                    {"assumption": "按最近一期账期 2026-10 口径", "must": {"amount": 268.5}}
                ],
            },
        },
    }
    payload.update(overrides)
    return payload


async def _export(
    client: httpx.AsyncClient, **params: Any
) -> bytes:
    response = await client.get("/cases/export", params=params)
    assert response.status_code == 200, response.text
    assert response.headers["content-type"].startswith(
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    )
    return response.content


async def _import(
    client: httpx.AsyncClient,
    content: bytes,
    *,
    filename: str = "cases.xlsx",
    dry_run: bool = False,
    on_conflict: str = "upsert",
) -> dict[str, Any]:
    response = await client.post(
        "/cases/import",
        params={"dry_run": dry_run, "on_conflict": on_conflict},
        files={
            "file": (
                filename,
                content,
                "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            )
        },
    )
    assert response.status_code == 200, response.text
    return response.json()


def _sheet_rows(content: bytes) -> tuple[list[str], dict[str, Any]]:
    sheet = load_workbook(BytesIO(content)).active
    headers = [cell.value for cell in sheet[1]]
    row = {
        header: sheet.cell(row=2, column=index + 1).value
        for index, header in enumerate(headers)
        if header
    }
    return headers, row


def _rename_in_sheet(content: bytes, name: str) -> bytes:
    workbook = load_workbook(BytesIO(content))
    sheet = workbook.active
    headers = [cell.value for cell in sheet[1]]
    column = headers.index("用例名称") + 1
    sheet.cell(row=2, column=column, value=name)
    buffer = BytesIO()
    workbook.save(buffer)
    return buffer.getvalue()


async def test_export_roundtrip_full_fields(client: httpx.AsyncClient) -> None:
    code = f"EXCEL-IO-{uuid.uuid4().hex[:8]}"
    created = await client.post("/cases", json=_payload(code))
    assert created.status_code == 200, created.text
    case_id = created.json()["id"]
    try:
        exported = await _export(client, ids=case_id)
        headers, row = _sheet_rows(exported)
        # ARCH-010 v2：固定列在前，项目自定义字段列按 field definitions 动态追加
        builtin_labels = [label for _key, label in EXCEL_COLUMNS]
        assert headers[: len(builtin_labels)] == builtin_labels
        assert len(headers) >= len(builtin_labels)
        # 引用型字段导出为编码，不导出数据库自增 id
        assert row["用例编号"] == code
        assert row["业务域标签(逗号分隔)"] == "答案契约,导入导出"
        # 嵌套字段完整保留
        assert "require_name" in row["答案包络(JSON)"]
        assert "must_ask_slot" in row["响应契约(JSON)"]
        assert "max_tool_calls" in row["取数计划(JSON)"]
        assert "只关注金额与账期" in row["Prompt 覆写(JSON)"]

        result = await _import(client, exported)
        assert result["total"] == 1
        # R1-A12：原样重新导入导出的 Excel 无真实差异，归为 skipped，不递增版本
        assert result["updated"] == 0
        assert result["skipped"] == 1
        assert result["failed"] == 0, result
        assert result["items"][0]["action"] == "skipped"

        detail = (await client.get(f"/cases/{case_id}")).json()
        assert detail["description"] == "覆盖嵌套字段与契约配置"
        assert detail["answer_envelope"]["must"][0]["aliases"] == ["total_amount"]
        assert detail["response_contract"]["allowed"] == ["clarify", "answer_with_assumption"]
        assert detail["prompt_overrides"]["judge"] == "只关注金额与账期"
    finally:
        await client.delete(f"/cases/{case_id}")


async def test_dry_run_previews_without_persisting(client: httpx.AsyncClient) -> None:
    code = f"EXCEL-DRY-{uuid.uuid4().hex[:8]}"
    created = await client.post("/cases", json=_payload(code))
    assert created.status_code == 200, created.text
    case_id = created.json()["id"]
    try:
        exported = await _export(client, ids=case_id)
        modified = _rename_in_sheet(exported, "预览不应落库的新名称")

        preview = await _import(client, modified, dry_run=True)
        assert preview["dry_run"] is True
        assert preview["updated"] == 1
        assert preview["case_ids"] == []

        detail = (await client.get(f"/cases/{case_id}")).json()
        assert detail["name"] == "Excel 导入导出用例"
    finally:
        await client.delete(f"/cases/{case_id}")


async def test_conflict_policies_skip_and_error(client: httpx.AsyncClient) -> None:
    code = f"EXCEL-CONFLICT-{uuid.uuid4().hex[:8]}"
    created = await client.post("/cases", json=_payload(code))
    assert created.status_code == 200, created.text
    case_id = created.json()["id"]
    try:
        exported = await _export(client, ids=case_id)

        skipped = await _import(client, exported, on_conflict="skip")
        assert skipped["skipped"] == 1
        assert skipped["updated"] == 0
        assert skipped["items"][0]["action"] == "skipped"

        failed = await _import(client, exported, on_conflict="error")
        assert failed["failed"] == 1
        assert failed["items"][0]["action"] == "failed"
        assert "已存在" in failed["errors"][0]["message"]
    finally:
        await client.delete(f"/cases/{case_id}")


async def test_import_rejects_json_files(client: httpx.AsyncClient) -> None:
    response = await client.post(
        "/cases/import",
        files={"file": ("cases.json", b'{"items": []}', "application/json")},
    )
    assert response.status_code in {400, 422}
    assert "仅支持" in response.text


async def test_export_rejects_json_format(client: httpx.AsyncClient) -> None:
    response = await client.get("/cases/export", params={"format": "json"})
    assert response.status_code == 422


async def test_export_filters_match_case_list(client: httpx.AsyncClient) -> None:
    marker = f"EXPORT-FILTER-{uuid.uuid4().hex[:8]}"
    active_code = f"{marker}-A"
    disabled_code = f"{marker}-D"
    active = await client.post(
        "/cases", json=_payload(active_code, name=f"{marker} 启用用例")
    )
    assert active.status_code == 200, active.text
    disabled = await client.post(
        "/cases",
        json=_payload(disabled_code, name=f"{marker} 停用用例", status="DISABLED"),
    )
    assert disabled.status_code == 200, disabled.text
    active_id = active.json()["id"]
    disabled_id = disabled.json()["id"]
    try:
        filtered = await _export(client, keyword=marker, status="ACTIVE")
        _headers, row = _sheet_rows(filtered)
        assert row["用例编号"] == active_code
        assert row["用例状态(ACTIVE/DISABLED/DRAFT)"] == "ACTIVE"

        unfiltered = await _export(client, keyword=marker)
        sheet = load_workbook(BytesIO(unfiltered)).active
        headers = [cell.value for cell in sheet[1]]
        code_column = headers.index("用例编号") + 1
        codes = {
            sheet.cell(row=index, column=code_column).value
            for index in range(2, sheet.max_row + 1)
        }
        assert codes == {active_code, disabled_code}
    finally:
        await client.delete(f"/cases/{active_id}")
        await client.delete(f"/cases/{disabled_id}")
