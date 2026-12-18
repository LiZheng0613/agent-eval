"""Round 1 WP-03 集成回归：A19/A21/A25/A27/A28/A29/A30/D06/D07。"""

from __future__ import annotations

import asyncio
import contextlib
import json
import uuid
from collections.abc import AsyncIterator
from datetime import datetime, timedelta
from io import BytesIO
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from openpyxl import Workbook
from sqlalchemy import delete, select, text
from test_rbac_and_onboarding import _login, _make_user

from agent_eval.core.config import settings
from agent_eval.core.context import project_context
from agent_eval.db.base import now
from agent_eval.db.session import SessionLocal, open_bypass_session
from agent_eval.main import app
from agent_eval.models.case_workbench import CaseExecutionStat
from agent_eval.models.enums import ExecutionStatus, TerminationStatus
from agent_eval.models.environment import Environment
from agent_eval.models.execution import ExecutionRecord, TurnTrace
from agent_eval.models.gold_query import FactResult
from agent_eval.models.task import BatchTask
from agent_eval.models.telemetry_provider import TelemetryProvider
from agent_eval.models.test_case import TestCase, TestCaseRevision
from agent_eval.models.user import SysUser, sys_user_role
from agent_eval.models.workspace import AgentDomain, Project, ProjectMember
from agent_eval.services.case_workbench.exec_stats import refresh_case_execution_stat
from agent_eval.services.engine import queue as queue_module
from agent_eval.services.engine import scheduler as scheduler_module
from agent_eval.services.engine.executor import (
    CaseExecutor,
    RunOutcome,
    _RunProgress,
)
from agent_eval.services.engine.scheduler import BatchScheduler, scheduler
from agent_eval.services.storage.trace_store import trace_store
from agent_eval.services.telemetry import scheduler as telemetry_scheduler
from agent_eval.services.telemetry.base import (
    TelemetryCollectResult,
    TelemetryTrackPayload,
    TurnTelemetryPatch,
)

pytestmark = pytest.mark.asyncio

BASE = "http://test/api/v1"


async def _db_ready() -> bool:
    try:
        async with SessionLocal() as db:
            await db.execute(text("SELECT 1"))
        return True
    except Exception:
        return False


async def _project_info() -> dict[str, Any]:
    async with open_bypass_session() as db:
        row = (
            await db.execute(
                select(Project, AgentDomain)
                .join(AgentDomain, AgentDomain.id == Project.domain_id)
                .where(Project.code == settings.default_project_code)
            )
        ).first()
        assert row is not None, "默认项目未初始化"
        project, domain = row
        return {
            "id": int(project.id),
            "code": str(project.code),
            "stage": str(project.stage),
            "domain_id": int(domain.id),
            "domain_code": str(domain.code),
        }


@pytest.fixture(scope="module")
async def client() -> AsyncIterator[httpx.AsyncClient]:
    if not await _db_ready():
        pytest.skip("PostgreSQL 不可用")
    info = await _project_info()
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport, base_url=BASE, timeout=60
        ) as http:
            response = await http.post(
                "/auth/login",
                json={"username": settings.admin_username, "password": settings.admin_password},
            )
            assert response.status_code == 200, response.text
            http.headers["Authorization"] = f"Bearer {response.json()['access_token']}"
            http.headers["X-Project-Id"] = str(info["id"])
            yield http


async def _make_case(project_id: int, **overrides: Any) -> int:
    stamp = uuid.uuid4().hex[:8]
    async with open_bypass_session() as db:
        case = TestCase(
            project_id=project_id,
            code=f"R1WP03-{stamp}",
            name="R1 WP03 回归用例",
            case_type="SINGLE",
            status="ACTIVE",
            priority="P1",
            query="本月账单是多少",
            current_version=1,
        )
        for key, value in overrides.items():
            setattr(case, key, value)
        db.add(case)
        await db.commit()
        return int(case.id)


async def _drop_case(case_id: int) -> None:
    async with open_bypass_session() as db:
        await db.execute(delete(CaseExecutionStat).where(CaseExecutionStat.case_id == case_id))
        await db.execute(delete(TestCaseRevision).where(TestCaseRevision.case_id == case_id))
        await db.execute(
            delete(ExecutionRecord).where(ExecutionRecord.case_id == case_id)
        )
        await db.execute(delete(TestCase).where(TestCase.id == case_id))
        await db.commit()


async def _drop_task(task_id: int) -> None:
    async with open_bypass_session() as db:
        await db.execute(delete(TurnTrace).where(TurnTrace.execution_id.in_(select(ExecutionRecord.id).where(ExecutionRecord.task_id == task_id))))
        await db.execute(delete(FactResult).where(FactResult.execution_id.in_(select(ExecutionRecord.id).where(ExecutionRecord.task_id == task_id))))
        await db.execute(delete(ExecutionRecord).where(ExecutionRecord.task_id == task_id))
        await db.execute(delete(BatchTask).where(BatchTask.id == task_id))
        await db.commit()


async def _drop_execution(execution_id: int) -> None:
    async with open_bypass_session() as db:
        await db.execute(delete(TurnTrace).where(TurnTrace.execution_id == execution_id))
        await db.execute(delete(FactResult).where(FactResult.execution_id == execution_id))
        await db.execute(delete(ExecutionRecord).where(ExecutionRecord.id == execution_id))
        await db.commit()


