"""批量任务处理视图 API 回归。"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator
from datetime import datetime, timedelta

import httpx
import pytest
from sqlalchemy import delete, text

from agent_eval.db.session import SessionLocal
from agent_eval.main import app
from agent_eval.models.case_triage import CaseTriage
from agent_eval.models.execution import ExecutionRecord
from agent_eval.models.task import BatchTask
from agent_eval.models.test_case import TestCase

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
        pytest.skip("PostgreSQL 未就绪，triage API 集成测试跳过")
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://test/api/v1", timeout=120
        ) as http:
            response = await http.post(
                "/auth/login", json={"username": "admin", "password": "admin123"}
            )
            assert response.status_code == 200, response.text
            http.headers["Authorization"] = f"Bearer {response.json()['access_token']}"
            yield http


async def test_triage_queue_includes_in_progress_assigned_to_others(
    client: httpx.AsyncClient,
) -> None:
    """工作队列 = 全部未关闭需处理项：他人负责且未超期的「处理中」也必须可见，
    「全部需处理」额外包含已关闭记录。"""
    marker = uuid.uuid4().hex[:8]
    now = datetime.now()
    task_id: int = 0
    case_ids: list[int] = []
    try:
        async with SessionLocal() as db:
            cases: list[TestCase] = []
            for suffix, owner in (("open", "other-owner"), ("done", "other-owner")):
                case = TestCase(
                    code=f"TRIAGE-QUEUE-{suffix.upper()}-{marker}",
                    name=f"pytest 队列 {suffix} {marker}",
                    case_type="SINGLE",
                    status="ACTIVE",
                    priority="P1",
                    tags=["triage", "pytest"],
                    owner=owner,
                    current_version=1,
                    dedupe_hash=f"triage-queue-{suffix}-{marker}",
                    expected_answer="ok",
                )
                db.add(case)
                cases.append(case)
            await db.flush()
            case_ids = [int(case.id) for case in cases]

            task = BatchTask(
                code=f"TRIAGE-QUEUE-TASK-{marker}",
                name=f"pytest 队列任务 {marker}",
                status="COMPLETED",
                control_state="FINISHED",
                case_ids=case_ids,
                total_cases=2,
                finished_cases=2,
                fail_count=2,
                concurrency=1,
                qps_limit=5.0,
                schedule_type="IMMEDIATE",
                schedule_active=False,
                created_by="admin",
                started_at=now - timedelta(minutes=3),
                finished_at=now - timedelta(minutes=2),
            )
            db.add(task)
            await db.flush()
            task_id = int(task.id)
            stages = (
                ("IN_PROGRESS", "someone-else", now + timedelta(days=1)),
                ("DONE", None, None),
            )
            for index, case_id in enumerate(case_ids):
                execution = ExecutionRecord(
                    trace_uid=f"trace-triage-queue-{marker}-{index}",
                    task_id=task_id,
                    case_id=case_id,
                    case_version=1,
                    source="BATCH",
                    status="FAIL",
                    pass_flag=False,
                    total_score=42.0,
                    turns_used=2,
                    max_turns=5,
                    latency_ms=1200.0,
                    started_at=now - timedelta(minutes=3),
                    finished_at=now - timedelta(minutes=2),
                )
                db.add(execution)
                await db.flush()
                stage, assignee, due_at = stages[index]
                db.add(
                    CaseTriage(
                        project_id=int(task.project_id),
                        task_id=task_id,
                        execution_id=int(execution.id),
                        case_id=case_id,
                        stage=stage,
                        assignee=assignee,
                        due_at=due_at,
                        issue_type="SYSTEM" if stage == "DONE" else None,
                        version=1,
                        created_by="admin",
                        updated_by="admin",
                    )
                )
            await db.commit()

        queue = await client.get(
            f"/tasks/{task_id}/triage/items",
            params={"scope": "queue", "page_size": 50},
        )
        assert queue.status_code == 200, queue.text
        queue_payload = queue.json()
        assert queue_payload["total"] == 1, queue_payload
        assert queue_payload["items"][0]["triage"]["stage"] == "IN_PROGRESS"
        assert queue_payload["items"][0]["triage"]["assignee"] == "someone-else"

        all_items = await client.get(
            f"/tasks/{task_id}/triage/items",
            params={"scope": "actionable", "page_size": 50},
        )
        assert all_items.status_code == 200, all_items.text
        assert all_items.json()["total"] == 2, all_items.json()
    finally:
        async with SessionLocal() as db:
            if task_id:
                await db.execute(delete(BatchTask).where(BatchTask.id == task_id))
            if case_ids:
                await db.execute(delete(TestCase).where(TestCase.id.in_(case_ids)))
            await db.commit()


async def test_task_triage_auto_assign_and_close_guard(
    client: httpx.AsyncClient,
) -> None:
    marker = uuid.uuid4().hex[:8]
    now = datetime.now()
    task_id: int = 0
    case_id: int = 0
    execution_id: int = 0
    try:
        async with SessionLocal() as db:
            case = TestCase(
                code=f"TRIAGE-{marker}",
                name=f"pytest 处理视图 {marker}",
                case_type="SINGLE",
                status="ACTIVE",
                priority="P1",
                tags=["triage", "pytest"],
                owner="admin",
                current_version=1,
                dedupe_hash=f"triage-{marker}",
                expected_answer="ok",
            )
            db.add(case)
            await db.flush()
            case_id = int(case.id)
            task = BatchTask(
                code=f"TRIAGE-TASK-{marker}",
                name=f"pytest 处理视图任务 {marker}",
                status="COMPLETED",
                control_state="FINISHED",
                case_ids=[case_id],
                total_cases=1,
                finished_cases=1,
                fail_count=1,
                concurrency=1,
                qps_limit=5.0,
                schedule_type="IMMEDIATE",
                schedule_active=False,
                created_by="admin",
                started_at=now - timedelta(minutes=3),
                finished_at=now - timedelta(minutes=2),
            )
            db.add(task)
            await db.flush()
            task_id = int(task.id)
            execution = ExecutionRecord(
                trace_uid=f"trace-triage-{marker}",
                task_id=task_id,
                case_id=case_id,
                case_version=1,
                source="BATCH",
                status="FAIL",
                pass_flag=False,
                total_score=42.0,
                turns_used=2,
                max_turns=5,
                latency_ms=1200.0,
                started_at=now - timedelta(minutes=3),
                finished_at=now - timedelta(minutes=2),
            )
            db.add(execution)
            await db.commit()
            execution_id = int(execution.id)

        summary, assignees = await asyncio.gather(
            client.get(f"/tasks/{task_id}/triage/summary"),
            client.get(f"/tasks/{task_id}/triage/assignees"),
        )
        assert summary.status_code == 200, summary.text
        assert assignees.status_code == 200, assignees.text
        payload = summary.json()
        assert payload["total"] == 1
        assert payload["counts"]["in_progress"] == 1
        assert payload["auto_assigned"] == 1
        assert payload["unassigned"] == 0

        items = await client.get(f"/tasks/{task_id}/triage/items")
        assert items.status_code == 200, items.text
        item = items.json()["items"][0]
        assert item["triage"]["assignee"] == "admin"
        assert item["triage"]["assign_source"] == "OWNER"
        assert item["triage"]["auto_assigned"] is True
        version = item["triage"]["version"]

        rejected = await client.patch(
            f"/tasks/{task_id}/triage/items/{execution_id}",
            json={"stage": "DONE", "version": version},
        )
        assert rejected.status_code == 422

        updated = await client.patch(
            f"/tasks/{task_id}/triage/items/{execution_id}",
            json={
                "stage": "DONE",
                "issue_type": "SYSTEM",
                "root_cause": "目标接口超时",
                "note": "pytest close",
                "version": version,
            },
        )
        assert updated.status_code == 200, updated.text
        triage = updated.json()["triage"]
        assert triage["stage"] == "DONE"
        assert triage["issue_type"] == "SYSTEM"
        assert triage["version"] == version + 1

        events = await client.get(
            f"/tasks/{task_id}/triage/items/{execution_id}/events"
        )
        assert events.status_code == 200, events.text
        actions = [event["action"] for event in events.json()]
        assert "CREATE" in actions
        assert "CLOSE" in actions

        reopened = await client.patch(
            f"/tasks/{task_id}/triage/items/{execution_id}",
            json={"stage": "IN_PROGRESS", "version": triage["version"]},
        )
        assert reopened.status_code == 200, reopened.text
        reopened_triage = reopened.json()["triage"]
        assert reopened_triage["stage"] == "IN_PROGRESS"

        cleared = await client.patch(
            f"/tasks/{task_id}/triage/items/{execution_id}",
            json={"assignee": None, "version": reopened_triage["version"]},
        )
        assert cleared.status_code == 200, cleared.text
        assert cleared.json()["triage"]["stage"] == "UNASSIGNED"
        assert cleared.json()["triage"]["assignee"] is None

        conflict = await client.patch(
            f"/tasks/{task_id}/triage/items/{execution_id}",
            json={"stage": "DONE", "issue_type": "SYSTEM", "version": version},
        )
        assert conflict.status_code == 409

        missing_version = await client.patch(
            f"/tasks/{task_id}/triage/items/{execution_id}",
            json={"stage": "IN_PROGRESS"},
        )
        assert missing_version.status_code == 422

        bulk = await client.post(
            f"/tasks/{task_id}/triage/bulk",
            json={
                "execution_ids": [execution_id],
                "action": "assign",
                "strategy": "SPECIFIC",
                "assignee": "admin",
            },
        )
        assert bulk.status_code == 200, bulk.text
        assert bulk.json()["updated"] == 1

        skipped = await client.post(
            f"/tasks/{task_id}/triage/bulk",
            json={"execution_ids": [execution_id], "action": "skip"},
        )
        assert skipped.status_code == 200, skipped.text
        assert skipped.json()["updated"] == 1

        closed_bulk = await client.post(
            f"/tasks/{task_id}/triage/bulk",
            json={"execution_ids": [execution_id], "action": "progress"},
        )
        assert closed_bulk.status_code == 200, closed_bulk.text
        assert closed_bulk.json()["updated"] == 0
        assert closed_bulk.json()["skipped"] == 1
    finally:
        async with SessionLocal() as db:
            if task_id:
                await db.execute(delete(BatchTask).where(BatchTask.id == task_id))
            if case_id:
                await db.execute(delete(TestCase).where(TestCase.id == case_id))
            await db.commit()
