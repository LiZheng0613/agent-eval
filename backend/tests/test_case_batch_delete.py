"""用例批量删除：软删除、缺省编号与幂等性。"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from typing import Any

import httpx
import pytest
from sqlalchemy import text

from agent_eval.db.session import SessionLocal
from agent_eval.main import app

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
        "name": code,
        "case_type": "SINGLE",
        "query": "最近一期账单总额是多少？",
    }
    payload.update(overrides)
    return payload


async def _create(client: httpx.AsyncClient, code: str, **overrides: Any) -> int:
    response = await client.post("/cases", json=_payload(code, **overrides))
    assert response.status_code == 200, response.text
    return int(response.json()["id"])


async def test_batch_delete_soft_deletes_selected_cases(
    client: httpx.AsyncClient,
) -> None:
    marker = f"BATCH-DEL-{uuid.uuid4().hex[:8]}"
    active_id = await _create(client, f"{marker}-A")
    disabled_id = await _create(client, f"{marker}-D", status="DISABLED")
    keep_id = await _create(client, f"{marker}-R", status="DRAFT")
    try:
        already_deleted_id = await _create(client, f"{marker}-X")
        assert (await client.delete(f"/cases/{already_deleted_id}")).status_code == 200

        response = await client.post(
            "/cases/batch-delete",
            json={"ids": [active_id, disabled_id, active_id, already_deleted_id]},
        )
        assert response.status_code == 200, response.text
        result = response.json()
        # 重复 id 去重；已删除用例进入 missing，不重复计数。
        assert result["deleted"] == 2
        assert result["missing"] == [already_deleted_id]
        assert "已删除 2 条用例" in result["message"]

        assert (await client.get(f"/cases/{active_id}")).status_code == 404
        assert (await client.get(f"/cases/{disabled_id}")).status_code == 404
        assert (await client.get(f"/cases/{keep_id}")).status_code == 200

        listing = await client.get(
            "/cases", params={"keyword": marker, "page_size": 50}
        )
        assert listing.status_code == 200
        codes = {item["code"] for item in listing.json()["items"]}
        assert codes == {f"{marker}-R"}

        # 幂等：再次删除同批用例不会报错，也不会重复计数。
        again = await client.post(
            "/cases/batch-delete", json={"ids": [active_id, disabled_id]}
        )
        assert again.status_code == 200, again.text
        assert again.json()["deleted"] == 0
        assert set(again.json()["missing"]) == {active_id, disabled_id}
    finally:
        await client.delete(f"/cases/{keep_id}")


async def test_batch_delete_by_filters_deletes_all_matching_cases(
    client: httpx.AsyncClient,
) -> None:
    marker = f"BATCH-DEL-FILTER-{uuid.uuid4().hex[:8]}"
    owner = f"owner-{uuid.uuid4().hex[:8]}"
    active_id = await _create(client, f"{marker}-A", tags=[marker], owner=owner)
    disabled_id = await _create(
        client, f"{marker}-D", tags=[marker], owner=owner, status="DISABLED"
    )
    keep_id = await _create(client, f"{marker}-KEEP", tags=["other"], owner=owner)
    try:
        response = await client.post(
            "/cases/batch-delete", json={"tag": marker, "owner": owner}
        )
        assert response.status_code == 200, response.text
        result = response.json()
        assert result["deleted"] == 2
        assert result["missing"] == []
        assert "符合条件" in result["message"]

        assert (await client.get(f"/cases/{active_id}")).status_code == 404
        assert (await client.get(f"/cases/{disabled_id}")).status_code == 404
        assert (await client.get(f"/cases/{keep_id}")).status_code == 200
    finally:
        await client.delete(f"/cases/{keep_id}")


async def test_batch_delete_rejects_missing_scope(client: httpx.AsyncClient) -> None:
    response = await client.post("/cases/batch-delete", json={"ids": []})
    assert response.status_code == 422
    no_filters = await client.post("/cases/batch-delete", json={})
    assert no_filters.status_code == 422