# --------------------------------------------------------------------------- #
# R1-A19：PUT /tasks/{id}/schedule 局部更新保留 schedule_timezone
# --------------------------------------------------------------------------- #
async def test_a19_update_schedule_preserves_timezone_and_handles_explicit_null(
    client: httpx.AsyncClient,
) -> None:
    info = await _project_info()
    case_id = await _make_case(info["id"])
    task_ids: list[int] = []
    try:
        created = await client.post(
            "/tasks",
            json={
                "name": f"R1A19 daily {uuid.uuid4().hex[:6]}",
                "case_ids": [case_id],
                "schedule_type": "DAILY",
                "schedule_time": "09:30",
                "schedule_timezone": "Asia/Shanghai",
                "auto_start": False,
            },
        )
        assert created.status_code == 200, created.text
        daily = created.json()
        daily_id = int(daily["id"])
        task_ids.append(daily_id)
        assert daily["schedule_timezone"] == "Asia/Shanghai"
        first_next = daily["next_run_at"]
        assert first_next

        # 仅改时刻：未传 schedule_timezone → 保留原时区，next_run_at 仍按原时区计算。
        resp = await client.put(
            f"/tasks/{daily_id}/schedule", json={"schedule_time": "10:45"}
        )
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["schedule_timezone"] == "Asia/Shanghai"
        assert body["schedule_time"] == "10:45"
        assert body["next_run_at"]
        assert body["next_run_at"] != first_next
        from agent_eval.core.schedule_time import compute_next_run

        expected_next = compute_next_run(
            schedule_type="DAILY",
            schedule_time="10:45",
            timezone="Asia/Shanghai",
        )
        assert abs(
            (
                datetime.fromisoformat(body["next_run_at"]) - expected_next
            ).total_seconds()
        ) < 120

        # 启停切换（前端只传 active）：时区不丢，重新激活后 next_run_at 按原时区重算。
        resp = await client.put(f"/tasks/{daily_id}/schedule", json={"active": False})
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["schedule_active"] is False
        assert body["next_run_at"] is None
        assert body["schedule_timezone"] == "Asia/Shanghai"

        resp = await client.put(f"/tasks/{daily_id}/schedule", json={"active": True})
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["schedule_active"] is True
        assert body["schedule_timezone"] == "Asia/Shanghai"
        assert body["next_run_at"]
        assert abs(
            (
                datetime.fromisoformat(body["next_run_at"]) - expected_next
            ).total_seconds()
        ) < 120

        # 显式 null：清空时区。
        resp = await client.put(
            f"/tasks/{daily_id}/schedule", json={"schedule_timezone": None}
        )
        assert resp.status_code == 200, resp.text
        assert not resp.json().get("schedule_timezone")

        # WEEKLY 同理：局部更新保留时区。
        created = await client.post(
            "/tasks",
            json={
                "name": f"R1A19 weekly {uuid.uuid4().hex[:6]}",
                "case_ids": [case_id],
                "schedule_type": "WEEKLY",
                "schedule_time": "08:00",
                "schedule_weekdays": [1, 3, 5],
                "schedule_timezone": "Asia/Tokyo",
                "auto_start": False,
            },
        )
        assert created.status_code == 200, created.text
        weekly_id = int(created.json()["id"])
        task_ids.append(weekly_id)
        resp = await client.put(
            f"/tasks/{weekly_id}/schedule",
            json={"schedule_time": "09:15", "schedule_weekdays": [2, 4]},
        )
        assert resp.status_code == 200, resp.text
        assert resp.json()["schedule_timezone"] == "Asia/Tokyo"
        assert resp.json()["next_run_at"]

        # 切换为一次性 SCHEDULED：周期时区应清空。
        tomorrow = (datetime.now() + timedelta(days=1)).replace(microsecond=0).isoformat()
        resp = await client.put(
            f"/tasks/{weekly_id}/schedule",
            json={"schedule_type": "SCHEDULED", "scheduled_at": tomorrow},
        )
        assert resp.status_code == 200, resp.text
        assert not resp.json().get("schedule_timezone")
    finally:
        for task_id in task_ids:
            await _drop_task(task_id)
        await _drop_case(case_id)


