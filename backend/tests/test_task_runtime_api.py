"""任务运行态配置 API 集成测试。"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator

import httpx
import pytest
from sqlalchemy import delete, text

from billing_qa.db.session import SessionLocal
from billing_qa.main import app
from billing_qa.models.task import BatchTask

pytestmark = pytest.mark.asyncio

CASE_CODE = "DEMO-SINGLE-001"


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
        pytest.skip("PostgreSQL 不可用")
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


async def _case_id(client: httpx.AsyncClient) -> int:
    cases = (await client.get("/cases", params={"page_size": 200})).json()
    target = next((item for item in cases["items"] if item["code"] == CASE_CODE), None)
    if target is None:
        pytest.skip(f"缺少演示用例 {CASE_CODE}")
    return int(target["id"])


async def _delete_task(task_id: int) -> None:
    async with SessionLocal() as db:
        await db.execute(delete(BatchTask).where(BatchTask.id == task_id))
        await db.commit()


async def test_update_runtime_config_for_pending_task(client: httpx.AsyncClient) -> None:
    case_id = await _case_id(client)
    created = await client.post(
        "/tasks",
        json={
            "name": f"pytest runtime {uuid.uuid4().hex[:6]}",
            "case_ids": [case_id],
            "auto_start": False,
            "concurrency": 1,
            "qps_limit": 2,
            "retry_on_error": True,
            "max_error_retries": 1,
            "retry_backoff_seconds": 1,
        },
    )
    assert created.status_code == 200, created.text
    task_id = int(created.json()["id"])
    try:
        response = await client.put(
            f"/tasks/{task_id}/runtime-config",
            json={
                "concurrency": 8,
                "qps_limit": 20,
                "retry_on_error": False,
                "max_error_retries": 3,
                "retry_backoff_seconds": 5,
                "enable_self_check": True,
            },
        )
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["concurrency"] == 8
        assert body["qps_limit"] == 20
        assert body["retry_on_error"] is False
        assert body["retry_on_env_error"] is False
        assert body["max_error_retries"] == 3
        assert body["max_env_retries"] == 3
        assert body["retry_backoff_seconds"] == 5
        assert body["enable_self_check"] is True

        detail = (await client.get(f"/tasks/{task_id}")).json()
        assert detail["concurrency"] == 8
        assert detail["max_error_retries"] == 3
        assert detail["enable_self_check"] is True

        async with SessionLocal() as db:
            row = await db.get(BatchTask, task_id)
            assert row is not None
            assert row.concurrency == 8
            assert row.max_env_retries == 3
    finally:
        await _delete_task(task_id)


async def test_update_runtime_config_rejects_invalid_values(
    client: httpx.AsyncClient,
) -> None:
    case_id = await _case_id(client)
    created = await client.post(
        "/tasks",
        json={
            "name": f"pytest runtime invalid {uuid.uuid4().hex[:6]}",
            "case_ids": [case_id],
            "auto_start": False,
        },
    )
    assert created.status_code == 200, created.text
    task_id = int(created.json()["id"])
    try:
        invalid = await client.put(
            f"/tasks/{task_id}/runtime-config", json={"concurrency": 0}
        )
        assert invalid.status_code == 422
        empty = await client.put(f"/tasks/{task_id}/runtime-config", json={})
        assert empty.status_code == 422
    finally:
        await _delete_task(task_id)


async def test_update_runtime_config_rejects_finished_task(
    client: httpx.AsyncClient,
) -> None:
    case_id = await _case_id(client)
    created = await client.post(
        "/tasks",
        json={
            "name": f"pytest runtime finished {uuid.uuid4().hex[:6]}",
            "case_ids": [case_id],
            "auto_start": False,
        },
    )
    assert created.status_code == 200, created.text
    task_id = int(created.json()["id"])
    try:
        async with SessionLocal() as db:
            row = await db.get(BatchTask, task_id)
            assert row is not None
            row.status = "COMPLETED"
            row.control_state = "FINISHED"
            await db.commit()
        response = await client.put(
            f"/tasks/{task_id}/runtime-config", json={"concurrency": 2}
        )
        assert response.status_code == 409
    finally:
        await _delete_task(task_id)
