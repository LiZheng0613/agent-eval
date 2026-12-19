"""WP2 终极审查域 C（C-01..C-04）与域 D（D-01..D-08）回归测试。"""

from __future__ import annotations

import time
import uuid
from datetime import timedelta
from decimal import Decimal
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from sqlalchemy import delete, select

from agent_eval.api.v1 import tasks as tasks_api
from agent_eval.core.context import project_context
from agent_eval.core.exceptions import NotFoundError
from agent_eval.db.base import now
from agent_eval.db.session import open_bypass_session
from agent_eval.main import app
from agent_eval.mcp.client import BackendError
from agent_eval.mcp.tools import infra as infra_tool
from agent_eval.mcp.tools.cases import case_governance
from agent_eval.models.case_triage import CaseTriage, CaseTriageEvent
from agent_eval.models.case_workbench import CaseExecutionStat
from agent_eval.models.enums import ExecutionSource, ExecutionStatus
from agent_eval.models.execution import ExecutionRecord
from agent_eval.models.task import BatchTask
from agent_eval.models.test_case import TestCase
from agent_eval.models.workspace import Project
from agent_eval.schemas.case import FactAtom
from agent_eval.services.adapter.sse import consume_sse
from agent_eval.services.case_workbench.exec_stats import refresh_case_execution_stat
from agent_eval.services.engine import queue as queue_module
from agent_eval.services.engine.rule_evaluator import extract_amounts, extract_claim_atoms
from agent_eval.services.engine.scheduler import BatchScheduler
from agent_eval.services.grading.matchers import _match_keyword, match_banned, match_fact
from agent_eval.services.grading.normalize import (
    contains_any,
    contains_any_unnegated,
    iter_unnegated_numbers,
)
from agent_eval.services.notifications.matcher import _best_subscription
from agent_eval.services.storage.trace_store import TraceFileStore, TraceStorageError
from agent_eval.services.triage import service as triage_service


def _sfx() -> str:
    return uuid.uuid4().hex[:8]


class _FakeSseResponse:
    encoding = "utf-8"

    def __init__(self, chunks: list[bytes]) -> None:
        self._chunks = chunks

    async def aiter_bytes(self):
        for chunk in self._chunks:
            yield chunk


class _FakeClient:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str, dict[str, Any]]] = []

    async def request_json(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json_body: Any = None,
        timeout: float | None = None,
    ) -> Any:
        self.calls.append(
            (method.upper(), path, {"params": params, "json": json_body})
        )
        return {"ok": True}


@pytest.fixture
async def client():
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://test/api/v1", timeout=60
        ) as http:
            resp = await http.post(
                "/auth/login", json={"username": "admin", "password": "admin123"}
            )
            assert resp.status_code == 200, resp.text
            http.headers["Authorization"] = f"Bearer {resp.json()['access_token']}"
            yield http


async def _dev_project(db) -> Project:
    project = (
        await db.execute(select(Project).where(Project.code == "ask-bill-dev"))
    ).scalar_one()
    return project


async def _new_case(db, project_id: int, code: str) -> TestCase:
    case = TestCase(
        project_id=project_id,
        code=code,
        name=code,
        case_type="SINGLE",
        status="ACTIVE",
        priority="P1",
        query="q",
        current_version=1,
    )
    db.add(case)
    await db.flush()
    return case


async def _cleanup_task_tree(
    task_id: int | None,
    case_ids: list[int],
    execution_ids: list[int],
    *,
    project_id: int | None = None,
    triage_ids: list[int] | None = None,
) -> None:
    async with open_bypass_session() as db:
        ids = set(triage_ids or [])
        if task_id:
            rows = (
                await db.execute(
                    select(CaseTriage.id).where(CaseTriage.task_id == task_id)
                )
            ).scalars().all()
            ids.update(int(item) for item in rows)
        if ids:
            await db.execute(
                delete(CaseTriageEvent).where(
                    CaseTriageEvent.triage_id.in_(sorted(ids))
                )
            )
            await db.execute(delete(CaseTriage).where(CaseTriage.id.in_(sorted(ids))))
        if execution_ids:
            await db.execute(
                delete(ExecutionRecord).where(ExecutionRecord.id.in_(execution_ids))
            )
        if case_ids:
            if project_id is not None:
                await db.execute(
                    delete(CaseExecutionStat).where(
                        CaseExecutionStat.project_id == project_id,
                        CaseExecutionStat.case_id.in_(case_ids),
                    )
                )
            await db.execute(delete(TestCase).where(TestCase.id.in_(case_ids)))
        if task_id:
            await db.execute(delete(BatchTask).where(BatchTask.id == task_id))
        await db.commit()


