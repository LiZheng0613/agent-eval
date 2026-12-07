"""批量删除任务：可删任务删除、在途任务跳过、缺省编号与幂等性。"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from datetime import datetime, timedelta
from typing import Any

import httpx
import pytest
from sqlalchemy import delete, text

from agent_eval.db.session import SessionLocal
from agent_eval.main import app
from agent_eval.models.task import BatchTask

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


async def _first_case_id(client: httpx.AsyncClient) -> int:
    cases = (await client.get("/cases", params={"page_size": 1})).json()
    if not cases["items"]:
        pytest.skip("没有可用用例")
    return int(cases["items"][0]["id"])


async def _create_task(
    client: httpx.AsyncClient, case_id: int, **overrides: Any
) -> int:
    payload: dict[str, Any] = {
        "name": f"pytest batch delete {uuid.uuid4().hex[:6]}",
        "case_ids": [case_id],
        "auto_start": False,
    }
    payload.update(overrides)
    response = await client.post("/tasks", json=payload)
    assert response.status_code == 200, response.text
    return int(response.json()["id"])


async def test_batch_delete_removes_deletable_and_skips_pending(
    client: httpx.AsyncClient,
) -> None:
    case_id = await _first_case_id(client)
    moment = (datetime.now() + timedelta(hours=2)).replace(microsecond=0)
    plan_id = await _create_task(
        client,
        case_id,
        schedule_type="SCHEDULED",
        scheduled_at=moment.isoformat(),
    )
    pending_id = await _create_task(client, case_id, schedule_type="IMMEDIATE")
    missing_id = 2_000_000_000
    try:
        response = await client.post(
            "/tasks/batch-delete",
            json={"ids": [plan_id, pending_id, plan_id, missing_id]},
        )
        assert response.status_code == 200, response.text
        result = response.json()
        # 重复 id 去重；计划任务可删，等待启动的任务跳过，缺失 id 单独返回。
        assert result["deleted"] == 1
        assert [item["task_id"] for item in result["skipped"]] == [pending_id]
        assert "请先终止" in result["skipped"][0]["reason"]
        assert result["missing"] == [missing_id]
        assert "已删除 1 个任务" in result["message"]

        assert (await client.get(f"/tasks/{plan_id}")).status_code == 404
        assert (await client.get(f"/tasks/{pending_id}")).status_code == 200

        # 幂等：再次删除已删任务不会报错，也不会重复计数。
        again = await client.post("/tasks/batch-delete", json={"ids": [plan_id]})
        assert again.status_code == 200, again.text
        assert again.json()["deleted"] == 0
        assert again.json()["missing"] == [plan_id]
    finally:
        async with SessionLocal() as db:
            await db.execute(
                delete(BatchTask).where(BatchTask.id.in_([plan_id, pending_id]))
            )
            await db.commit()


async def test_batch_delete_rejects_empty_ids(client: httpx.AsyncClient) -> None:
    response = await client.post("/tasks/batch-delete", json={"ids": []})
    assert response.status_code == 422
