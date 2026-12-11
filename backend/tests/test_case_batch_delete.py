"""用例批量删除与回收站恢复：软删除、缺省编号、幂等性与误删恢复。"""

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


async def test_restore_soft_deleted_case_from_trash(
    client: httpx.AsyncClient,
) -> None:
    marker = f"BATCH-DEL-RESTORE-{uuid.uuid4().hex[:8]}"
    code = f"{marker}-A"
    case_id = await _create(client, code)
    try:
        assert (await client.delete(f"/cases/{case_id}")).status_code == 200
        assert (await client.get(f"/cases/{case_id}")).status_code == 404

        trash = await client.get(
            "/cases/trash", params={"keyword": code, "page_size": 50}
        )
        assert trash.status_code == 200, trash.text
        item = next(row for row in trash.json()["items"] if row["id"] == case_id)
        assert item["deleted_at"] is not None

        restored = await client.post(f"/cases/{case_id}/restore")
        assert restored.status_code == 200, restored.text
        body = restored.json()
        assert body["id"] == case_id
        assert body["status"] == "ACTIVE"
        assert body["deleted_at"] is None

        # 恢复后重新出现在普通列表，且不再出现在回收站。
        assert (await client.get(f"/cases/{case_id}")).status_code == 200
        listing = await client.get("/cases", params={"keyword": code})
        assert listing.status_code == 200
        assert any(row["id"] == case_id for row in listing.json()["items"])
        trash_after = await client.get("/cases/trash", params={"keyword": code})
        assert all(row["id"] != case_id for row in trash_after.json()["items"])

        # 未删除用例重复恢复应明确冲突，而不是静默成功。
        again = await client.post(f"/cases/{case_id}/restore")
        assert again.status_code == 409
    finally:
        # 用例可能仍处于删除态或已恢复态，两种状态都尝试清理一次。
        await client.delete(f"/cases/{case_id}")


async def test_batch_restore_soft_deleted_cases(
    client: httpx.AsyncClient,
) -> None:
    marker = f"BATCH-RESTORE-{uuid.uuid4().hex[:8]}"
    first_id = await _create(client, f"{marker}-A")
    second_id = await _create(client, f"{marker}-B")
    live_id = await _create(client, f"{marker}-LIVE")
    missing_id = 987_654_321
    try:
        assert (await client.delete(f"/cases/{first_id}")).status_code == 200
        assert (await client.delete(f"/cases/{second_id}")).status_code == 200

        response = await client.post(
            "/cases/batch-restore",
            json={"ids": [first_id, second_id, live_id, missing_id]},
        )
        assert response.status_code == 200, response.text
        result = response.json()
        assert result["restored"] == 2
        assert set(result["missing"]) == {live_id, missing_id}
        assert "已恢复 2 条用例" in result["message"]

        assert (await client.get(f"/cases/{first_id}")).status_code == 200
        assert (await client.get(f"/cases/{second_id}")).status_code == 200
        assert (await client.get(f"/cases/{live_id}")).status_code == 200

        trash = await client.get("/cases/trash", params={"keyword": marker})
        assert trash.status_code == 200
        assert trash.json()["total"] == 0

        # 重复恢复已恢复用例不会重复计数。
        again = await client.post(
            "/cases/batch-restore", json={"ids": [first_id, second_id]}
        )
        assert again.status_code == 200, again.text
        assert again.json()["restored"] == 0
        assert set(again.json()["missing"]) == {first_id, second_id}

        empty = await client.post("/cases/batch-restore", json={"ids": []})
        assert empty.status_code == 422
    finally:
        for case_id in (first_id, second_id, live_id):
            await client.delete(f"/cases/{case_id}")


async def test_batch_restore_select_all_matching_keyword(
    client: httpx.AsyncClient,
) -> None:
    marker = f"BATCH-RESTORE-ALL-{uuid.uuid4().hex[:8]}"
    first_id = await _create(client, f"{marker}-A")
    second_id = await _create(client, f"{marker}-B")
    live_id = await _create(client, f"{marker}-LIVE")
    try:
        assert (await client.delete(f"/cases/{first_id}")).status_code == 200
        assert (await client.delete(f"/cases/{second_id}")).status_code == 200

        response = await client.post(
            "/cases/batch-restore",
            json={
                "select_all": True,
                "keyword": marker,
                "expected_count": 2,
            },
        )
        assert response.status_code == 200, response.text
        result = response.json()
        assert result["restored"] == 2
        assert result["missing"] == []
        assert "已恢复 2 条用例" in result["message"]

        assert (await client.get(f"/cases/{first_id}")).status_code == 200
        assert (await client.get(f"/cases/{second_id}")).status_code == 200
        # 未删除的同关键词用例不会被误恢复（本来就在列表中）。
        assert (await client.get(f"/cases/{live_id}")).status_code == 200

        trash = await client.get("/cases/trash", params={"keyword": marker})
        assert trash.status_code == 200
        assert trash.json()["total"] == 0
    finally:
        for case_id in (first_id, second_id, live_id):
            await client.delete(f"/cases/{case_id}")


async def test_restore_preserves_original_status(
    client: httpx.AsyncClient,
) -> None:
    marker = f"RESTORE-STATUS-{uuid.uuid4().hex[:8]}"
    draft_code = f"{marker}-DRAFT"
    disabled_code = f"{marker}-DISABLED"
    draft_id = await _create(client, draft_code, status="DRAFT")
    disabled_id = await _create(client, disabled_code, status="DISABLED")
    try:
        assert (await client.delete(f"/cases/{draft_id}")).status_code == 200
        batch_delete = await client.post(
            "/cases/batch-delete", json={"ids": [disabled_id]}
        )
        assert batch_delete.status_code == 200, batch_delete.text

        trash = await client.get("/cases/trash", params={"keyword": marker})
        assert trash.status_code == 200, trash.text
        by_code = {row["code"]: row for row in trash.json()["items"]}
        assert by_code[draft_code]["deleted_from_status"] == "DRAFT"
        assert by_code[disabled_code]["deleted_from_status"] == "DISABLED"

        restored = await client.post(f"/cases/{draft_id}/restore")
        assert restored.status_code == 200, restored.text
        assert restored.json()["status"] == "DRAFT"

        batch = await client.post(
            "/cases/batch-restore", json={"ids": [disabled_id]}
        )
        assert batch.status_code == 200, batch.text
        detail = await client.get(f"/cases/{disabled_id}")
        assert detail.status_code == 200
        assert detail.json()["status"] == "DISABLED"
    finally:
        for case_id in (draft_id, disabled_id):
            await client.delete(f"/cases/{case_id}")


async def test_batch_restore_rejects_stale_expected_count(
    client: httpx.AsyncClient,
) -> None:
    marker = f"RESTORE-COUNT-{uuid.uuid4().hex[:8]}"
    case_id = await _create(client, f"{marker}-A")
    try:
        assert (await client.delete(f"/cases/{case_id}")).status_code == 200

        stale = await client.post(
            "/cases/batch-restore",
            json={
                "select_all": True,
                "keyword": marker,
                "expected_count": 99,
            },
        )
        assert stale.status_code == 409, stale.text
        assert "筛选结果已变化" in stale.text

        # 数量一致时才允许恢复。
        fresh = await client.post(
            "/cases/batch-restore",
            json={
                "select_all": True,
                "keyword": marker,
                "expected_count": 1,
            },
        )
        assert fresh.status_code == 200, fresh.text
        assert fresh.json()["restored"] == 1
    finally:
        await client.delete(f"/cases/{case_id}")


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