# --------------------------------------------------------------------------- #
# 域 C
# --------------------------------------------------------------------------- #
@pytest.mark.asyncio
async def test_c01_annotation_syncs_materialized_triage_single_source(
    client: httpx.AsyncClient,
) -> None:
    suffix = _sfx()
    task_id = 0
    case_ids: list[int] = []
    execution_ids: list[int] = []
    triage_ids: list[int] = []
    try:
        async with open_bypass_session() as db:
            dev = await _dev_project(db)
            project_id = int(dev.id)
            case = await _new_case(db, project_id, f"WP2-C01-{suffix}")
            task = BatchTask(
                project_id=project_id,
                code=f"WP2-C01-T-{suffix}",
                name=f"WP2 C01 {suffix}",
                status="COMPLETED",
                control_state="FINISHED",
                case_ids=[int(case.id)],
                total_cases=1,
                finished_cases=1,
                fail_count=1,
                concurrency=1,
                schedule_type="IMMEDIATE",
                schedule_active=False,
                created_by="admin",
                started_at=now() - timedelta(minutes=3),
                finished_at=now() - timedelta(minutes=2),
            )
            db.add(task)
            await db.flush()
            execution = ExecutionRecord(
                project_id=project_id,
                trace_uid=f"wp2-c01-{suffix}",
                task_id=task.id,
                case_id=case.id,
                case_version=1,
                source="BATCH",
                status="FAIL",
                pass_flag=False,
                total_score=20.0,
                started_at=now() - timedelta(minutes=2),
                finished_at=now() - timedelta(minutes=1),
            )
            db.add(execution)
            await db.flush()
            triage = CaseTriage(
                project_id=project_id,
                task_id=task.id,
                execution_id=execution.id,
                case_id=case.id,
                stage="IN_PROGRESS",
                assignee="admin",
                case_owner="admin",
                assign_source="OWNER",
                auto_assigned=True,
                priority="P1",
                issue_type="SYSTEM",
                root_cause="old root",
                note="old note",
                version=1,
                created_by="system",
                updated_by="system",
            )
            db.add(triage)
            await db.flush()
            db.add(
                CaseTriageEvent(
                    project_id=project_id,
                    triage_id=triage.id,
                    action="CREATE",
                    to_stage="IN_PROGRESS",
                    actor="system",
                    note="init",
                )
            )
            await db.commit()
            task_id, case_id, execution_id, triage_id, project_id = (
                int(task.id),
                int(case.id),
                int(execution.id),
                int(triage.id),
                int(project_id),
            )
            case_ids.append(case_id)
            execution_ids.append(execution_id)
            triage_ids.append(triage_id)

        headers = {"X-Project-Id": str(project_id)}
        resp = await client.patch(
            f"/executions/{execution_id}/annotation",
            headers=headers,
            json={
                "manual_issue_type": "DATA",
                "manual_root_cause": "new root",
                "manual_note": "new note",
            },
        )
        assert resp.status_code == 200, resp.text
        assert resp.json()["manual_issue_type"] == "DATA"

        async with open_bypass_session() as db:
            execution = await db.get(ExecutionRecord, execution_id)
            triage = await db.get(CaseTriage, triage_id)
            assert execution is not None and triage is not None
            assert execution.manual_issue_type == "DATA"
            assert execution.manual_root_cause == "new root"
            assert execution.manual_note == "new note"
            assert triage.issue_type == "DATA"
            assert triage.root_cause == "new root"
            assert triage.note == "new note"
            assert triage.version == 2
            events = (
                await db.execute(
                    select(CaseTriageEvent)
                    .where(CaseTriageEvent.triage_id == triage_id)
                    .order_by(CaseTriageEvent.id)
                )
            ).scalars().all()
            assert any(
                event.action == "ANNOTATE_SYNC" and event.actor == "admin"
                for event in events
            )

        # 过滤、聚类与 DTO 返回同一有效值。
        data_resp = await client.get(
            f"/tasks/{task_id}/triage/items",
            headers=headers,
            params={"issue_type": "DATA", "scope": "actionable"},
        )
        assert data_resp.status_code == 200, data_resp.text
        items = data_resp.json()["items"]
        assert len(items) == 1
        assert items[0]["triage"]["issue_type"] == "DATA"
        assert items[0]["triage"]["root_cause"] == "new root"
        assert items[0]["triage"]["note"] == "new note"
        old_resp = await client.get(
            f"/tasks/{task_id}/triage/items",
            headers=headers,
            params={"issue_type": "SYSTEM"},
        )
        assert old_resp.json()["total"] == 0

        # 历史不同步数据：执行表人工字段更新但物化行仍旧，读取仍以人工字段为准。
        async with open_bypass_session() as db:
            await db.execute(
                ExecutionRecord.__table__.update()
                .where(ExecutionRecord.id == execution_id)
                .values(
                    manual_issue_type="ENVIRONMENT",
                    manual_root_cause="legacy root",
                    manual_note="legacy note",
                )
            )
            await db.commit()
        legacy_resp = await client.get(
            f"/tasks/{task_id}/triage/items",
            headers=headers,
            params={"issue_type": "ENVIRONMENT"},
        )
        assert legacy_resp.status_code == 200, legacy_resp.text
        legacy_items = legacy_resp.json()["items"]
        assert len(legacy_items) == 1
        assert legacy_items[0]["triage"]["issue_type"] == "ENVIRONMENT"
        assert legacy_items[0]["triage"]["root_cause"] == "legacy root"
        assert legacy_items[0]["triage"]["note"] == "legacy note"

        # 抽屉保存新值后不得回写旧物化值，且同步到执行表。
        save = await client.patch(
            f"/tasks/{task_id}/triage/items/{execution_id}",
            headers=headers,
            json={
                "root_cause": "drawer root",
                "note": "drawer note",
                "issue_type": "ENVIRONMENT",
                "version": 2,
            },
        )
        assert save.status_code == 200, save.text
        async with open_bypass_session() as db:
            execution = await db.get(ExecutionRecord, execution_id)
            assert execution is not None
            assert execution.manual_issue_type == "ENVIRONMENT"
            assert execution.manual_root_cause == "drawer root"
            assert execution.manual_note == "drawer note"
    finally:
        await _cleanup_task_tree(
            task_id,
            case_ids,
            execution_ids,
            project_id=locals().get("project_id"),
            triage_ids=triage_ids,
        )


