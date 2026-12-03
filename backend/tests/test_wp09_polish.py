"""WP-09：P3 级收口（索引漂移 / 任务编码 / 事实统计上限 / PAT 节流 / Worker 退出码）。"""

from __future__ import annotations

import asyncio
import re
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import delete, select

from billing_qa.core.config import settings
from billing_qa.core.security import (
    PAT_LAST_USED_THROTTLE_SECONDS,
    pat_last_used_due,
)
from billing_qa.db.base import now
from billing_qa.db.session import SessionLocal, open_bypass_session
from billing_qa.models.environment import Environment
from billing_qa.models.gold_query import FactResult
from billing_qa.models.workspace import Project
from billing_qa.services.engine.queue import (
    WORKER_DRAIN_RESTART_EXIT_CODE,
    WorkerRunner,
)
from billing_qa.services.engine.schedule import generate_task_code

pytestmark = pytest.mark.asyncio


# ---------------------------------------------------------------------- #
# P3-04 ORM 索引与迁移 DDL 一致
# ---------------------------------------------------------------------- #
def test_environment_orm_no_longer_declares_global_unique_code_index() -> None:
    indexes = {index.name: index for index in Environment.__table__.indexes}
    assert "ix_environment_code" not in indexes
    assert not any(index.unique and [c.name for c in index.columns] == ["code"] for index in indexes.values())
    # 编码唯一性改为项目维度（与迁移 DDL 一致）
    per_project = indexes["uq_environment_project_code"]
    assert per_project.unique and [c.name for c in per_project.columns] == ["project_id", "code"]


async def test_environment_orm_indexes_match_database() -> None:
    import psycopg
    from sqlalchemy.engine import make_url

    url = make_url(settings.sync_database_url).set(drivername="postgresql")
    async with open_bypass_session() as db:
        orm_index_names = {index.name for index in Environment.__table__.indexes}
    with psycopg.connect(url.render_as_string(hide_password=False), connect_timeout=5) as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT indexname FROM pg_indexes WHERE tablename = 'environment' AND indexname NOT LIKE 'pk_%'"
        )
        db_index_names = {row[0] for row in cur.fetchall()}
    assert orm_index_names == db_index_names, (orm_index_names, db_index_names)


# ---------------------------------------------------------------------- #
# P3-05 任务编码
# ---------------------------------------------------------------------- #
def test_generate_task_code_has_wide_random_segment_and_is_unique() -> None:
    codes = {generate_task_code() for _ in range(2000)}
    assert len(codes) == 2000
    for code in codes:
        assert re.fullmatch(r"BATCH\d{14}[0-9A-F]{8}", code), code


# ---------------------------------------------------------------------- #
# P3-08 /stats/facts limit 与 min_total
# ---------------------------------------------------------------------- #
async def _db_ready() -> bool:
    try:
        async with SessionLocal() as db:
            await db.execute(select(1))
        return True
    except Exception:
        return False


async def test_fact_stats_limit_and_min_total(monkeypatch: pytest.MonkeyPatch) -> None:
    from billing_qa.api.v1 import stats as stats_api
    from billing_qa.models.execution import ExecutionRecord
    from billing_qa.models.test_case import TestCase

    if not await _db_ready():
        pytest.skip("PostgreSQL 不可用")
    async with open_bypass_session() as db:
        project_id = int(
            (
                await db.execute(
                    select(Project.id).where(Project.code == settings.default_project_code)
                )
            ).scalar_one()
        )
        case_id = int((await db.execute(select(TestCase.id).limit(1))).scalar_one())
    stamp = uuid.uuid4().hex[:6]
    execution_ids: list[int] = []
    try:
        async with open_bypass_session() as db:
            for index in range(3):
                record = ExecutionRecord(
                    project_id=project_id,
                    trace_uid=str(uuid.uuid4()),
                    task_id=None,
                    case_id=case_id,
                    case_version=1,
                    source="DEBUG",
                    status="PASS",
                    started_at=now(),
                    finished_at=now(),
                )
                db.add(record)
                await db.flush()
                execution_ids.append(int(record.id))
                for fact_index in range(index + 1):
                    db.add(
                        FactResult(
                            execution_id=record.id,
                            project_id=project_id,
                            fact_id=f"wp09-{stamp}-{fact_index}",
                            kind="scalar",
                            passed=True,
                            is_gate=True,
                            created_at=now(),
                        )
                    )
            await db.commit()
        monkeypatch.setattr(settings, "stats_default_window_days", 30)
        async with SessionLocal() as db:
            everything = await stats_api.fact_stats(
                case_id=case_id, all_time=True, limit=1000, min_total=0, db=db
            )
            mine = [item for item in everything if item.fact_id.startswith(f"wp09-{stamp}-")]
            assert len(mine) == 3
            assert sorted(item.total for item in mine) == [1, 2, 3]
            limited = await stats_api.fact_stats(
                case_id=case_id, all_time=True, limit=2, min_total=0, db=db
            )
            assert len(limited) == 2
            filtered = await stats_api.fact_stats(
                case_id=case_id, all_time=True, limit=1000, min_total=2, db=db
            )
            assert all(item.total >= 2 for item in filtered)
            assert {item.total for item in filtered if item.fact_id.startswith(f"wp09-{stamp}-")} == {2, 3}
    finally:
        async with open_bypass_session() as db:
            await db.execute(delete(FactResult).where(FactResult.fact_id.like(f"wp09-{stamp}-%")))
            await db.execute(delete(ExecutionRecord).where(ExecutionRecord.id.in_(execution_ids)))
            await db.commit()


# ---------------------------------------------------------------------- #
# P3-09 PAT last_used_at 节流
# ---------------------------------------------------------------------- #
def test_pat_last_used_throttle() -> None:
    reference = datetime(2026, 12, 4, 12, 0, 0, tzinfo=UTC)
    assert pat_last_used_due(None) is True
    assert pat_last_used_due(reference - timedelta(seconds=10), reference) is False
    assert pat_last_used_due(reference - timedelta(seconds=299), reference) is False
    assert pat_last_used_due(reference - timedelta(seconds=PAT_LAST_USED_THROTTLE_SECONDS), reference) is True
    assert pat_last_used_due(reference - timedelta(hours=1), reference) is True
    # naive 时间按 UTC 解释
    assert pat_last_used_due(datetime(2026, 12, 4, 11, 0, 0), reference) is True


# ---------------------------------------------------------------------- #
# P3-10 Worker 排空退出码
# ---------------------------------------------------------------------- #
async def test_worker_drain_exit_codes_distinguish_stop_and_restart() -> None:
    stop_runner = WorkerRunner(worker_id="exit-stop", stage_filter="DEV", register=False)
    stop_runner._stopped_event = asyncio.Event()  # type: ignore[attr-defined]
    stop_runner.request_drain()
    assert stop_runner.drain_reason == "stop"
    await stop_runner.run(once=True)
    assert stop_runner.exit_code == 0

    restart_runner = WorkerRunner(worker_id="exit-restart", stage_filter="DEV", register=False)
    restart_runner._stopped_event = asyncio.Event()  # type: ignore[attr-defined]
    restart_runner.request_drain("restart")
    assert restart_runner.drain_reason == "restart"
    await restart_runner.run(once=True)
    assert restart_runner.exit_code == WORKER_DRAIN_RESTART_EXIT_CODE == 75

    # 重复调用不覆盖首个原因
    again = WorkerRunner(worker_id="exit-again", stage_filter="DEV", register=False)
    again.request_drain("stop")
    again.request_drain("restart")
    assert again.drain_reason == "stop"
    await again.stop()
