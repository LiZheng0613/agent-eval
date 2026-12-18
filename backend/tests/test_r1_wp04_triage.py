"""R1-WP04 回归：Triage 只读派生视图（R1-A31）与过滤对齐（R1-A33）。"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from datetime import datetime, timedelta
from typing import Any

import httpx
import pytest
from sqlalchemy import delete, func, select, text, update

from agent_eval.core.security import hash_password
from agent_eval.db.session import SessionLocal, open_bypass_session
from agent_eval.main import app
from agent_eval.models.case_triage import CaseTriage, CaseTriageEvent
from agent_eval.models.environment import Environment
from agent_eval.models.execution import ExecutionRecord
from agent_eval.models.task import BatchTask
from agent_eval.models.test_case import TestCase, TestCaseRevision
from agent_eval.models.user import SysRole, SysUser, sys_user_role
from agent_eval.models.workspace import Project, ProjectMember

pytestmark = pytest.mark.asyncio

PASSWORD = "Str0ng-Passw0rd!"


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


async def _project_id(code: str = "ask-bill-dev") -> int:
    async with open_bypass_session() as db:
        pid = await db.scalar(select(Project.id).where(Project.code == code))
    assert pid is not None
    return int(pid)


async def _make_viewer(project_id: int, username: str) -> int:
    async with open_bypass_session() as db:
        platform_role = (
            await db.execute(select(SysRole).where(SysRole.code == "PLATFORM_MEMBER"))
        ).scalar_one()
        viewer_role = (
            await db.execute(select(SysRole).where(SysRole.code == "PROJECT_VIEWER"))
        ).scalar_one()
        user = SysUser(
            username=username,
            username_lower=username.lower(),
            display_name=username,
            password_hash=hash_password(PASSWORD),
            status="ACTIVE",
            must_change_password=False,
            token_version=1,
        )
        db.add(user)
        await db.flush()
        await db.execute(
            sys_user_role.insert().values(user_id=user.id, role_id=platform_role.id)
        )
        db.add(
            ProjectMember(
                project_id=project_id,
                user_id=user.id,
                role_id=viewer_role.id,
            )
        )
        await db.commit()
        return int(user.id)


async def _login_headers(
    client: httpx.AsyncClient, username: str, project_id: int
) -> dict[str, str]:
    response = await client.post(
        "/auth/login", json={"username": username, "password": PASSWORD}
    )
    assert response.status_code == 200, response.text
    return {
        "Authorization": f"Bearer {response.json()['access_token']}",
        "X-Project-Id": str(project_id),
    }


async def _cleanup_task(task_id: int, case_ids: list[int], user_id: int) -> None:
    async with open_bypass_session() as db:
        if task_id:
            await db.execute(
                delete(CaseTriageEvent).where(
                    CaseTriageEvent.triage_id.in_(
                        select(CaseTriage.id).where(CaseTriage.task_id == task_id)
                    )
                )
            )
            await db.execute(delete(BatchTask).where(BatchTask.id == task_id))
        if case_ids:
            await db.execute(delete(TestCase).where(TestCase.id.in_(case_ids)))
        if user_id:
            await db.execute(
                delete(ProjectMember).where(ProjectMember.user_id == user_id)
            )
            await db.execute(
                delete(sys_user_role).where(sys_user_role.c.user_id == user_id)
            )
            await db.execute(delete(SysUser).where(SysUser.id == user_id))
        await db.commit()


async def _create_task_with_failures(
    project_id: int,
    marker: str,
    specs: list[dict[str, Any]],
) -> tuple[int, list[int], list[int]]:
    now = datetime.now()
    case_ids: list[int] = []
    execution_ids: list[int] = []
    async with open_bypass_session() as db:
        task = BatchTask(
            project_id=project_id,
            code=f"R1A33-TASK-{marker}",
            name=f"R1A33 pytest task {marker}",
            status="COMPLETED",
            control_state="FINISHED",
            case_ids=[],
            total_cases=len(specs),
            finished_cases=len(specs),
            fail_count=len(specs),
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
        for index, spec in enumerate(specs):
            case = TestCase(
                project_id=project_id,
                code=f"R1A33-{marker}-{index}",
                name=f"R1A33 用例 {index} {marker}",
                case_type="SINGLE",
                status="ACTIVE",
                priority="P1",
                tags=list(spec.get("tags") or []),
                owner=spec.get("owner"),
                current_version=1,
                dedupe_hash=f"r1a33-{marker}-{index}",
                expected_answer="ok",
            )
            db.add(case)
            await db.flush()
            case_ids.append(int(case.id))
            execution = ExecutionRecord(
                project_id=project_id,
                trace_uid=f"trace-r1a33-{marker}-{index}",
                task_id=task_id,
                case_id=int(case.id),
                case_version=1,
                source="BATCH",
                status=spec.get("status", "FAIL"),
                pass_flag=False,
                total_score=spec.get("total_score", 42.0),
                turns_used=2,
                max_turns=5,
                latency_ms=1200.0,
                error_kind=spec.get("error_kind"),
                error_message=spec.get("error_message"),
                manual_issue_type=spec.get("manual_issue_type"),
                started_at=now - timedelta(minutes=3),
                finished_at=now - timedelta(minutes=2),
            )
            db.add(execution)
            await db.flush()
            execution_ids.append(int(execution.id))
        task.case_ids = case_ids
        await db.commit()
    return task_id, case_ids, execution_ids


async def test_a31_readonly_user_gets_full_derived_triage_view_without_writes(
    client: httpx.AsyncClient,
) -> None:
    marker = uuid.uuid4().hex[:8]
    project_id = await _project_id()
    viewer_username = f"r1a31_viewer_{marker}"
    viewer_id = await _make_viewer(project_id, viewer_username)
    task_id = 0
    case_ids: list[int] = []
    execution_ids: list[int] = []
    try:
        task_id, case_ids, execution_ids = await _create_task_with_failures(
            project_id,
            marker,
            [
                {"owner": "admin", "tags": ["billing"], "status": "FAIL", "total_score": 42.0},
                {
                    "owner": "ghost-owner-not-member",
                    "tags": ["ops"],
                    "status": "ERROR",
                    "total_score": 90.0,
                    "error_kind": "BUSINESS",
                },
            ],
        )
        viewer_headers = await _login_headers(client, viewer_username, project_id)

        async with open_bypass_session() as db:
            assert (
                await db.scalar(
                    select(func.count(CaseTriage.id)).where(CaseTriage.task_id == task_id)
                )
            ) == 0

        summary = await client.get(
            f"/tasks/{task_id}/triage/summary", headers=viewer_headers
        )
        assert summary.status_code == 200, summary.text
        viewer_summary = summary.json()
        assert viewer_summary["total"] == 2, viewer_summary
        assert viewer_summary["counts"]["in_progress"] == 1
        assert viewer_summary["counts"]["unassigned"] == 1
        assert viewer_summary["auto_assigned"] == 1

        items = await client.get(
            f"/tasks/{task_id}/triage/items",
            headers=viewer_headers,
            params={"scope": "actionable", "page_size": 50},
        )
        assert items.status_code == 200, items.text
        payload = items.json()
        assert payload["total"] == 2, payload
        by_code = {item["execution"]["case_code"]: item for item in payload["items"]}
        case1 = by_code[f"R1A33-{marker}-0"]
        case2 = by_code[f"R1A33-{marker}-1"]
        assert case1["triage"]["stage"] == "IN_PROGRESS"
        assert case1["triage"]["assignee"] == "admin"
        assert case1["triage"]["auto_assigned"] is True
        assert case1["triage"]["priority"] == "P1"
        assert case2["triage"]["stage"] == "UNASSIGNED"
        assert case2["triage"]["assignee"] is None
        assert case2["triage"]["auto_assigned"] is False
        assert case2["triage"]["priority"] == "P0"
        viewer_updated_at = {
            code: item["triage"]["updated_at"] for code, item in by_code.items()
        }
        viewer_item_snapshot = {
            code: {
                "stage": item["triage"]["stage"],
                "assignee": item["triage"]["assignee"],
                "auto_assigned": item["triage"]["auto_assigned"],
                "priority": item["triage"]["priority"],
                "issue_type": item["triage"]["issue_type"],
                "assign_source": item["triage"]["assign_source"],
            }
            for code, item in by_code.items()
        }
        # R2-A39：只读虚拟视图的 updated_at 必须稳定，不得随每次 GET 漂移。
        repeat_items = await client.get(
            f"/tasks/{task_id}/triage/items",
            headers=viewer_headers,
            params={"scope": "actionable", "page_size": 50},
        )
        assert repeat_items.status_code == 200, repeat_items.text
        repeat_by_code = {
            item["execution"]["case_code"]: item
            for item in repeat_items.json()["items"]
        }
        assert {
            code: item["triage"]["updated_at"] for code, item in repeat_by_code.items()
        } == viewer_updated_at

        clusters = await client.get(
            f"/tasks/{task_id}/triage/clusters", headers=viewer_headers
        )
        assert clusters.status_code == 200, clusters.text
        cluster_rows = clusters.json()
        assert sum(row["total"] for row in cluster_rows) == 2
        assert {row["tag"] for row in cluster_rows} == {"billing", "ops"}

        assignees = await client.get(
            f"/tasks/{task_id}/triage/assignees", headers=viewer_headers
        )
        assert assignees.status_code == 200, assignees.text
        admin_bucket = next(
            row for row in assignees.json() if row["username"] == "admin"
        )
        assert admin_bucket["total"] == 1
        assert admin_bucket["open"] == 1

        events = await client.get(
            f"/tasks/{task_id}/triage/items/{execution_ids[0]}/events",
            headers=viewer_headers,
        )
        assert events.status_code == 200, events.text
        event_rows = events.json()
        assert len(event_rows) == 1
        assert event_rows[0]["action"] == "CREATE"
        assert event_rows[0]["from_stage"] is None
        assert event_rows[0]["to_stage"] == "IN_PROGRESS"
        assert event_rows[0]["actor"] == "system"
        assert event_rows[0]["note"]

        # 只读 GET 全程不得写入 case_triage / case_triage_event。
        async with open_bypass_session() as db:
            assert (
                await db.scalar(
                    select(func.count(CaseTriage.id)).where(CaseTriage.task_id == task_id)
                )
            ) == 0
            assert (
                await db.scalar(
                    select(func.count(CaseTriageEvent.id)).where(
                        CaseTriageEvent.project_id == project_id,
                        CaseTriageEvent.action == "CREATE",
                        CaseTriageEvent.triage_id.in_(
                            select(CaseTriage.id).where(CaseTriage.task_id == task_id)
                        ),
                    )
                )
            ) == 0

        # 管理员首次 GET 物化后，只读视图与管理员物化视图一致。
        admin_summary = await client.get(
            f"/tasks/{task_id}/triage/summary",
            headers={"X-Project-Id": str(project_id)},
        )
        assert admin_summary.status_code == 200, admin_summary.text
        assert admin_summary.json() == viewer_summary

        admin_items = await client.get(
            f"/tasks/{task_id}/triage/items",
            headers={"X-Project-Id": str(project_id)},
            params={"scope": "actionable", "page_size": 50},
        )
        assert admin_items.status_code == 200, admin_items.text
        admin_by_code = {
            item["execution"]["case_code"]: item for item in admin_items.json()["items"]
        }
        for code, snapshot in viewer_item_snapshot.items():
            triage = admin_by_code[code]["triage"]
            assert {
                key: triage[key] for key in snapshot
            } == snapshot
        # R2-A39：viewer 虚拟事件与 admin 物化事件字段/时间一致，仅 id 分别为约定负值与自增正值。
        admin_events = await client.get(
            f"/tasks/{task_id}/triage/items/{execution_ids[0]}/events",
            headers={"X-Project-Id": str(project_id)},
        )
        assert admin_events.status_code == 200, admin_events.text
        admin_event_rows = admin_events.json()
        assert len(admin_event_rows) == 1
        for field in ("from_stage", "to_stage", "action", "actor", "note", "created_at"):
            assert admin_event_rows[0][field] == event_rows[0][field], field
        assert event_rows[0]["id"] < 0
        assert admin_event_rows[0]["id"] > 0
        assert (
            admin_event_rows[0]["created_at"]
            == admin_by_code[f"R1A33-{marker}-0"]["execution"]["finished_at"]
        )

        async with open_bypass_session() as db:
            assert (
                await db.scalar(
                    select(func.count(CaseTriage.id)).where(CaseTriage.task_id == task_id)
                )
            ) == 2

        viewer_after = await client.get(
            f"/tasks/{task_id}/triage/summary", headers=viewer_headers
        )
        assert viewer_after.status_code == 200
        assert viewer_after.json() == admin_summary.json()
    finally:
        await _cleanup_task(task_id, case_ids, viewer_id)


async def test_a33_triage_filters_match_batch_failure_clusters(
    client: httpx.AsyncClient,
) -> None:
    marker = uuid.uuid4().hex[:8]
    project_id = await _project_id()
    task_id = 0
    case_ids: list[int] = []
    try:
        task_id, case_ids, _execution_ids = await _create_task_with_failures(
            project_id,
            marker,
            [
                {
                    "tags": ["billing"],
                    "status": "FAIL",
                    "error_kind": None,
                    "error_message": "timeout quota exceeded",
                },
                {
                    "tags": ["billing"],
                    "status": "ERROR",
                    "error_kind": "BUSINESS",
                    "error_message": "biz failed downstream",
                },
                {
                    "tags": ["billing"],
                    "status": "ERROR",
                    "error_kind": "BUSINESS",
                    "error_message": "biz failed downstream",
                    "manual_issue_type": "UNKNOWN",
                },
            ],
        )
        headers = {"X-Project-Id": str(project_id)}
        summary = await client.get(f"/tasks/{task_id}/triage/summary", headers=headers)
        assert summary.status_code == 200, summary.text
        assert summary.json()["total"] == 3

        async def items(params: dict[str, Any]) -> dict[str, Any]:
            response = await client.get(
                f"/tasks/{task_id}/triage/items",
                headers=headers,
                params={"scope": "actionable", "page_size": 50, **params},
            )
            assert response.status_code == 200, response.text
            return response.json()

        unknown_items = await items({"issue_type": "UNKNOWN"})
        assert unknown_items["total"] == 3, unknown_items
        assert (
            await items({"issue_type": "UNKNOWN", "tag": "billing"})
        )["total"] == 3
        assert (await items({"error_code": "BUSINESS"}))["total"] == 2
        assert (await items({"error_kind": "BUSINESS"}))["total"] == 2
        assert (await items({"error_code": "FAIL"}))["total"] == 1
        assert (await items({"keyword": "BUSINESS"}))["total"] == 2
        assert (await items({"keyword": "timeout"}))["total"] == 1
        assert (await items({"issue_type_unset": "true"}))["total"] == 3

        clusters_response = await client.get(
            f"/tasks/{task_id}/triage/clusters", headers=headers
        )
        assert clusters_response.status_code == 200, clusters_response.text
        cluster_rows = clusters_response.json()
        assert len(cluster_rows) == 1
        cluster = cluster_rows[0]
        assert cluster["issue_type"] == "UNKNOWN"
        assert cluster["tag"] == "billing"
        assert cluster["total"] == 3
        assert (
            await items({"issue_type": cluster["issue_type"], "tag": cluster["tag"]})
        )["total"] == cluster["total"]

        # 与 BatchFailure 聚类逐簇对齐（keyword 限定为当前任务唯一编码）。
        analytics = await client.get(
            "/stats/batch-failures",
            headers=headers,
            params={"range": "24h", "keyword": f"R1A33-TASK-{marker}"},
        )
        assert analytics.status_code == 200, analytics.text
        failure_clusters = analytics.json()["clusters"]
        assert failure_clusters
        for failure_cluster in failure_clusters:
            query: dict[str, Any] = {"issue_type": failure_cluster["issue_type"]}
            if failure_cluster.get("tag"):
                query["tag"] = failure_cluster["tag"]
            if failure_cluster.get("error_code"):
                query["error_code"] = failure_cluster["error_code"]
            matched = await items(query)
            assert matched["total"] == failure_cluster["failures"], (
                query,
                failure_cluster,
                matched["total"],
            )
    finally:
        await _cleanup_task(task_id, case_ids, 0)


# --------------------------------------------------------------------------- #
# R2-WP04：Triage / 统计口径 / BatchFailure 环境 / 修订分页回归
# --------------------------------------------------------------------------- #
async def test_r2_a31_issue_type_unset_uses_effective_issue_type(
    client: httpx.AsyncClient,
) -> None:
    marker = uuid.uuid4().hex[:8]
    project_id = await _project_id()
    task_id = 0
    case_ids: list[int] = []
    try:
        task_id, case_ids, execution_ids = await _create_task_with_failures(
            project_id, marker, [{}, {}, {}]
        )
        headers = {"X-Project-Id": str(project_id)}
        # 先由管理员物化 case_triage（issue_type 均为 NULL），再模拟人工标注覆盖。
        materialized = await client.get(
            f"/tasks/{task_id}/triage/items",
            headers=headers,
            params={"scope": "actionable", "page_size": 50},
        )
        assert materialized.status_code == 200, materialized.text
        async with open_bypass_session() as db:
            await db.execute(
                update(ExecutionRecord)
                .where(ExecutionRecord.id == execution_ids[0])
                .values(manual_issue_type="ENVIRONMENT")
            )
            await db.execute(
                update(ExecutionRecord)
                .where(ExecutionRecord.id == execution_ids[1])
                .values(manual_issue_type="UNKNOWN")
            )
            await db.commit()

        async def total(params: dict[str, Any]) -> tuple[int, list[int]]:
            response = await client.get(
                f"/tasks/{task_id}/triage/items",
                headers=headers,
                params={"scope": "actionable", "page_size": 50, **params},
            )
            assert response.status_code == 200, response.text
            body = response.json()
            return body["total"], [item["execution"]["id"] for item in body["items"]]

        env_total, env_ids = await total({"issue_type": "ENVIRONMENT"})
        unset_total, unset_ids = await total({"issue_type_unset": "true"})
        unknown_total, unknown_ids = await total({"issue_type": "UNKNOWN"})
        assert env_total == 1 and env_ids == [execution_ids[0]]
        assert unset_total == 2
        assert execution_ids[0] not in unset_ids
        assert set(unset_ids) == {execution_ids[1], execution_ids[2]}
        assert unknown_total == 2 and set(unknown_ids) == set(unset_ids)
        assert env_total + unknown_total == 3
    finally:
        await _cleanup_task(task_id, case_ids, 0)


async def test_r2_a49_triage_time_window_matches_finished_at(
    client: httpx.AsyncClient,
) -> None:
    marker = uuid.uuid4().hex[:8]
    project_id = await _project_id()
    now = datetime.now()
    task_id = 0
    case_ids: list[int] = []
    try:
        task_id, case_ids, execution_ids = await _create_task_with_failures(
            project_id, marker, [{}, {}, {}]
        )
        async with open_bypass_session() as db:
            await db.execute(
                update(ExecutionRecord)
                .where(ExecutionRecord.id == execution_ids[1])
                .values(finished_at=now - timedelta(days=3))
            )
            await db.execute(
                update(ExecutionRecord)
                .where(ExecutionRecord.id == execution_ids[2])
                .values(finished_at=now - timedelta(days=10))
            )
            await db.commit()
        headers = {"X-Project-Id": str(project_id)}
        for range_key, expected in (("24h", 1), ("7d", 2), ("30d", 3)):
            summary = await client.get(
                f"/tasks/{task_id}/triage/summary",
                headers=headers,
                params={"range": range_key},
            )
            assert summary.status_code == 200, summary.text
            assert summary.json()["total"] == expected, range_key
            items = await client.get(
                f"/tasks/{task_id}/triage/items",
                headers=headers,
                params={"range": range_key, "scope": "actionable", "page_size": 50},
            )
            assert items.status_code == 200, items.text
            assert items.json()["total"] == expected, range_key
            clusters = await client.get(
                f"/tasks/{task_id}/triage/clusters",
                headers=headers,
                params={"range": range_key},
            )
            assert clusters.status_code == 200, clusters.text
            assert sum(row["total"] for row in clusters.json()) == expected, range_key

        since = (now - timedelta(days=2)).isoformat()
        until = now.isoformat()
        windowed = await client.get(
            f"/tasks/{task_id}/triage/items",
            headers=headers,
            params={
                "since": since,
                "until": until,
                "scope": "actionable",
                "page_size": 50,
            },
        )
        assert windowed.status_code == 200, windowed.text
        assert windowed.json()["total"] == 1
        invalid = await client.get(
            f"/tasks/{task_id}/triage/items",
            headers=headers,
            params={"range": "bogus"},
        )
        assert invalid.status_code == 422
    finally:
        await _cleanup_task(task_id, case_ids, 0)


async def test_r2_a32_execution_summary_excludes_aborted_from_measured(
    client: httpx.AsyncClient,
) -> None:
    from agent_eval.core.cache import read_cache

    marker = uuid.uuid4().hex[:8]
    project_id = await _project_id()
    task_id = 0
    case_ids: list[int] = []
    extra_ids: list[int] = []
    try:
        task_id, case_ids, execution_ids = await _create_task_with_failures(
            project_id, marker, [{ }]
        )
        case_id = case_ids[0]
        await read_cache.bump_epoch("stats_p", project_id)
        baseline_summary = (
            await client.get("/executions/summary", params={"hours": 24})
        ).json()
        baseline_rate = (
            await client.get("/executions/pass-rate", params={"hours": 24})
        ).json()
        baseline_env = (
            await client.get("/executions/environment-summary", params={"days": 7})
        ).json()

        now_dt = datetime.now()
        async with open_bypass_session() as db:
            for idx, started in enumerate(
                (now_dt - timedelta(hours=1), now_dt - timedelta(hours=30))
            ):
                legacy = ExecutionRecord(
                    project_id=project_id,
                    trace_uid=f"trace-r2a32-{marker}-{idx}",
                    task_id=task_id,
                    case_id=case_id,
                    case_version=1,
                    source="BATCH",
                    status="ABORTED",
                    pass_flag=False,
                    total_score=0.0,
                    turns_used=1,
                    latency_ms=12.0,
                    started_at=started,
                    finished_at=started,
                )
                db.add(legacy)
                await db.flush()
                extra_ids.append(int(legacy.id))
            await db.commit()
        await read_cache.bump_epoch("stats_p", project_id)

        after_summary = (
            await client.get("/executions/summary", params={"hours": 24})
        ).json()
        after_rate = (
            await client.get("/executions/pass-rate", params={"hours": 24})
        ).json()
        after_env = (
            await client.get("/executions/environment-summary", params={"days": 7})
        ).json()

        before_window = baseline_summary["window"]
        after_window = after_summary["window"]
        assert after_window["total"] == before_window["total"] + 1
        assert after_window["measured"] == before_window["measured"]
        assert after_window["passed"] == before_window["passed"]
        assert after_window["failed"] == before_window["failed"]
        assert after_window["pass_rate"] == before_window["pass_rate"]
        assert after_window["previous_measured"] == before_window["previous_measured"]
        assert after_rate["measured"] == baseline_rate["measured"]
        assert after_rate["pass_rate"] == baseline_rate["pass_rate"]
        assert after_rate["total"] == baseline_rate["total"] + 1
        # daily/by_source 的 measured 与 failure_reasons/top_failed_cases 同步排除 ABORTED
        assert sum(item["measured"] for item in after_summary["daily"]) == sum(
            item["measured"] for item in baseline_summary["daily"]
        )
        assert sum(item["measured"] for item in after_summary["by_source"]) == sum(
            item["measured"] for item in baseline_summary["by_source"]
        )
        assert sum(item["total"] for item in after_summary["by_source"]) == sum(
            item["total"] for item in baseline_summary["by_source"]
        ) + 1
        assert sum(item["count"] for item in after_summary["failure_reasons"]) == (
            after_window["failed"]
        )
        assert sum(item["failures"] for item in after_summary["top_failed_cases"]) == sum(
            item["failures"] for item in baseline_summary["top_failed_cases"]
        )

        before_env = next(
            item for item in baseline_env["environments"] if item["code"] == "UNBOUND"
        )
        after_env_metric = next(
            item for item in after_env["environments"] if item["code"] == "UNBOUND"
        )
        assert after_env_metric["total"] == before_env["total"] + 2
        assert after_env_metric["measured"] == before_env["measured"]
        assert after_env_metric["failed"] == before_env["failed"]
        assert after_env_metric["pass_rate"] == before_env["pass_rate"]
        assert sum(
            item["count"] for item in after_env_metric["failure_reasons"]
        ) == after_env_metric["failed"]
    finally:
        async with open_bypass_session() as db:
            if extra_ids:
                await db.execute(
                    delete(ExecutionRecord).where(ExecutionRecord.id.in_(extra_ids))
                )
            await db.commit()
        await _cleanup_task(task_id, case_ids, 0)
        await read_cache.bump_epoch("stats_p", project_id)


async def test_r2_a33_d14_batch_failure_uses_execution_environment_and_unbound(
    client: httpx.AsyncClient,
) -> None:
    from agent_eval.core.cache import read_cache

    marker = uuid.uuid4().hex[:8]
    project_id = await _project_id()
    now_dt = datetime.now()
    env_id = task_id = case_id = 0
    execution_ids: list[int] = []
    try:
        async with open_bypass_session() as db:
            env = Environment(
                project_id=project_id,
                code=f"R2A33-ENV-{marker}",
                name=f"R2A33 环境 {marker}",
                base_url="http://127.0.0.1:9",
            )
            db.add(env)
            await db.flush()
            env_id = int(env.id)
            case = TestCase(
                project_id=project_id,
                code=f"R2A33-CASE-{marker}",
                name=f"R2A33 用例 {marker}",
                case_type="SINGLE",
                status="ACTIVE",
                priority="P1",
                tags=[],
                current_version=1,
                dedupe_hash=f"r2a33-{marker}",
                expected_answer="ok",
            )
            db.add(case)
            await db.flush()
            case_id = int(case.id)
            task = BatchTask(
                project_id=project_id,
                code=f"R2A33-TASK-{marker}",
                name=f"R2A33 任务 {marker}",
                environment_id=None,
                status="COMPLETED",
                control_state="FINISHED",
                case_ids=[case_id],
                total_cases=1,
                finished_cases=4,
                fail_count=3,
                concurrency=1,
                qps_limit=5.0,
                schedule_type="IMMEDIATE",
                created_by="admin",
                started_at=now_dt - timedelta(hours=2),
                finished_at=now_dt - timedelta(hours=1),
            )
            db.add(task)
            await db.flush()
            task_id = int(task.id)
            specs = [
                (env_id, "FAIL", False),
                (env_id, "FAIL", False),
                (env_id, "PASS", True),
                (None, "FAIL", False),
            ]
            for index, (exec_env, status, pass_flag) in enumerate(specs):
                execution = ExecutionRecord(
                    project_id=project_id,
                    trace_uid=f"trace-r2a33-{marker}-{index}",
                    task_id=task_id,
                    case_id=case_id,
                    case_version=1,
                    environment_id=exec_env,
                    source="BATCH",
                    status=status,
                    pass_flag=pass_flag,
                    total_score=50.0 if not pass_flag else 100.0,
                    turns_used=1,
                    error_kind="BUSINESS" if not pass_flag else None,
                    error_message="failed" if not pass_flag else None,
                    started_at=now_dt - timedelta(minutes=40),
                    finished_at=now_dt - timedelta(minutes=30),
                )
                db.add(execution)
                await db.flush()
                execution_ids.append(int(execution.id))
            await db.commit()
        await read_cache.bump_epoch("stats_p", project_id)
        headers = {"X-Project-Id": str(project_id)}
        keyword = f"R2A33-TASK-{marker}"

        all_response = await client.get(
            "/stats/batch-failures",
            headers=headers,
            params={"range": "30d", "keyword": keyword},
        )
        assert all_response.status_code == 200, all_response.text
        all_data = all_response.json()
        assert all_data["summary"]["failures"] == 3
        assert all_data["summary"]["failure_rate"] == 75.0
        option_ids = {item["id"] for item in all_data["environments"]}
        assert env_id in option_ids
        assert 0 in option_ids
        unbound_option = next(
            item for item in all_data["environments"] if item["id"] == 0
        )
        assert unbound_option["name"] == "未绑定环境"

        bound = (
            await client.get(
                "/stats/batch-failures",
                headers=headers,
                params={"range": "30d", "keyword": keyword, "environment_id": env_id},
            )
        ).json()
        assert bound["summary"]["failures"] == 2
        assert bound["summary"]["failure_rate"] == 66.67
        assert any(
            row["environment_id"] == env_id and row["failures"] == 2
            for row in bound["tasks"]
        )

        unbound = (
            await client.get(
                "/stats/batch-failures",
                headers=headers,
                params={"range": "30d", "keyword": keyword, "environment_id": 0},
            )
        ).json()
        assert unbound["summary"]["failures"] == 1
        assert unbound["summary"]["failure_rate"] == 100.0
        assert any(
            row["environment_id"] is None and row["failures"] == 1
            for row in unbound["tasks"]
        )
    finally:
        async with open_bypass_session() as db:
            if execution_ids:
                await db.execute(
                    delete(ExecutionRecord).where(ExecutionRecord.id.in_(execution_ids))
                )
            if task_id:
                await db.execute(
                    delete(CaseTriageEvent).where(
                        CaseTriageEvent.triage_id.in_(
                            select(CaseTriage.id).where(CaseTriage.task_id == task_id)
                        )
                    )
                )
                await db.execute(delete(BatchTask).where(BatchTask.id == task_id))
            if case_id:
                await db.execute(delete(TestCase).where(TestCase.id == case_id))
            if env_id:
                await db.execute(delete(Environment).where(Environment.id == env_id))
            await db.commit()
        await read_cache.bump_epoch("stats_p", project_id)


async def test_r2_a47_case_revisions_limit_param_validated(
    client: httpx.AsyncClient,
) -> None:
    marker = uuid.uuid4().hex[:8]
    project_id = await _project_id()
    case_id = 0
    try:
        async with open_bypass_session() as db:
            case = TestCase(
                project_id=project_id,
                code=f"R2A47-CASE-{marker}",
                name=f"R2A47 用例 {marker}",
                case_type="SINGLE",
                status="ACTIVE",
                priority="P1",
                tags=[],
                current_version=12,
                dedupe_hash=f"r2a47-{marker}",
                expected_answer="ok",
            )
            db.add(case)
            await db.flush()
            case_id = int(case.id)
            for version in range(1, 13):
                db.add(
                    TestCaseRevision(
                        project_id=project_id,
                        case_id=case_id,
                        version=version,
                        change_type="UPDATE",
                        operator="admin",
                        summary=f"v{version}",
                        snapshot={"version": version},
                    )
                )
            await db.commit()
        headers = {"X-Project-Id": str(project_id)}
        limited = await client.get(
            f"/cases/{case_id}/revisions", headers=headers, params={"limit": 3}
        )
        assert limited.status_code == 200, limited.text
        rows = limited.json()
        assert len(rows) == 3
        assert [row["version"] for row in rows] == [12, 11, 10]
        with_snapshot = await client.get(
            f"/cases/{case_id}/revisions",
            headers=headers,
            params={"limit": 2, "include_snapshot": True},
        )
        assert with_snapshot.status_code == 200, with_snapshot.text
        assert [row["version"] for row in with_snapshot.json()] == [12, 11]
        for bad_limit in (0, 201):
            invalid = await client.get(
                f"/cases/{case_id}/revisions",
                headers=headers,
                params={"limit": bad_limit},
            )
            assert invalid.status_code == 422
    finally:
        async with open_bypass_session() as db:
            if case_id:
                await db.execute(
                    delete(TestCaseRevision).where(TestCaseRevision.case_id == case_id)
                )
                await db.execute(delete(TestCase).where(TestCase.id == case_id))
            await db.commit()


async def test_sr15_triage_events_rejects_pass_and_running_executions(
    client: httpx.AsyncClient,
) -> None:
    marker = uuid.uuid4().hex[:8]
    project_id = await _project_id()
    task_id = 0
    case_ids: list[int] = []
    try:
        task_id, case_ids, execution_ids = await _create_task_with_failures(
            project_id,
            marker,
            [
                {"owner": "admin", "tags": ["billing"], "status": "PASS", "total_score": 100.0},
                {"owner": "admin", "tags": ["billing"], "status": "RUNNING", "total_score": 0.0},
            ],
        )
        headers = {"X-Project-Id": str(project_id)}
        for execution_id in execution_ids:
            response = await client.get(
                f"/tasks/{task_id}/triage/items/{execution_id}/events",
                headers=headers,
            )
            assert response.status_code == 404, response.text
    finally:
        async with open_bypass_session() as db:
            if task_id:
                triage_ids = select(CaseTriage.id).where(CaseTriage.task_id == task_id)
                await db.execute(
                    delete(CaseTriageEvent).where(CaseTriageEvent.triage_id.in_(triage_ids))
                )
                await db.execute(delete(CaseTriage).where(CaseTriage.task_id == task_id))
                await db.execute(
                    delete(ExecutionRecord).where(ExecutionRecord.task_id == task_id)
                )
                await db.execute(delete(BatchTask).where(BatchTask.id == task_id))
            if case_ids:
                await db.execute(delete(TestCase).where(TestCase.id.in_(case_ids)))
            await db.commit()