@pytest.mark.asyncio
async def test_c02_delete_trace_handles_historical_team_prefix_safely(
    tmp_path,
) -> None:
    store = TraceFileStore()
    project_id = 43101
    other_project_id = 43102
    execution_id = 701
    base = store.root / "old-domain" / "qa" / f"p_{project_id}" / "2026-01" / "t_1"
    base.mkdir(parents=True, exist_ok=True)
    main = base / f"exec_{execution_id}.json.zst"
    journal = base / f"exec_{execution_id}.journal.json.zst"
    secrets = base / f"exec_{execution_id}.secrets.enc"
    for path in (main, journal, secrets):
        path.write_bytes(b"data")
    ref = (
        f"old-domain/qa/p_{project_id}/2026-01/t_1/"
        f"exec_{execution_id}.json.zst"
    )
    assert (
        await store.delete_execution_trace(
            project_id=project_id,
            ref=ref,
            domain_code="new-domain",
            stage="dev",
        )
        is True
    )
    assert not any(path.exists() for path in (main, journal, secrets))

    # 删除任务清理路径同样兼容历史分片。
    cleanup_base = (
        store.root / "legacy-domain" / "dev" / f"p_{project_id}" / "2026-02" / "t_9"
    )
    cleanup_base.mkdir(parents=True, exist_ok=True)
    cleanup_main = cleanup_base / "exec_702.json.zst"
    cleanup_journal = cleanup_base / "exec_702.journal.json.zst"
    cleanup_secrets = cleanup_base / "exec_702.secrets.enc"
    for path in (cleanup_main, cleanup_journal, cleanup_secrets):
        path.write_bytes(b"data")
    await tasks_api._cleanup_purged_traces(
        [
            {
                "execution_id": 702,
                "project_id": project_id,
                "trace_ref": (
                    f"legacy-domain/dev/p_{project_id}/2026-02/t_9/"
                    "exec_702.json.zst"
                ),
                "domain_code": "current-domain",
                "stage": "qa",
                "task_id": 9,
            }
        ]
    )
    assert not any(
        path.exists()
        for path in (cleanup_main, cleanup_journal, cleanup_secrets)
    )

    # 跨项目与越界路径绝不允许删除。
    foreign_base = (
        store.root / "old-domain" / "qa" / f"p_{other_project_id}" / "2026-01" / "t_1"
    )
    foreign_base.mkdir(parents=True, exist_ok=True)
    foreign_main = foreign_base / "exec_703.json.zst"
    foreign_main.write_bytes(b"data")
    with pytest.raises(TraceStorageError):
        await store.delete_execution_trace(
            project_id=project_id,
            ref=(
                f"old-domain/qa/p_{other_project_id}/2026-01/t_1/"
                "exec_703.json.zst"
            ),
            domain_code="new-domain",
            stage="dev",
        )
    assert foreign_main.exists()
    with pytest.raises(TraceStorageError):
        await store.delete_execution_trace(
            project_id=project_id,
            ref=f"p_{project_id}/../p_{other_project_id}/2026-01/t_1/exec_703.json.zst",
            domain_code="new-domain",
            stage="dev",
        )
    assert foreign_main.exists()
    _ = tmp_path