# --------------------------------------------------------------------------- #
# R1-A21：update_environment 源站变更守卫覆盖 pre_hooks / cookies
# --------------------------------------------------------------------------- #
async def test_a21_origin_guard_blocks_prehook_and_cookie_credentials_and_allows_safe(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    info = await _project_info()
    suffix = uuid.uuid4().hex[:6]
    username = f"r1a21_{suffix}"
    async with open_bypass_session() as db:
        await _make_user(
            db,
            username,
            project_memberships=((info["code"], "PROJECT_RUNNER"),),
        )
        await db.commit()
        user = (
            await db.execute(select(SysUser).where(SysUser.username == username))
        ).scalar_one()
        user_id = int(user.id)

    transport = httpx.ASGITransport(app=app)
    env_ids: list[int] = []
    try:
        async with httpx.AsyncClient(transport=transport, base_url=BASE, timeout=60) as user_client:
            _, headers = await _login(user_client, username)
            headers = {**headers, "X-Project-Id": str(info["id"])}

            secret_cases: list[tuple[str, dict[str, Any]]] = [
                (
                    "pre_hooks_headers",
                    {
                        "pre_hooks": [
                            {
                                "step_id": "login",
                                "path": "/auth",
                                "headers": {"Authorization": f"Bearer sk-{suffix}"},
                            }
                        ]
                    },
                ),
                (
                    "pre_hooks_body",
                    {
                        "pre_hooks": [
                            {
                                "step_id": "login",
                                "path": "/auth",
                                "body": {"password": f"pw-{suffix}"},
                            }
                        ]
                    },
                ),
                (
                    "pre_hooks_cookies",
                    {
                        "pre_hooks": [
                            {
                                "step_id": "login",
                                "path": "/auth",
                                "cookies": {"session": f"cookie-{suffix}"},
                            }
                        ]
                    },
                ),
                (
                    "cookies_template",
                    {"cookies_template": {"session": f"cookie-{suffix}"}},
                ),
                (
                    "api_path_query",
                    {"api_path": "/chat?api_key=SUPERSECRET123"},
                ),
                (
                    "health_path_query",
                    {"health_path": "/health?access_token=SUPERSECRET123"},
                ),
                (
                    "pre_hook_path_query",
                    {
                        "pre_hook": {
                            "enabled": True,
                            "path": "/auth/token?api_key=SUPERSECRET123",
                        }
                    },
                ),
                (
                    "pre_hooks_path_query",
                    {
                        "pre_hooks": [
                            {
                                "step_id": "login",
                                "path": "/auth?token=SUPERSECRET123",
                            }
                        ]
                    },
                ),
            ]
            for label, extra in secret_cases:
                resp = await user_client.post(
                    "/environments",
                    headers=headers,
                    json={
                        "code": f"R1A21-{label}-{suffix}",
                        "name": f"A21 {label}",
                        "base_url": "http://127.0.0.1:8002",
                        "visibility": "PERSONAL",
                        **extra,
                    },
                )
                assert resp.status_code == 200, (label, resp.text)
                env_id = int(resp.json()["id"])
                env_ids.append(env_id)
                resp = await user_client.put(
                    f"/environments/{env_id}",
                    headers=headers,
                    json={"base_url": "http://127.0.0.1:65531"},
                )
                assert resp.status_code == 403, (label, resp.text)

            # 单步 pre_hook.cookies（历史/直写结构）：补入库后再跨源改地址必须 403。
            resp = await user_client.post(
                "/environments",
                headers=headers,
                json={
                    "code": f"R1A21-prehook-cookie-{suffix}",
                    "name": "A21 pre_hook.cookies",
                    "base_url": "http://127.0.0.1:8002",
                    "visibility": "PERSONAL",
                    "pre_hook": {"enabled": True, "path": "/auth"},
                },
            )
            assert resp.status_code == 200, resp.text
            env_id = int(resp.json()["id"])
            env_ids.append(env_id)
            async with open_bypass_session() as db:
                row = await db.get(Environment, env_id)
                assert row is not None
                row.pre_hook = {
                    "enabled": True,
                    "path": "/auth",
                    "cookies": {"session": f"cookie-{suffix}"},
                }
                await db.commit()
            resp = await user_client.put(
                f"/environments/{env_id}",
                headers=headers,
                json={"base_url": "http://127.0.0.1:65531"},
            )
            assert resp.status_code == 403, resp.text

            # 无任何敏感凭据/占位符的模板：允许跨源调整目标地址。
            resp = await user_client.post(
                "/environments",
                headers=headers,
                json={
                    "code": f"R1A21-safe-{suffix}",
                    "name": "A21 safe",
                    "base_url": "http://127.0.0.1:8002",
                    "visibility": "PERSONAL",
                    "headers_template": {"X-Plain": "hello"},
                    "pre_hooks": [
                        {
                            "step_id": "plain",
                            "path": "/auth",
                            "headers": {"X-Step": "{{query}}"},
                            "body": {"q": "{{query}}"},
                            "cookies": {"uid": "{{userid}}"},
                        }
                    ],
                    "cookies_template": {"sid": "{{sid}}"},
                },
            )
            assert resp.status_code == 200, resp.text
            safe_id = int(resp.json()["id"])
            env_ids.append(safe_id)
            resp = await user_client.put(
                f"/environments/{safe_id}",
                headers=headers,
                json={"base_url": "http://127.0.0.1:65531"},
            )
            assert resp.status_code == 200, resp.text
            assert resp.json()["base_url"] == "http://127.0.0.1:65531"

            # R2-A23：仅含无害查询串的相对路径不误杀，跨源修改仍允许。
            resp = await user_client.post(
                "/environments",
                headers=headers,
                json={
                    "code": f"R1A21-safe-query-{suffix}",
                    "name": "A21 safe query",
                    "base_url": "http://127.0.0.1:8002",
                    "visibility": "PERSONAL",
                    "api_path": "/chat?page=1",
                    "health_path": "/health?probe=1",
                    "pre_hooks": [
                        {"step_id": "plain-q", "path": "/auth?mode=login"}
                    ],
                },
            )
            assert resp.status_code == 200, resp.text
            safe_query_id = int(resp.json()["id"])
            env_ids.append(safe_query_id)
            resp = await user_client.put(
                f"/environments/{safe_query_id}",
                headers=headers,
                json={"base_url": "http://127.0.0.1:65532"},
            )
            assert resp.status_code == 200, resp.text

            # R1-03：body_template 仅含业务字段 key 时不属于凭据，跨源修改允许；
            # 含 app_secret 明文字面量时仍必须 403。
            resp = await user_client.post(
                "/environments",
                headers=headers,
                json={
                    "code": f"R1A21-safe-body-key-{suffix}",
                    "name": "A21 safe body key",
                    "base_url": "http://127.0.0.1:8002",
                    "visibility": "PERSONAL",
                    "body_template": {
                        "query": "{{query}}",
                        "key": "order_status",
                    },
                },
            )
            assert resp.status_code == 200, resp.text
            safe_body_key_id = int(resp.json()["id"])
            env_ids.append(safe_body_key_id)
            resp = await user_client.put(
                f"/environments/{safe_body_key_id}",
                headers=headers,
                json={"base_url": "http://127.0.0.1:65533"},
            )
            assert resp.status_code == 200, resp.text
            assert resp.json()["base_url"] == "http://127.0.0.1:65533"

            resp = await user_client.post(
                "/environments",
                headers=headers,
                json={
                    "code": f"R1A21-secret-body-{suffix}",
                    "name": "A21 secret body",
                    "base_url": "http://127.0.0.1:8002",
                    "visibility": "PERSONAL",
                    "body_template": {
                        "query": "{{query}}",
                        "app_secret": f"SECRET-{suffix}",
                    },
                },
            )
            assert resp.status_code == 200, resp.text
            secret_body_id = int(resp.json()["id"])
            env_ids.append(secret_body_id)
            resp = await user_client.put(
                f"/environments/{secret_body_id}",
                headers=headers,
                json={"base_url": "http://127.0.0.1:65534"},
            )
            assert resp.status_code == 403, resp.text
    finally:
        async with open_bypass_session() as db:
            if env_ids:
                await db.execute(delete(Environment).where(Environment.id.in_(env_ids)))
            await db.execute(delete(ProjectMember).where(ProjectMember.user_id == user_id))
            await db.execute(delete(sys_user_role).where(sys_user_role.c.user_id == user_id))
            await db.execute(delete(SysUser).where(SysUser.id == user_id))
            await db.commit()


# --------------------------------------------------------------------------- #
# R2-A48：环境绑定 TelemetryProvider 合法 200、非法/停用/弃用 422（不再 500）
# --------------------------------------------------------------------------- #
async def test_a48_environment_telemetry_provider_binding_returns_200_or_422(
    client: httpx.AsyncClient,
) -> None:
    info = await _project_info()
    suffix = uuid.uuid4().hex[:8]
    provider_ids: list[int] = []
    env_ids: list[int] = []
    try:
        async with open_bypass_session() as db:
            active = TelemetryProvider(
                code=f"R2A48-ACTIVE-{suffix}",
                name="R2 A48 启用底座",
                provider_type="GENERIC_HTTP",
                base_url="http://127.0.0.1:8003",
                collector_config={},
                project_id=info["id"],
                is_active=True,
            )
            active2 = TelemetryProvider(
                code=f"R2A48-ACTIVE2-{suffix}",
                name="R2 A48 启用底座2",
                provider_type="GENERIC_HTTP",
                base_url="http://127.0.0.1:8003",
                collector_config={},
                project_id=info["id"],
                is_active=True,
            )
            disabled = TelemetryProvider(
                code=f"R2A48-OFF-{suffix}",
                name="R2 A48 停用底座",
                provider_type="GENERIC_HTTP",
                base_url="http://127.0.0.1:8003",
                collector_config={},
                project_id=info["id"],
                is_active=False,
            )
            deprecated = TelemetryProvider(
                code=f"R2A48-DEP-{suffix}",
                name="R2 A48 弃用底座",
                provider_type="GENERIC_HTTP",
                base_url="http://127.0.0.1:8003",
                collector_config={},
                project_id=info["id"],
                is_active=True,
                deprecated_at=now(),
            )
            db.add_all([active, active2, disabled, deprecated])
            await db.flush()
            active_id, active2_id = int(active.id), int(active2.id)
            disabled_id, deprecated_id = int(disabled.id), int(deprecated.id)
            provider_ids.extend([active_id, active2_id, disabled_id, deprecated_id])
            await db.commit()

        base_payload = {
            "code": f"R2A48-ENV-{suffix}",
            "name": "R2 A48 环境",
            "base_url": "http://127.0.0.1:8002",
            "visibility": "PERSONAL",
        }
        # 合法活动且未弃用：创建 200
        resp = await client.post(
            "/environments",
            json={**base_payload, "telemetry_provider_id": active_id},
        )
        assert resp.status_code == 200, resp.text
        env_id = int(resp.json()["id"])
        env_ids.append(env_id)
        assert resp.json()["telemetry_provider_id"] == active_id

        # 合法活动且未弃用：更新 200
        resp = await client.put(
            f"/environments/{env_id}",
            json={"telemetry_provider_id": active2_id},
        )
        assert resp.status_code == 200, resp.text
        assert resp.json()["telemetry_provider_id"] == active2_id

        # 不存在 / 停用 / 弃用：创建与更新均 422（不得 500）
        for bad_id in (999_000_000 + int(suffix[:3], 16), disabled_id, deprecated_id):
            resp = await client.post(
                "/environments",
                json={
                    **base_payload,
                    "code": f"R2A48-BAD-{bad_id}-{suffix}",
                    "telemetry_provider_id": bad_id,
                },
            )
            assert resp.status_code == 422, (bad_id, resp.status_code, resp.text)
            resp = await client.put(
                f"/environments/{env_id}",
                json={"telemetry_provider_id": bad_id},
            )
            assert resp.status_code == 422, (bad_id, resp.status_code, resp.text)
    finally:
        async with open_bypass_session() as db:
            if env_ids:
                await db.execute(delete(Environment).where(Environment.id.in_(env_ids)))
            if provider_ids:
                await db.execute(
                    delete(TelemetryProvider).where(TelemetryProvider.id.in_(provider_ids))
                )
            await db.commit()


# --------------------------------------------------------------------------- #
# R2-A29（补充）：reset trace 由单元测试覆盖
# --------------------------------------------------------------------------- #
# --------------------------------------------------------------------------- #
# R1-A25：单删/批删任务同步清理冷盘 Trace / journal / .secrets.enc
# --------------------------------------------------------------------------- #
async def test_a25_delete_tasks_removes_cold_trace_journal_and_secrets(
    client: httpx.AsyncClient,
) -> None:
    info = await _project_info()
    stamp = uuid.uuid4().hex[:8]
    paths: list[Any] = []

    async def _seed_task(label: str) -> tuple[int, int, int, list[Any]]:
        case_id = await _make_case(info["id"])
        async with open_bypass_session() as db:
            task = BatchTask(
                project_id=info["id"],
                code=f"R1A25-{label}-{stamp}",
                name=f"A25 {label}",
                status="COMPLETED",
                control_state="FINISHED",
                task_role="RUN",
                schedule_type="IMMEDIATE",
                case_ids=[case_id],
                total_cases=1,
                concurrency=1,
                finished_at=now(),
            )
            db.add(task)
            await db.flush()
            task_id = int(task.id)
            record = ExecutionRecord(
                project_id=info["id"],
                project_stage=info["stage"],
                trace_uid=str(uuid.uuid4()),
                task_id=task_id,
                case_id=case_id,
                case_version=1,
                source="BATCH",
                status="PASS",
                pass_flag=True,
                attempt_no=1,
                started_at=now(),
                finished_at=now(),
            )
            db.add(record)
            await db.flush()
            execution_id = int(record.id)
            await db.commit()

        ref = await trace_store.write_turn_payload(
            project_id=info["id"],
            execution_id=execution_id,
            task_id=task_id,
            turn_index=0,
            trace_ref=None,
            payload={
                "query": "q",
                "final_answer": "a",
                "input_source": "STATIC",
                "request_payload": {"turn": 1},
            },
            domain_code=info["domain_code"],
            stage=info["stage"],
        )
        # 第二次写入同 ref 触发追加式 journal。
        await trace_store.write_turn_payload(
            project_id=info["id"],
            execution_id=execution_id,
            task_id=task_id,
            turn_index=1,
            trace_ref=ref.ref,
            payload={
                "query": "q2",
                "final_answer": "a2",
                "input_source": "STATIC",
                "request_payload": {"turn": 2},
            },
            domain_code=info["domain_code"],
            stage=info["stage"],
        )
        await trace_store.write_execution_secrets(
            project_id=info["id"],
            ref=ref.ref,
            values={f"RUNTIME-SECRET-{stamp}"},
            domain_code=info["domain_code"],
            stage=info["stage"],
        )
        main_path = trace_store._resolve(
            ref.ref,
            info["id"],
            domain_code=info["domain_code"],
            stage=info["stage"],
        )
        journal_path = trace_store._journal_path(main_path)
        secrets_path = trace_store._secrets_path(
            ref.ref,
            info["id"],
            domain_code=info["domain_code"],
            stage=info["stage"],
        )
        assert main_path.exists() and journal_path.exists() and secrets_path.exists()
        async with open_bypass_session() as db:
            row = await db.get(ExecutionRecord, execution_id)
            assert row is not None
            row.trace_blob_ref = ref.ref
            await db.commit()
        paths.extend([main_path, journal_path, secrets_path])
        return task_id, execution_id, case_id, [main_path, journal_path, secrets_path]

    task1, case_id1 = 0, 0
    task2, case_id2 = 0, 0
    try:
        task1, exec1, case_id1, files1 = await _seed_task("single")
        resp = await client.delete(f"/tasks/{task1}")
        assert resp.status_code == 200, resp.text
        assert all(not path.exists() for path in files1)
        async with open_bypass_session() as db:
            assert await db.get(ExecutionRecord, exec1) is None
            assert await db.get(BatchTask, task1) is None

        task2, exec2, case_id2, files2 = await _seed_task("batch")
        resp = await client.post("/tasks/batch-delete", json={"ids": [task2]})
        assert resp.status_code == 200, resp.text
        assert resp.json()["deleted"] == 1
        assert all(not path.exists() for path in files2)
        async with open_bypass_session() as db:
            assert await db.get(ExecutionRecord, exec2) is None
            assert await db.get(BatchTask, task2) is None
    finally:
        for task_id in (task1, task2):
            if task_id:
                await _drop_task(task_id)
        for case_id in (case_id1, case_id2):
            if case_id:
                await _drop_case(case_id)
        for path in paths:
            with contextlib.suppress(OSError):
                path.unlink(missing_ok=True)


# --------------------------------------------------------------------------- #
# R1-A27：阶段 A 同步直接 ENRICHED 写 runtime_secrets_discarded 并阻断手工重拉
# --------------------------------------------------------------------------- #
def _outcome(status: str = "PASS", *, telemetry_status: str = "ENRICHED") -> RunOutcome:
    return RunOutcome(
        status=status,
        pass_flag=status == "PASS",
        total_score=100.0,
        termination_status=TerminationStatus.COMPLETED.value,
        turns_used=1,
        latency_ms=1.0,
        ttft_ms=1.0,
        simulator_tokens=0,
        judge_tokens=0,
        rule_result=None,
        judge_result=None,
        judges=[],
        telemetry_status=telemetry_status,
    )


async def test_a27_stage_a_sync_enriched_marks_discarded_and_refresh_409(
    client: httpx.AsyncClient,
) -> None:
    info = await _project_info()
    stamp = uuid.uuid4().hex[:8]
    provider_id: int | None = None
    env_id: int | None = None
    case_id: int | None = None
    execution_id: int | None = None
    try:
        async with open_bypass_session() as db:
            provider = TelemetryProvider(
                code=f"R1A27-P-{stamp}",
                name="R1 A27 同步底座",
                provider_type="GENERIC_HTTP",
                base_url="http://127.0.0.1:8003",
                auth_config=None,
                sync_timeout_seconds=2.0,
                async_retry_delays=[0.001],
                collector_config={},
                max_concurrency=20,
                is_active=True,
            )
            db.add(provider)
            await db.flush()
            provider_id = int(provider.id)
            env = Environment(
                project_id=info["id"],
                code=f"R1A27-E-{stamp}",
                name="R1 A27 环境",
                base_url="http://127.0.0.1:8002",
                health_path="/health",
                api_method="POST",
                api_path="/chat",
                headers_template=None,
                body_template={"query": "{{query}}"},
                is_stream=False,
                extractors={"final_answer": "$.answer"},
                telemetry_provider_id=provider.id,
                telemetry_binding={
                    "agent_code": "agent",
                    "sync_enabled": True,
                    "async_enabled": False,
                },
                timeout_seconds=5.0,
                verify_ssl=False,
                is_active=True,
            )
            db.add(env)
            await db.flush()
            env_id = int(env.id)
            case_id = await _make_case(info["id"])
            record = ExecutionRecord(
                project_id=info["id"],
                project_stage=info["stage"],
                trace_uid=str(uuid.uuid4()),
                task_id=None,
                case_id=case_id,
                case_version=1,
                environment_id=env_id,
                source="BATCH",
                status="RUNNING",
                attempt_no=1,
                started_at=now(),
            )
            db.add(record)
            await db.flush()
            execution_id = int(record.id)
            await db.commit()

        with project_context(
            info["id"],
            info["stage"],
            False,
            domain_id=info["domain_id"],
            domain_code=info["domain_code"],
        ):
            ref = await trace_store.write_turn_payload(
                project_id=info["id"],
                execution_id=execution_id,
                task_id=None,
                turn_index=0,
                trace_ref=None,
                payload={
                    "query": "q",
                    "final_answer": "a",
                    "input_source": "STATIC",
                },
                domain_code=info["domain_code"],
                stage=info["stage"],
            )
            await trace_store.write_execution_secrets(
                project_id=info["id"],
                ref=ref.ref,
                values={f"RUNTIME-TOKEN-{stamp}"},
                domain_code=info["domain_code"],
                stage=info["stage"],
            )
            async with open_bypass_session() as db:
                row = await db.get(ExecutionRecord, execution_id)
                assert row is not None
                row.trace_blob_ref = ref.ref
                await db.commit()

            progress = _RunProgress(
                task_id=None,
                trace_ref=ref.ref,
                has_runtime_secrets=True,
            )
            ok = await CaseExecutor()._finalize(
                execution_id,
                _outcome("PASS", telemetry_status="ENRICHED"),
                SimpleNamespace(simulator_prompt_version=1, judge_prompt_version=1),
                progress=progress,
            )
            assert ok is True
            data = await trace_store.read_execution_trace(
                project_id=info["id"],
                ref=ref.ref,
                domain_code=info["domain_code"],
                stage=info["stage"],
            )
            assert data["telemetry"]["runtime_secrets_discarded"] is True
            secrets_path = trace_store._secrets_path(
                ref.ref,
                info["id"],
                domain_code=info["domain_code"],
                stage=info["stage"],
            )
            assert not secrets_path.exists()

        # 手工重拉触发 D5-02 守卫：409。
        resp = await client.post(f"/executions/{execution_id}/telemetry/refresh")
        assert resp.status_code == 409, resp.text
        assert "动态密钥" in resp.text or "runtime_secrets" in resp.text.lower()
    finally:
        if execution_id is not None:
            await _drop_execution(execution_id)
        if case_id is not None:
            await _drop_case(case_id)
        async with open_bypass_session() as db:
            if env_id is not None:
                await db.execute(delete(Environment).where(Environment.id == env_id))
            if provider_id is not None:
                await db.execute(
                    delete(TelemetryProvider).where(TelemetryProvider.id == provider_id)
                )
            await db.commit()


# --------------------------------------------------------------------------- #
# R1-A28：reclaim_orphans 达上限终态 ERROR 后刷新 case_execution_stat
# --------------------------------------------------------------------------- #
async def test_a28_reclaim_orphans_max_sets_stat_error_and_pass_flag_false() -> None:
    info = await _project_info()
    case_id = await _make_case(info["id"])
    task_id: int | None = None
    execution_ids: list[int] = []
    try:
        async with open_bypass_session() as db:
            task = BatchTask(
                project_id=info["id"],
                code=f"R1A28-{uuid.uuid4().hex[:8]}",
                name="A28 回收上限",
                status="RUNNING",
                control_state="RUNNING",
                task_role="RUN",
                schedule_type="IMMEDIATE",
                case_ids=[case_id],
                total_cases=1,
                concurrency=1,
            )
            db.add(task)
            await db.flush()
            task_id = int(task.id)
            passed = ExecutionRecord(
                project_id=info["id"],
                project_stage=info["stage"],
                trace_uid=str(uuid.uuid4()),
                task_id=task_id,
                case_id=case_id,
                case_version=1,
                source="BATCH",
                status="PASS",
                pass_flag=True,
                attempt_no=1,
                started_at=now() - timedelta(minutes=10),
                finished_at=now() - timedelta(minutes=9),
            )
            db.add(passed)
            await db.flush()
            execution_ids.append(int(passed.id))
            stale = ExecutionRecord(
                project_id=info["id"],
                project_stage=info["stage"],
                trace_uid=str(uuid.uuid4()),
                task_id=task_id,
                case_id=case_id,
                case_version=1,
                source="BATCH",
                status="RUNNING",
                attempt_no=2,
                reclaim_count=2,
                claimed_by_worker_id="dead-worker-a28",
                lease_until=now() - timedelta(minutes=5),
                started_at=now() - timedelta(minutes=4),
            )
            db.add(stale)
            await db.flush()
            stale_id = int(stale.id)
            execution_ids.append(stale_id)
            await db.commit()
            await refresh_case_execution_stat(
                db,
                project_id=info["id"],
                case_id=case_id,
                environment_id=None,
            )
            await db.commit()

        reclaimed = await queue_module.reclaim_orphans(limit=10, max_reclaims=2)
        assert stale_id in reclaimed

        async with open_bypass_session() as db:
            record = await db.get(ExecutionRecord, stale_id)
            assert record is not None
            assert record.status == ExecutionStatus.ERROR.value
            assert record.pass_flag is False
            assert record.termination_status == TerminationStatus.ERROR.value
            assert record.error_kind == "WORKER_LOST"
            stat = (
                await db.execute(
                    select(CaseExecutionStat).where(
                        CaseExecutionStat.case_id == case_id,
                        CaseExecutionStat.env_scope_key == 0,
                    )
                )
            ).scalar_one_or_none()
            assert stat is not None
            assert stat.last_status == ExecutionStatus.ERROR.value
        # 已落终态 ERROR 不再被再次回收。
        assert stale_id not in await queue_module.reclaim_orphans(
            limit=10, max_reclaims=2
        )
    finally:
        if task_id is not None:
            await _drop_task(task_id)
        await _drop_case(case_id)


# --------------------------------------------------------------------------- #
# R1-A29：阶段 B _commit_result 保留/合并 telemetry_meta.tracks
# --------------------------------------------------------------------------- #
async def test_a29_stage_b_commit_result_unions_track_keys() -> None:
    info = await _project_info()
    case_id = await _make_case(info["id"])
    execution_id: int | None = None
    try:
        async with open_bypass_session() as db:
            record = ExecutionRecord(
                project_id=info["id"],
                project_stage=info["stage"],
                trace_uid=str(uuid.uuid4()),
                task_id=None,
                case_id=case_id,
                case_version=1,
                source="BATCH",
                status="PASS",
                pass_flag=True,
                attempt_no=1,
                telemetry_status="PARTIAL",
                telemetry_attempts=0,
                reclaim_count=0,
                started_at=now() - timedelta(minutes=1),
                finished_at=now(),
            )
            db.add(record)
            await db.flush()
            execution_id = int(record.id)
            await db.commit()

        with project_context(
            info["id"],
            info["stage"],
            False,
            domain_id=info["domain_id"],
            domain_code=info["domain_code"],
        ):
            ref = await trace_store.save_execution_trace(
                project_id=info["id"],
                execution_id=execution_id,
                task_id=None,
                payload={
                    "telemetry": {
                        "provider_id": 1,
                        "telemetry_meta": {
                            "status": "PARTIAL",
                            "partial": True,
                            "tracks": ["session_sync"],
                        },
                    }
                },
                merge=False,
                domain_code=info["domain_code"],
                stage=info["stage"],
            )
            async with open_bypass_session() as db:
                row = await db.get(ExecutionRecord, execution_id)
                assert row is not None
                row.trace_blob_ref = ref.ref
                await db.commit()

            result = TelemetryCollectResult.complete(
                patches=[
                    TurnTelemetryPatch(
                        turn_index=0,
                        tracks={
                            "detail_async": TelemetryTrackPayload(
                                track_key="detail_async",
                                track_label="详情回填",
                            )
                        },
                    )
                ]
            )
            processed = await telemetry_scheduler._commit_result(
                execution_id=execution_id,
                project_id=info["id"],
                stage=info["stage"],
                domain_id=info["domain_id"],
                domain_code=info["domain_code"],
                expected_reclaim_count=0,
                expected_status="PARTIAL",
                result=result,
                provider_id=None,
                trace_ref=ref.ref,
                expected_attempts=0,
            )
            assert processed is True
            data = await trace_store.read_execution_trace(
                project_id=info["id"],
                ref=ref.ref,
                domain_code=info["domain_code"],
                stage=info["stage"],
            )
            tracks = data["telemetry"]["telemetry_meta"]["tracks"]
            assert set(tracks) == {"session_sync", "detail_async"}
            async with open_bypass_session() as db:
                row = await db.get(ExecutionRecord, execution_id)
                assert row is not None
                assert row.telemetry_status == "ENRICHED"
    finally:
        if execution_id is not None:
            await _drop_execution(execution_id)
        await _drop_case(case_id)


# --------------------------------------------------------------------------- #
# R1-A30：缺失用例 / 调试孤儿收口补写 termination_status=ERROR
# --------------------------------------------------------------------------- #
async def test_a30_missing_case_and_orphan_close_write_termination_error() -> None:
    info = await _project_info()
    case_id = await _make_case(info["id"])
    missing_execution_id: int | None = None
    orphan_id: int | None = None
    try:
        with project_context(
            info["id"],
            info["stage"],
            False,
            domain_id=info["domain_id"],
            domain_code=info["domain_code"],
        ):
            missing_execution_id = await BatchScheduler._record_missing_case_error(
                task_id=None,  # type: ignore[arg-type]
                case_id=case_id,
                environment_id=None,
                source="DEBUG",  # type: ignore[arg-type]
                attempt_no=1,
            )
        async with open_bypass_session() as db:
            rec = await db.get(ExecutionRecord, missing_execution_id)
            assert rec is not None
            assert rec.status == ExecutionStatus.ERROR.value
            assert rec.pass_flag is False
            assert rec.termination_status == TerminationStatus.ERROR.value

        async with open_bypass_session() as db:
            orphan = ExecutionRecord(
                project_id=info["id"],
                project_stage=info["stage"],
                trace_uid=str(uuid.uuid4()),
                task_id=None,
                case_id=case_id,
                case_version=1,
                source="DEBUG",
                status="RUNNING",
                attempt_no=1,
                started_at=now() - timedelta(hours=2),
            )
            db.add(orphan)
            await db.commit()
            orphan_id = int(orphan.id)

        await scheduler.close_orphaned_executions()
        async with open_bypass_session() as db:
            rec = await db.get(ExecutionRecord, orphan_id)
            assert rec is not None
            assert rec.status == ExecutionStatus.ERROR.value
            assert rec.pass_flag is False
            assert rec.error_kind == "HARD_TIMEOUT"
            assert rec.termination_status == TerminationStatus.ERROR.value
    finally:
        for exec_id in (missing_execution_id, orphan_id):
            if exec_id is not None:
                await _drop_execution(exec_id)
        await _drop_case(case_id)


# --------------------------------------------------------------------------- #
# R1-D06：scheduler 内联自动重试总 attempt_no 上限与队列口径一致
# --------------------------------------------------------------------------- #
async def test_d06_inline_retry_respects_total_attempt_cap(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    info = await _project_info()
    case_id = await _make_case(info["id"])
    task_id: int | None = None
    try:
        async with open_bypass_session() as db:
            task = BatchTask(
                project_id=info["id"],
                code=f"R1D06-{uuid.uuid4().hex[:8]}",
                name="D06 内联重试总上限",
                status="COMPLETED",
                control_state="FINISHED",
                task_role="RUN",
                schedule_type="IMMEDIATE",
                case_ids=[case_id],
                total_cases=1,
                concurrency=1,
                qps_limit=50,
                retry_on_error=True,
                max_error_retries=2,
                retry_backoff_seconds=0,
                finished_at=now(),
            )
            db.add(task)
            await db.flush()
            task_id = int(task.id)
            history = ExecutionRecord(
                project_id=info["id"],
                project_stage=info["stage"],
                trace_uid=str(uuid.uuid4()),
                task_id=task_id,
                case_id=case_id,
                case_version=1,
                source="BATCH",
                status="ERROR",
                pass_flag=False,
                error_kind="LLM",
                attempt_no=3,
                started_at=now() - timedelta(minutes=5),
                finished_at=now() - timedelta(minutes=4),
            )
            db.add(history)
            await db.commit()
            _ = int(history.id)

        attempts: list[int] = []

        async def fake_execute(self: Any, **kwargs: Any) -> int:
            attempts.append(int(kwargs.get("attempt_no") or 0))
            return 990000 + len(attempts)

        async def fake_snapshot(_case_id: int) -> tuple[dict[str, Any], int]:
            return {"case_type": "SINGLE", "query": "q"}, 1

        async def fake_error_kind(_execution_id: int) -> str:
            return "LLM"

        async def noop_async(*_args: Any, **_kwargs: Any) -> None:
            return None

        monkeypatch.setattr(CaseExecutor, "execute", fake_execute)
        monkeypatch.setattr(scheduler, "_load_case_snapshot", fake_snapshot)
        monkeypatch.setattr(scheduler, "_load_error_kind", fake_error_kind)
        monkeypatch.setattr(scheduler, "_publish_case_started", noop_async)
        monkeypatch.setattr(scheduler, "_publish_progress", noop_async)
        monkeypatch.setattr(scheduler, "_publish_status", noop_async)
        monkeypatch.setattr(scheduler, "_publish_status_by_id", noop_async)
        monkeypatch.setattr(scheduler, "_publish_aborted_executions", noop_async)
        monkeypatch.setattr(
            scheduler_module, "emit_task_terminal_notification", noop_async
        )

        started = await scheduler.start(task_id, retry_failed=True)
        assert started is True
        for _ in range(100):
            if not scheduler.is_running(task_id):
                break
            await asyncio.sleep(0.05)
        assert not scheduler.is_running(task_id)
        # attempt_base=3、limit=2：首轮 attempt_no=4 已超上限，不得再自动重试。
        assert attempts == [4], attempts
    finally:
        if task_id is not None:
            await _drop_task(task_id)
        await _drop_case(case_id)


# --------------------------------------------------------------------------- #
# R1-D07：创建/更新/导入答案契约校验 partial.required_facts
# --------------------------------------------------------------------------- #
def _contract_payload(code: str, required_facts: list[str]) -> dict[str, Any]:
    return {
        "code": code,
        "name": "D07 契约校验",
        "case_type": "SINGLE",
        "query": "本期账单多少？",
        "grading_mode": "ANSWER_CONTRACT",
        "input_type": "UNDERSPECIFIED",
        "as_of": "2026-10",
        "answer_envelope": {
            "must": [
                {
                    "id": "bill_total",
                    "kind": "scalar",
                    "label": "账单总额",
                    "value": 268.5,
                    "unit": "CNY",
                }
            ]
        },
        "response_contract": {
            "allowed": ["clarify", "partial"],
            "clarify": {"must_ask_slot": ["time_range"]},
            "partial": {"must_disclose": True, "required_facts": required_facts},
        },
    }


def _contract_xlsx(code: str, required_facts: list[str]) -> bytes:
    headers = [
        "用例编号",
        "用例名称",
        "用例类型(SINGLE/STATIC_MULTI/DYNAMIC_MULTI)",
        "固定输入",
        "判分方式(LEGACY/ANSWER_CONTRACT)",
        "输入形态",
        "冻结时间(账期/日期)",
        "答案包络(JSON)",
        "响应契约(JSON)",
    ]
    envelope = {
        "must": [
            {
                "id": "bill_total",
                "kind": "scalar",
                "label": "账单总额",
                "value": 268.5,
                "unit": "CNY",
            }
        ]
    }
    contract = {
        "allowed": ["clarify", "partial"],
        "clarify": {"must_ask_slot": ["time_range"]},
        "partial": {"must_disclose": True, "required_facts": required_facts},
    }
    workbook = Workbook()
    sheet = workbook.active
    sheet.append(headers)
    sheet.append(
        [
            code,
            "D07 导入契约校验",
            "SINGLE",
            "本期账单多少？",
            "ANSWER_CONTRACT",
            "UNDERSPECIFIED",
            "2026-10",
            json.dumps(envelope, ensure_ascii=False),
            json.dumps(contract, ensure_ascii=False),
        ]
    )
    buffer = BytesIO()
    workbook.save(buffer)
    return buffer.getvalue()


async def _import_xlsx(client: httpx.AsyncClient, content: bytes) -> dict[str, Any]:
    response = await client.post(
        "/cases/import",
        params={"dry_run": "true", "on_conflict": "upsert"},
        files={
            "file": (
                "contract.xlsx",
                content,
                "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            )
        },
    )
    assert response.status_code == 200, response.text
    return response.json()


async def test_d07_create_update_import_validate_partial_required_facts(
    client: httpx.AsyncClient,
) -> None:
    code = f"R1D07-API-{uuid.uuid4().hex[:8]}"
    invalid = await client.post("/cases", json=_contract_payload(code, ["错误事实", "missing"]))
    assert invalid.status_code == 422, invalid.text
    assert "错误事实" in invalid.text and "missing" in invalid.text

    created = await client.post("/cases", json=_contract_payload(code, ["账单总额"]))
    assert created.status_code == 200, created.text
    case_id = int(created.json()["id"])
    ok_import: dict[str, Any] = {}
    try:
        bad_update = await client.put(
            f"/cases/{case_id}",
            json={
                "response_contract": {
                    "allowed": ["clarify", "partial"],
                    "clarify": {"must_ask_slot": ["time_range"]},
                    "partial": {"must_disclose": True, "required_facts": ["bad_name"]},
                }
            },
        )
        assert bad_update.status_code == 422, bad_update.text
        assert "bad_name" in bad_update.text

        bad_import = await _import_xlsx(
            client, _contract_xlsx(f"R1D07-IMP-BAD-{uuid.uuid4().hex[:8]}", ["不存在的事实"])
        )
        assert bad_import["failed"] == 1
        assert "不存在的事实" in json.dumps(bad_import["errors"], ensure_ascii=False)

        ok_import = await _import_xlsx(
            client, _contract_xlsx(f"R1D07-IMP-OK-{uuid.uuid4().hex[:8]}", ["账单总额"])
        )
        assert ok_import["failed"] == 0
        assert ok_import["created"] == 1
    finally:
        extra_ids = [int(item) for item in ok_import.get("case_ids", [])]
        async with open_bypass_session() as db:
            for target_id in [case_id, *extra_ids]:
                await db.execute(
                    delete(TestCaseRevision).where(TestCaseRevision.case_id == target_id)
                )
                await db.execute(delete(TestCase).where(TestCase.id == target_id))
            await db.commit()
