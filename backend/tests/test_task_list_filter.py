"""P2-03：任务列表按状态筛选改为 SQL 下推过滤 + LIMIT/OFFSET 分页。"""

from __future__ import annotations

import uuid
from datetime import timedelta
from typing import Any

import pytest
from sqlalchemy import delete, event, select

from billing_qa.api.v1.tasks import list_tasks
from billing_qa.core.config import settings
from billing_qa.db.base import now
from billing_qa.db.session import SessionLocal, engine
from billing_qa.models.enums import TaskStatus
from billing_qa.models.task import BatchTask

pytestmark = pytest.mark.asyncio


async def _db_ready() -> bool:
    try:
        async with SessionLocal() as db:
            await db.execute(select(1))
        return True
    except Exception:
        return False


async def _mk_task(code: str, status: str, **overrides: Any) -> int:
    values = {
        "code": code,
        "name": f"filter-{code}",
        "status": status,
        "control_state": "RUNNING",
        "case_ids": [],
        "total_cases": 0,
        "concurrency": 1,
        "qps_limit": 0,
        "schedule_type": "IMMEDIATE",
        "schedule_active": False,
        "retry_on_env_error": False,
        "max_env_retries": 0,
        "retry_on_error": False,
        "max_error_retries": 0,
        "created_by": "pytest",
        "created_at": now() + timedelta(seconds=uuid.uuid4().int % 1000),
    }
    values.update(overrides)
    async with SessionLocal() as db:
        task = BatchTask(**values)
        db.add(task)
        await db.commit()
        return int(task.id)


@pytest.fixture
def capture_sql():
    statements: list[str] = []

    def _before(conn: Any, cursor: Any, statement: str, parameters: Any, context: Any, executemany: Any) -> None:
        statements.append(" ".join(statement.split()))

    event.listen(engine.sync_engine, "before_cursor_execute", _before)
    yield statements
    event.remove(engine.sync_engine, "before_cursor_execute", _before)


async def test_status_filter_uses_sql_pagination_and_keeps_semantics(capture_sql: list[str]) -> None:
    if not await _db_ready():
        pytest.skip("PostgreSQL 不可用")
    marker = uuid.uuid4().hex[:6]
    created: list[int] = []
    try:
        completed = [await _mk_task(f"FLT-{marker}-C{index}", "COMPLETED") for index in range(5)]
        aborted = [await _mk_task(f"FLT-{marker}-A{index}", "ABORTED") for index in range(3)]
        created = [*completed, *aborted]
        # 多轮链根：根行 COMPLETED，但第二轮仍在运行 → 展示状态 RUNNING
        root_id = await _mk_task(f"FLT-{marker}-ROOT", "COMPLETED", repeat_rounds=3, round_index=1)
        created.append(root_id)
        async with SessionLocal() as db:
            db.add(
                BatchTask(
                    code=f"FLT-{marker}-R2",
                    name="chain round 2",
                    status="RUNNING",
                    control_state="RUNNING",
                    case_ids=[],
                    total_cases=0,
                    concurrency=1,
                    qps_limit=0,
                    schedule_type="IMMEDIATE",
                    schedule_active=True,
                    schedule_source_id=root_id,
                    round_prev_id=root_id,
                    round_index=2,
                    repeat_rounds=3,
                    created_by="pytest",
                )
            )
            await db.commit()
            created.append(
                int((await db.execute(select(BatchTask.id).where(BatchTask.code == f"FLT-{marker}-R2"))).scalar_one())
            )

        # 只看 COMPLETED：链根应被排除（展示状态为 RUNNING）
        page = await _list(status=TaskStatus.COMPLETED, keyword=marker)
        assert page.total == 5
        assert len(page.items) == 5
        assert root_id not in {item.id for item in page.items}
        # 只看 RUNNING：链根被链状态筛选命中
        page_running = await _list(status=TaskStatus.RUNNING, keyword=marker)
        assert page_running.total == 1
        assert page_running.items[0].id == root_id
        # 只看 ABORTED 并分页
        page_aborted = await _list(status=TaskStatus.ABORTED, keyword=marker, page=2, page_size=2)
        assert page_aborted.total == 3
        assert len(page_aborted.items) == 1

        # 关键断言：状态筛选路径的分页查询由 SQL LIMIT/OFFSET 完成，
        # 且不存在不带 LIMIT 的整表 batch_task 列查询
        paged = [
            sql
            for sql in capture_sql
            if "FROM batch_task" in sql and "LIMIT" in sql and "all_matched_ids" in sql
        ]
        assert paged, "状态筛选查询应带 LIMIT 并基于 all_matched_ids CTE"
        unbounded = [
            sql
            for sql in capture_sql
            if sql.lstrip().upper().startswith("SELECT")
            and "batch_task.schedule_active" in sql
            and "batch_task.last_run_at" in sql
            and "LIMIT" not in sql
            and "repeat_rounds >" not in sql
        ]
        assert unbounded == [], "不应存在无 LIMIT 的全表 batch_task 轻量列扫描（链根子集扫描除外）"
    finally:
        async with SessionLocal() as db:
            if created:
                await db.execute(delete(BatchTask).where(BatchTask.id.in_(created)))
            await db.commit()


async def _list(**kwargs: Any):
    kwargs.setdefault("page", 1)
    kwargs.setdefault("page_size", 20)
    kwargs.setdefault("include_runs", False)
    kwargs.setdefault("schedule_type", None)
    async with SessionLocal() as db:
        return await list_tasks(db=db, **kwargs)  # type: ignore[arg-type]