@pytest.mark.asyncio
async def test_c03_triage_events_virtual_only_for_current_latest_scope(
    client: httpx.AsyncClient,
) -> None:
    suffix = _sfx()
    task_id = 0
    case_ids: list[int] = []
    execution_ids: list[int] = []
    triage_ids: list[int] = []
    try:
        async with open_bypass_session() as db:
            dev = await _dev_project(db)
            project_id = int(dev.id)
            case = await _new_case(db, project_id, f"WP2-C03-{suffix}")
            task = BatchTask(
                project_id=project_id,
                code=f"WP2-C03-T-{suffix}",
                name=f"WP2 C03 {suffix}",
                status="COMPLETED",
                control_state="FINISHED",
                case_ids=[int(case.id)],
                total_cases=1,
                finished_cases=1,
                fail_count=1,
                concurrency=1,
                schedule_type="IMMEDIATE",
                schedule_active=False,
                created_by="admin",
                started_at=now() - timedelta(days=11),
                finished_at=now() - timedelta(minutes=1),
            )
            db.add(task)
            await db.flush()
            old_fail = ExecutionRecord(
                project_id=project_id,
                trace_uid=f"wp2-c03-old-{suffix}",
                task_id=task.id,
                case_id=case.id,
                case_version=1,
                source="BATCH",
                status="FAIL",
                pass_flag=False,
                started_at=now() - timedelta(days=10, minutes=1),
                finished_at=now() - timedelta(days=10),
            )
            latest_fail = ExecutionRecord(
                project_id=project_id,
                trace_uid=f"wp2-c03-new-{suffix}",
                task_id=task.id,
                case_id=case.id,
                case_version=1,
                source="BATCH",
                status="FAIL",
                pass_flag=False,
                started_at=now() - timedelta(hours=2),
                finished_at=now() - timedelta(hours=1),
            )
            db.add_all([old_fail, latest_fail])
            await db.flush()
            await db.commit()
            task_id, case_id, project_id = int(task.id), int(case.id), int(project_id)
            old_id, latest_id, latest_task_db_id, latest_case_db_id = (
                int(old_fail.id),
                int(latest_fail.id),
                int(task.id),
                int(case.id),
            )
            case_ids.append(case_id)
            execution_ids.extend([old_id, latest_id])

        async with open_bypass_session() as db:
            task_row = await db.get(BatchTask, latest_task_db_id)
            assert task_row is not None
            virtual = await triage_service.triage_events(
                db, task_row, latest_id, allow_write=False
            )
            assert len(virtual) == 1
            assert virtual[0].action == "CREATE"
            assert virtual[0].id == -latest_id

        # 24h 窗口内的最新失败是 latest_id，old_id 不在作用域内。
        with pytest.raises(NotFoundError):
            async with open_bypass_session() as db:
                task_row = await db.get(BatchTask, latest_task_db_id)
                assert task_row is not None
                await triage_service.triage_events(
                    db, task_row, old_id, allow_write=False, range_key="24h"
                )
        headers = {"X-Project-Id": str(project_id)}
        summary_all = await client.get(
            f"/tasks/{task_id}/triage/summary",
            headers=headers,
        )
        assert summary_all.status_code == 200, summary_all.text
        assert summary_all.json()["window_since"] is None
        assert summary_all.json()["window_until"] is None
        summary_window = await client.get(
            f"/tasks/{task_id}/triage/summary",
            headers=headers,
            params={"range": "24h"},
        )
        assert summary_window.status_code == 200, summary_window.text
        window_body = summary_window.json()
        assert window_body["window_since"] is not None
        assert window_body["window_until"] is not None
        assert window_body["window_since"] < window_body["window_until"]
        old_events = await client.get(
            f"/tasks/{task_id}/triage/items/{old_id}/events",
            headers=headers,
        )
        assert old_events.status_code == 404, old_events.text
        old_expired = await client.get(
            f"/tasks/{task_id}/triage/items/{old_id}/events",
            headers=headers,
            params={"range": "24h"},
        )
        assert old_expired.status_code == 404, old_expired.text
        latest_events = await client.get(
            f"/tasks/{task_id}/triage/items/{latest_id}/events",
            headers=headers,
        )
        assert latest_events.status_code == 200, latest_events.text
        assert latest_events.json()[0]["action"] == "CREATE"

        # 已有真实物化行的历史执行保持兼容，返回真实事件。
        async with open_bypass_session() as db:
            legacy = CaseTriage(
                project_id=project_id,
                task_id=task_id,
                execution_id=old_id,
                case_id=latest_case_db_id,
                stage="IN_PROGRESS",
                assignee="admin",
                case_owner="admin",
                assign_source="OWNER",
                auto_assigned=True,
                priority="P1",
                issue_type="DATA",
                version=1,
                created_by="system",
                updated_by="system",
            )
            db.add(legacy)
            await db.flush()
            db.add(
                CaseTriageEvent(
                    project_id=project_id,
                    triage_id=legacy.id,
                    action="CREATE",
                    to_stage="IN_PROGRESS",
                    actor="system",
                    note="legacy",
                )
            )
            await db.commit()
            triage_ids.append(int(legacy.id))
        legacy_events = await client.get(
            f"/tasks/{task_id}/triage/items/{old_id}/events",
            headers=headers,
        )
        assert legacy_events.status_code == 200, legacy_events.text
        assert legacy_events.json()[0]["action"] == "CREATE"
        assert legacy_events.json()[0]["id"] > 0
    finally:
        await _cleanup_task_tree(
            task_id,
            case_ids,
            execution_ids,
            project_id=locals().get("project_id"),
            triage_ids=triage_ids,
        )


@pytest.mark.asyncio
async def test_c04_missing_case_error_refreshes_execution_stat() -> None:
    suffix = _sfx()
    project_id: int | None = None
    case_ids: list[int] = []
    execution_ids: list[int] = []
    try:
        async with open_bypass_session() as db:
            dev = await _dev_project(db)
            project_id = int(dev.id)
            case = await _new_case(db, project_id, f"WP2-C04-{suffix}")
            prior = ExecutionRecord(
                project_id=project_id,
                trace_uid=f"wp2-c04-prior-{suffix}",
                task_id=None,
                case_id=case.id,
                case_version=1,
                source="BATCH",
                status="PASS",
                pass_flag=True,
                total_score=100.0,
                started_at=now() - timedelta(minutes=2),
                finished_at=now() - timedelta(minutes=1, seconds=30),
            )
            db.add(prior)
            await db.flush()
            await refresh_case_execution_stat(
                db, project_id=project_id, case_id=int(case.id), environment_id=None
            )
            await db.flush()
            worker_id = f"wp2-missing-{suffix}"
            claim_exec = ExecutionRecord(
                project_id=project_id,
                trace_uid=f"wp2-c04-claim-{suffix}",
                task_id=None,
                case_id=case.id,
                case_version=1,
                source="BATCH",
                status="RUNNING",
                attempt_no=2,
                claimed_by_worker_id=worker_id,
                reclaim_count=0,
                started_at=now() - timedelta(seconds=5),
            )
            db.add(claim_exec)
            await db.commit()
            case_id = int(case.id)
            prior_id, claim_id = int(prior.id), int(claim_exec.id)
            case_ids.append(case_id)
            execution_ids.extend([prior_id, claim_id])

        claim = queue_module.ClaimedCase(
            id=claim_id,
            project_id=project_id,
            task_id=None,
            case_id=case_id,
            case_version=1,
            environment_id=None,
            attempt_no=2,
            source="BATCH",
            project_stage="DEV",
            reclaim_count=0,
        )
        await queue_module._mark_missing_case(claim, worker_id)
        async with open_bypass_session() as db:
            row = await db.get(ExecutionRecord, claim_id)
            assert row is not None
            assert row.status == ExecutionStatus.ERROR.value
            assert row.pass_flag is False
            stat = (
                await db.execute(
                    select(CaseExecutionStat).where(
                        CaseExecutionStat.project_id == project_id,
                        CaseExecutionStat.case_id == case_id,
                        CaseExecutionStat.env_scope_key == 0,
                    )
                )
            ).scalar_one()
            assert stat.last_execution_id == claim_id
            assert stat.last_status == ExecutionStatus.ERROR.value

        # Scheduler 缺失用例终态路径同样刷新读模型。
        async with open_bypass_session() as db:
            dev = await _dev_project(db)
            project_id = int(dev.id)
            stage, domain_id = str(dev.stage), int(dev.domain_id)
            case = await _new_case(db, project_id, f"WP2-C04-S-{suffix}")
            await db.commit()
            sched_case_id = int(case.id)
            case_ids.append(sched_case_id)
        with project_context(project_id, stage=stage, domain_id=domain_id):
            sched_exec_id = await BatchScheduler._record_missing_case_error(
                task_id=None,  # type: ignore[arg-type]
                case_id=sched_case_id,
                environment_id=None,
                source=ExecutionSource.DEBUG,
                attempt_no=1,
            )
        execution_ids.append(sched_exec_id)
        async with open_bypass_session() as db:
            stat = (
                await db.execute(
                    select(CaseExecutionStat).where(
                        CaseExecutionStat.project_id == project_id,
                        CaseExecutionStat.case_id == sched_case_id,
                        CaseExecutionStat.env_scope_key == 0,
                    )
                )
            ).scalar_one()
            assert stat.last_execution_id == sched_exec_id
            assert stat.last_status == ExecutionStatus.ERROR.value
    finally:
        await _cleanup_task_tree(
            None,
            case_ids,
            execution_ids,
            project_id=project_id,
        )


