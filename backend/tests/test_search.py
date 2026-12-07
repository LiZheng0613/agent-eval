"""关键词与用例标签模糊筛选：分号多词解析、SQL 构造与接口端到端验证。"""

from __future__ import annotations

import uuid
from io import BytesIO

import httpx
import pytest
from openpyxl import load_workbook
from sqlalchemy import delete, select, text
from sqlalchemy.dialects import postgresql

from agent_eval.api.v1.cases import _case_conditions
from agent_eval.core.search import (
    json_array_keyword_condition,
    keyword_condition,
    split_keywords,
)
from agent_eval.db.session import SessionLocal
from agent_eval.main import app
from agent_eval.models.test_case import TestCase as CaseModel


def test_split_keywords_supports_half_and_full_width_semicolons() -> None:
    assert split_keywords("账单;话费；余额") == ["账单", "话费", "余额"]


def test_split_keywords_trims_and_deduplicates() -> None:
    assert split_keywords("  账单 ; ;账单； 话费  ") == ["账单", "话费"]
    assert split_keywords("账单;Billing;billing") == ["账单", "Billing"]
    assert split_keywords(";;；") == []
    assert split_keywords(None) == []


def test_keyword_condition_is_or_across_terms_and_columns() -> None:
    condition = keyword_condition((CaseModel.name, CaseModel.code), "账单;话费")
    assert condition is not None

    sql = str(condition.compile(dialect=postgresql.dialect()))
    assert sql.count(" ILIKE ") == 4
    assert " OR " in sql


def test_keyword_condition_returns_none_for_empty_input() -> None:
    assert keyword_condition((CaseModel.name,), "  ;  ") is None


def test_json_array_keyword_condition_returns_none_for_empty_input() -> None:
    assert json_array_keyword_condition(CaseModel.tags, " ; ； ") is None
    assert json_array_keyword_condition(CaseModel.tags, None) is None


def test_json_array_keyword_condition_compiles_correlated_jsonb_ilike() -> None:
    condition = json_array_keyword_condition(CaseModel.tags, "账单;100%_a\\b")
    assert condition is not None

    stmt = select(CaseModel.id).where(condition)
    compiled = stmt.compile(dialect=postgresql.dialect())
    sql = str(compiled)

    assert "jsonb_array_elements_text" in sql
    assert "jsonb_typeof" in sql
    assert sql.count(" ILIKE ") == 2
    assert sql.count("FROM test_case") == 1  # EXISTS 子查询正确关联外层表，不重复扫描
    params = list(compiled.params.values())
    assert "%账单%" in params
    assert "%100\\%\\_a\\\\b%" in params


def test_case_conditions_include_fuzzy_tag_for_tag_and_keyword() -> None:
    tag_stmt = select(CaseModel.id).where(*_case_conditions(tag="账单;offer"))
    tag_sql = str(tag_stmt.compile(dialect=postgresql.dialect()))
    assert "jsonb_array_elements_text" in tag_sql
    assert tag_sql.count(" ILIKE ") == 2

    kw_stmt = select(CaseModel.id).where(*_case_conditions(keyword="账单"))
    kw_sql = str(kw_stmt.compile(dialect=postgresql.dialect()))
    assert "jsonb_array_elements_text" in kw_sql


async def _db_ready() -> bool:
    try:
        async with SessionLocal() as db:
            await db.execute(text("SELECT 1"))
        return True
    except Exception:
        return False