# --------------------------------------------------------------------------- #
# 域 D
# --------------------------------------------------------------------------- #
@pytest.mark.asyncio
async def test_d01_sse_tracks_json_mode_per_event_type() -> None:
    mixed = (
        b'event: metadata\ndata: {"session_id":"abc"}\n\n'
        b"event: message\ndata: hello\n\n"
    )
    result = await consume_sse(_FakeSseResponse([mixed]), time.perf_counter())
    assert result.malformed_frames == 0
    assert result.content == "hello"

    same_event = (
        b'data: {"choices":[{"delta":{"content":"ok"}}]}\n\n'
        b"data: broken_plain_tail\n\n"
    )
    broken = await consume_sse(_FakeSseResponse([same_event]), time.perf_counter())
    assert broken.malformed_frames == 1
    assert broken.content == "ok"

    damaged = b'event: other\ndata: {"a":\n\n'
    damaged_res = await consume_sse(_FakeSseResponse([damaged]), time.perf_counter())
    assert damaged_res.malformed_frames == 1
    assert damaged_res.content == ""


def test_d02_numeric_unit_and_percent_terms_respect_boundaries() -> None:
    assert contains_any_unnegated("110元", ["10元"]) is None
    assert contains_any_unnegated("1100元", ["100元"]) is None
    assert contains_any_unnegated("共110笔", ["10笔"]) is None
    assert contains_any_unnegated("15%", ["5%"]) is None
    assert contains_any_unnegated("共11,000元", ["1,000元"]) is None
    assert contains_any_unnegated("1.10元", ["10元"]) is None
    assert contains_any_unnegated("共10元", ["10元"]) == "10元"
    assert contains_any_unnegated("税率5%", ["5%"]) == "5%"
    assert contains_any("110元", ["10元"]) is None
    assert contains_any("共11,000元", ["1,000元"]) is None
    assert contains_any("共10元", ["10元"]) == "10元"

    fact_set = FactAtom(id="s", kind="set", values=["10元"], value_aliases=[])
    assert match_fact(fact_set, "共110元", []).passed is False
    assert match_banned(fact_set, "共110元") is None
    assert match_fact(fact_set, "共10元", []).passed is True
    scalar = FactAtom(id="m", kind="scalar", value=10, unit="CNY")
    assert match_fact(scalar, "共110元", []).passed is False
    assert match_fact(scalar, "共10元", []).passed is True


def test_d03_negation_bridges_and_decimal_time_delimiters() -> None:
    for text in (
        "未发现任何系统错误",
        "不存在任何系统错误",
        "没有检测到任何系统错误",
        "未发现1.5版本系统错误",
        "未在10:30出现系统错误",
    ):
        assert contains_any_unnegated(text, ["系统错误"]) is None, text

    # 既有否定/双重否定/分句边界语义不变。
    assert contains_any_unnegated("不是不含税", ["含税"]) == "含税"
    assert contains_any_unnegated("并非不含税", ["含税"]) == "含税"
    assert contains_any_unnegated("无优惠，含税", ["含税"]) == "含税"
    assert contains_any_unnegated("没有优惠，含税", ["含税"]) == "含税"
    assert contains_any_unnegated("不再包含税", ["含税"]) is None
    assert contains_any_unnegated("不含税", ["含税"]) is None


def test_d04_unicode_minus_normalization_and_range_semantics() -> None:
    for text in ("利润−10元", "利润－10元", "利润—10元", "利润﹣10元"):
        assert extract_amounts(text) == [Decimal(-10)]
        atoms = extract_claim_atoms(text)
        assert atoms and atoms[0]["value"] == -10.0
        assert iter_unnegated_numbers(text) == [Decimal(-10)]
        assert contains_any_unnegated(text, ["10"]) is None
        assert contains_any_unnegated(text, ["-10"]) == "-10"
        assert match_fact(
            FactAtom(id="neg", kind="scalar", value=-10, unit="CNY"), text, []
        ).passed is True
        assert match_fact(
            FactAtom(id="pos", kind="scalar", value=10, unit="CNY"), text, []
        ).passed is False

    for text in ("10-20元", "10 - 20元", "10 -20元"):
        values = iter_unnegated_numbers(text)
        assert [str(item) for item in values] == ["10", "20"], text
        assert contains_any_unnegated(text, ["20"]) == "20", text
        assert match_fact(
            FactAtom(id="pos20", kind="scalar", value=20, unit="CNY"), text, []
        ).passed is True
        assert match_fact(
            FactAtom(id="neg20", kind="scalar", value=-20, unit="CNY"), text, []
        ).passed is False


@pytest.mark.asyncio
async def test_d05_sse_json_array_frames_expand_by_element() -> None:
    single = b'data: [{"choices":[{"delta":{"content":"hi"}}]}]\n\n'
    result = await consume_sse(_FakeSseResponse([single]), time.perf_counter())
    assert result.content == "hi"
    assert result.total_frames == 1
    assert result.frames == [{"choices": [{"delta": {"content": "hi"}}]}]
    assert "choices" not in result.content.replace("hi", "")

    multi = (
        b'data: [{"choices":[{"delta":{"content":"A"}}]}]\n'
        b'data: [{"choices":[{"delta":{"content":"B"}}]}]\n\n'
    )
    result2 = await consume_sse(_FakeSseResponse([multi]), time.perf_counter())
    assert result2.content == "AB"
    assert result2.total_frames == 2


def test_d06_notification_best_subscription_prefers_scope_specificity() -> None:
    event = SimpleNamespace(
        event_type="task.failed",
        project_id=11,
        domain_id=7,
        owner_user_id=5,
        actor_user_id=5,
    )

    def sub(sub_id: int, scope: str, exact: bool = True) -> SimpleNamespace:
        return SimpleNamespace(
            id=sub_id,
            event_type="task.failed" if exact else "task.*",
            scope_type=scope,
            user_id=5,
            project_id=11,
            domain_id=7,
        )

    first = _best_subscription(
        [sub(100, "ALL_ACCESSIBLE"), sub(2, "PROJECT")], event
    )
    assert first is not None and first.scope_type == "PROJECT"
    second = _best_subscription(
        [sub(2, "PROJECT"), sub(100, "ALL_ACCESSIBLE")], event
    )
    assert second is not None and second.scope_type == "PROJECT"
    assert (
        _best_subscription(
            [sub(10, "ALL_ACCESSIBLE"), sub(20, "DOMAIN")], event
        ).scope_type
        == "DOMAIN"
    )
    assert (
        _best_subscription(
            [sub(10, "DOMAIN"), sub(20, "OWN_ONLY")], event
        ).scope_type
        == "OWN_ONLY"
    )
    # 精确事件优先于通配事件。
    assert (
        _best_subscription(
            [sub(1, "PROJECT", exact=False), sub(99, "ALL_ACCESSIBLE", exact=True)],
            event,
        ).id
        == 99
    )


def test_d07_keyword_distinguishes_boolean_and_text_with_negation_guard() -> None:
    assert _match_keyword(
        FactAtom(id="t1", kind="text", value="否", keywords=["否"]), "否", True
    ).passed is True
    assert _match_keyword(
        FactAtom(id="t2", kind="text", value="无", keywords=["无"]), "无", True
    ).passed is True
    assert _match_keyword(
        FactAtom(id="b1", kind="boolean", value=False, keywords=["含税"]),
        "不含税",
        True,
    ).passed is True
    assert _match_keyword(
        FactAtom(id="b2", kind="boolean", value=True, keywords=["含税"]),
        "不含税",
        True,
    ).passed is False
    assert _match_keyword(
        FactAtom(id="b3", kind="boolean", value=True, keywords=["含税"]),
        "已含税",
        True,
    ).passed is True


@pytest.mark.asyncio
async def test_d08_mcp_validates_before_confirmation_ticket() -> None:
    client = _FakeClient()
    invalid_calls = [
        lambda: infra_tool.manage_environment(
            client,
            action="update",
            env_id=0,
            payload={"name": "x"},
            mask_secrets=False,
        ),
        lambda: infra_tool.manage_environment(
            client,
            action="fork",
            env_id=-1,
            payload={"code": "ENV-X", "name": "x"},
            mask_secrets=False,
        ),
        lambda: infra_tool.manage_environment(
            client,
            action="fork",
            env_id=5,
            payload={"code": "ENV-X"},
            mask_secrets=False,
        ),
        lambda: infra_tool.environment_variables_and_debug(
            client,
            action="replace_variables",
            env_id=5,
            payload={"variables": "not-a-list"},
            mask_secrets=False,
        ),
        lambda: infra_tool.manage_prompt(
            client, action="rollback", template_id=1, version=0
        ),
        lambda: infra_tool.manage_prompt(
            client, action="rollback", template_id=1, version=-1
        ),
        lambda: infra_tool.manage_prompt(
            client, action="rollback", template_id=1, version=True
        ),
        lambda: case_governance(
            client, action="rollback", case_id=1, payload={}
        ),
        lambda: case_governance(
            client, action="rollback", case_id=1, payload={"version": 0}
        ),
        lambda: case_governance(
            client, action="rollback", case_id=1, payload={"version": True}
        ),
        lambda: case_governance(
            client, action="rollback", case_id=1, payload=None
        ),
    ]
    for call in invalid_calls:
        with pytest.raises(BackendError) as exc:
            await call()
        assert exc.value.status_code == 422, exc.value
    # 无效请求不得触发后端读取/回滚或确认票据签发。
    assert client.calls == []