@pytest.mark.asyncio
async def test_cases_api_fuzzy_tag_filtering_and_export() -> None:
    if not await _db_ready():
        pytest.skip("PostgreSQL 不可用，跳过用例标签模糊筛选集成测试")

    token = uuid.uuid4().hex[:8]
    code_a = f"PYTEST-TAG-A-{token}"
    code_b = f"PYTEST-TAG-B-{token}"
    code_c = f"PYTEST-TAG-C-{token}"
    created_ids: list[int] = []

    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://test/api/v1", timeout=60
        ) as http:
            login = await http.post(
                "/auth/login", json={"username": "admin", "password": "admin123"}
            )
            assert login.status_code == 200, login.text
            http.headers["Authorization"] = f"Bearer {login.json()['access_token']}"

            try:
                for code, name, tags in (
                    (
                        code_a,
                        f"标签测试Alpha-{token}",
                        [f"账单查询-{token}", f"5G_套餐-{token}", f"100%达标-{token}"],
                    ),
                    (
                        code_b,
                        f"标签测试Beta-{token}",
                        [f"Offer 订购-{token}", f"合约期-{token}", f"5GX套餐-{token}"],
                    ),
                    (
                        code_c,
                        f"标签测试Gamma-{token}",
                        [],
                    ),
                ):
                    resp = await http.post(
                        "/cases",
                        json={
                            "code": code,
                            "name": name,
                            "case_type": "SINGLE",
                            "status": "ACTIVE",
                            "tags": tags,
                            "query": "查询测试",
                            "expected_answer": "测试回答",
                        },
                    )
                    assert resp.status_code == 200, resp.text
                    created_ids.append(resp.json()["id"])

                # 1) 中文子串模糊匹配
                res = await http.get("/cases", params={"tag": f"单查询-{token}"})
                assert res.status_code == 200
                codes = {item["code"] for item in res.json()["items"]}
                assert codes == {code_a}

                # 2) 英文大小写不敏感子串模糊匹配
                res = await http.get("/cases", params={"tag": f"offer 订购-{token}"})
                assert res.status_code == 200
                codes = {item["code"] for item in res.json()["items"]}
                assert codes == {code_b}

                # 3) 分号分隔多词 OR 模糊匹配（兼容中英文分号）
                res = await http.get("/cases", params={"tag": f"账单查询-{token}；合约期-{token}"})
                assert res.status_code == 200
                codes = {item["code"] for item in res.json()["items"]}
                assert codes == {code_a, code_b}

                # 4) LIKE 通配符转义：5G_ 不应误匹配 5GX，100% 不应误匹配其他标签
                res = await http.get("/cases", params={"tag": f"5G_套餐-{token}"})
                assert res.status_code == 200
                codes = {item["code"] for item in res.json()["items"]}
                assert codes == {code_a}

                res = await http.get("/cases", params={"tag": f"100%达标-{token}"})
                assert res.status_code == 200
                codes = {item["code"] for item in res.json()["items"]}
                assert codes == {code_a}

                # 5) keyword 也支持命中标签模糊匹配
                res = await http.get("/cases", params={"keyword": f"合约期-{token}"})
                assert res.status_code == 200
                codes = {item["code"] for item in res.json()["items"]}
                assert codes == {code_b}

                # 6) keyword 与 tag 组合 AND 筛选
                res = await http.get(
                    "/cases", params={"keyword": f"Alpha-{token}", "tag": "账单"}
                )
                assert res.status_code == 200
                codes = {item["code"] for item in res.json()["items"]}
                assert codes == {code_a}

                res = await http.get(
                    "/cases", params={"keyword": f"Alpha-{token}", "tag": f"合约期-{token}"}
                )
                assert res.status_code == 200
                assert res.json()["items"] == []

                # 7) 导出接口与列表接口共享同一套标签模糊筛选口径
                export_resp = await http.get(
                    "/cases/export",
                    params={"tag": f"OFFER 订购-{token}"},
                )
                assert export_resp.status_code == 200
                sheet = load_workbook(BytesIO(export_resp.content)).active
                headers = [cell.value for cell in sheet[1]]
                code_column = headers.index("用例编号") + 1
                exported_codes = {
                    sheet.cell(row=index, column=code_column).value
                    for index in range(2, sheet.max_row + 1)
                }
                assert exported_codes == {code_b}
            finally:
                if created_ids:
                    async with SessionLocal() as db:
                        await db.execute(delete(CaseModel).where(CaseModel.id.in_(created_ids)))
                        await db.commit()