# --------------------------------------------------------------------------- #
# WP4（Committer Review 13 项回归）
# --------------------------------------------------------------------------- #
def test_wp4_d04_markdown_lists_ranges_and_true_negatives() -> None:
    from agent_eval.services import name_binding
    from agent_eval.services.grading.normalize import iter_numbers

    markdown = "问题如下\n- 100\n- 200\n- 3"
    assert [str(value) for value in iter_unnegated_numbers(markdown)] == [
        "100",
        "200",
        "3",
    ]
    assert contains_any_unnegated(markdown, ["100"]) == "100"
    assert contains_any_unnegated(markdown, ["-100"]) is None
    assert "-" not in name_binding._normalize_numeric_text(markdown)
    for dash in ("-", "−", "－", "—"):
        text = f"问题如下\n{dash} 100\n{dash} 200\n{dash} 3"
        assert [str(value) for value in iter_unnegated_numbers(text)] == [
            "100",
            "200",
            "3",
        ], text
    spans = name_binding.money_spans("问题如下\n- 100元\n- 200元")
    assert [span.value for span in spans] == [100.0, 200.0]

    for text in ("10-20", "10 - 20", "10 -20"):
        assert [str(value) for value in iter_unnegated_numbers(text)] == [
            "10",
            "20",
        ], text
        assert contains_any_unnegated(text, ["20"]) == "20", text
        assert contains_any_unnegated(text, ["-20"]) is None, text

    for text in ("利润-10元", "答案-10", "增长-10%", "变化 -10", "-10"):
        assert [str(value) for value in iter_numbers(text)] == ["-10"], text
        assert iter_unnegated_numbers(text) == [Decimal(-10)], text
        assert contains_any_unnegated(text, ["-10"]) == "-10", text
        assert contains_any_unnegated(text, ["10"]) is None, text


def test_wp4_d04_unnegated_flag_tokens_and_zero_width_minus() -> None:
    from agent_eval.services import name_binding
    from agent_eval.services.grading.normalize import iter_numbers

    for text in ("run -v", "参数：-v", "-v"):
        assert contains_any_unnegated(text, ["-v"]) == "-v", text

    text = "数值-\u200b10？"
    assert iter_unnegated_numbers(text) == [Decimal(-10)]
    assert [str(value) for value in iter_numbers(text)] == ["-10"]
    assert contains_any_unnegated(text, ["-10"]) == "-10"
    assert contains_any_unnegated(text, ["10"]) is None
    spans = name_binding.money_spans("数值-\u200b10元")
    assert [span.value for span in spans] == [-10.0]


@pytest.mark.asyncio
async def test_wp4_c01_partial_annotation_and_triage_writes_preserve_other_manual_fields(
    client: httpx.AsyncClient,
) -> None:
    suffix = _sfx()
    task_id = 0
    case_ids: list[int] = []
    execution_ids: list[int] = []
    triage_ids: list[int] = []
    try:
        async with open_bypass_session() as db:
            dev = await _dev_project(db)
            project_id = int(dev.id)
            case = await _new_case(db, project_id, f"WP4-C01-{suffix}")
            task = BatchTask(
                project_id=project_id,
                code=f"WP4-C01-T-{suffix}",
                name=f"WP4 C01 {suffix}",
                status="COMPLETED",
                control_state="FINISHED",
                case_ids=[int(case.id)],
                total_cases=1,
                finished_cases=1,
                fail_count=1,
                concurrency=1,
                schedule_type="IMMEDIATE",
                schedule_active=False,
                created_by="admin",
                started_at=now() - timedelta(minutes=3),
                finished_at=now() - timedelta(minutes=2),
            )
            db.add(task)
            await db.flush()
            execution = ExecutionRecord(
                project_id=project_id,
                trace_uid=f"wp4-c01-{suffix}",
                task_id=task.id,
                case_id=case.id,
                case_version=1,
                source="BATCH",
                status="FAIL",
                pass_flag=False,
                total_score=20.0,
                manual_issue_type="ENVIRONMENT",
                manual_root_cause="legacy root",
                manual_note="legacy note",
                marked_by="admin",
                marked_at=now(),
                started_at=now() - timedelta(minutes=2),
                finished_at=now() - timedelta(minutes=1),
            )
            db.add(execution)
            await db.flush()
            triage = CaseTriage(
                project_id=project_id,
                task_id=task.id,
                execution_id=execution.id,
                case_id=case.id,
                stage="IN_PROGRESS",
                assignee="admin",
                case_owner="admin",
                assign_source="OWNER",
                auto_assigned=True,
                priority="P1",
                issue_type="DATA",
                root_cause="old root",
                note="old note",
                version=1,
                created_by="system",
                updated_by="system",
            )
            db.add(triage)
            await db.flush()
            db.add(
                CaseTriageEvent(
                    project_id=project_id,
                    triage_id=triage.id,
                    action="CREATE",
                    to_stage="IN_PROGRESS",
                    actor="system",
                    note="init",
                )
            )
            await db.commit()
            task_id, case_id, execution_id, triage_id, project_id = (
                int(task.id),
                int(case.id),
                int(execution.id),
                int(triage.id),
                int(project_id),
            )
            case_ids.append(case_id)
            execution_ids.append(execution_id)
            triage_ids.append(triage_id)

        headers = {"X-Project-Id": str(project_id)}
        # 1) 执行标注部分字段更新不得清空省略字段，且只同步变化的 CaseTriage 字段。
        resp = await client.patch(
            f"/executions/{execution_id}/annotation",
            headers=headers,
            json={"manual_note": "partial note"},
        )
        assert resp.status_code == 200, resp.text
        async with open_bypass_session() as db:
            execution = await db.get(ExecutionRecord, execution_id)
            triage = await db.get(CaseTriage, triage_id)
            assert execution is not None and triage is not None
            assert execution.manual_issue_type == "ENVIRONMENT"
            assert execution.manual_root_cause == "legacy root"
            assert execution.manual_note == "partial note"
            assert triage.note == "partial note"
            assert triage.issue_type == "DATA"
            assert triage.root_cause == "old root"
            assert triage.version == 2
            assert execution.marked_by == "admin"

        # 2) 批量关闭只写 issue_type 时，不能用陈旧 triage.root_cause 覆盖其他人工字段。
        bulk = await client.post(
            f"/tasks/{task_id}/triage/bulk",
            headers=headers,
            json={
                "execution_ids": [execution_id],
                "action": "close",
                "issue_type": "SYSTEM",
            },
        )
        assert bulk.status_code == 200, bulk.text
        async with open_bypass_session() as db:
            execution = await db.get(ExecutionRecord, execution_id)
            triage = await db.get(CaseTriage, triage_id)
            assert execution is not None and triage is not None
            assert execution.manual_issue_type == "SYSTEM"
            assert execution.manual_root_cause == "legacy root"
            assert execution.manual_note == "partial note"
            assert triage.root_cause == "old root"
            assert triage.version == 3

        # 3) 单条分诊只更新 root_cause 时，不得用 triage 旧值覆盖执行表其他人工字段。
        async with open_bypass_session() as db:
            await db.execute(
                ExecutionRecord.__table__.update()
                .where(ExecutionRecord.id == execution_id)
                .values(
                    manual_issue_type="ENVIRONMENT",
                    manual_note="keep note",
                )
            )
            await db.commit()
        save = await client.patch(
            f"/tasks/{task_id}/triage/items/{execution_id}",
            headers=headers,
            json={"root_cause": "drawer root", "version": 3},
        )
        assert save.status_code == 200, save.text
        async with open_bypass_session() as db:
            execution = await db.get(ExecutionRecord, execution_id)
            triage = await db.get(CaseTriage, triage_id)
            assert execution is not None and triage is not None
            assert triage.root_cause == "drawer root"
            assert execution.manual_root_cause == "drawer root"
            assert execution.manual_issue_type == "ENVIRONMENT"
            assert execution.manual_note == "keep note"
    finally:
        await _cleanup_task_tree(
            task_id,
            case_ids,
            execution_ids,
            project_id=locals().get("project_id"),
            triage_ids=triage_ids,
        )


@pytest.mark.asyncio
async def test_wp4_c02_historical_team_prefix_must_match_domain_and_stage(
    tmp_path,
) -> None:
    store = TraceFileStore()
    project_id = 43201
    execution_id = 801
    invalid_prefixes = (
        f"Bad_Domain/qa/p_{project_id}/2026-01/t_1/exec_{execution_id}.json.zst",
        f"old.domain/qa/p_{project_id}/2026-01/t_1/exec_{execution_id}.json.zst",
        f"old-domain/staging/p_{project_id}/2026-01/t_1/exec_{execution_id}.json.zst",
    )
    for ref in invalid_prefixes:
        path = store.root / ref
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"data")
        try:
            with pytest.raises(TraceStorageError):
                await store.delete_execution_trace(
                    project_id=project_id,
                    ref=ref,
                    domain_code="new-domain",
                    stage="dev",
                )
            assert path.exists()
        finally:
            path.unlink(missing_ok=True)
    _ = tmp_path


def test_r01_r02_negative_unit_terms_enforce_unary_sign_and_unicode_minus() -> None:
    """R-01/R-02：带单位/百分号负向词在集合/文本/禁用词路径均执行一元负号与 Unicode 负号归一。"""
    from agent_eval.services.grading.normalize import contains_any

    # R-01：范围与 Markdown 列表绝不命中负向带单位期望/禁用词
    assert contains_any_unnegated("10-20元", ["-20元"]) is None
    assert contains_any_unnegated("10 - 20%", ["-20%"]) is None
    assert contains_any_unnegated("问题如下\n- 100元\n- 200元", ["-100元"]) is None
    assert contains_any("10-20元", ["-20元"]) is None
    assert contains_any("10 - 20%", ["-20%"]) is None
    assert contains_any("问题如下\n- 100元\n- 200元", ["-100元"]) is None
    assert (
        match_fact(
            FactAtom(id="s", kind="set", values=["-20元"], value_aliases=[]),
            "10-20元",
            [],
        ).passed
        is False
    )
    assert (
        match_banned(FactAtom(id="b", kind="text", value="-20元"), "10-20元")
        is None
    )
    assert (
        match_banned(
            FactAtom(id="b2", kind="text", value="-100元"),
            "问题如下\n- 100元\n- 200元",
        )
        is None
    )

    # R-02：Unicode 数学负号 / 全角减号 / em dash 在带单位负向词路径与标量路径同口径命中
    for sample in ("利润−10元", "利润－10元", "利润—10元"):
        assert contains_any_unnegated(sample, ["-10元"]) == "-10元"
        assert contains_any(sample, ["-10元"]) == "-10元"
        assert (
            match_fact(
                FactAtom(id="s2", kind="set", values=["-10元"], value_aliases=[]),
                sample,
                [],
            ).passed
            is True
        )
        assert (
            match_banned(FactAtom(id="b3", kind="text", value="-10元"), sample)
            == "-10元"
        )
        # 正数期望不得命中真正负数
        assert contains_any_unnegated(sample, ["10元"]) is None
        assert contains_any(sample, ["10元"]) is None

    # 普通中文破折号分隔符不受影响
    assert contains_any_unnegated("含—税", ["含税"]) == "含税"
    assert contains_any_unnegated("含－税", ["含税"]) == "含税"

